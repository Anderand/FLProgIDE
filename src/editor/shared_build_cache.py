"""Stable compiler inputs for separately retained FLProg handoffs."""
import errno
import hashlib
import json
import msvcrt
import os
import re
import time
from pathlib import Path

from board_service import BoardService, make_fqbn, split_fqbn
from local_libraries import library_fingerprint


SKETCH_NAME = 'flp2_sketch'


def canonical_path(path):
    return os.path.normcase(str(Path(path).resolve()))


def file_identity(path):
    path = Path(path)
    if not path.is_file():
        return [canonical_path(path), None]
    stat = path.stat()
    return [canonical_path(path), stat.st_size, stat.st_mtime_ns]


def build_identity(command):
    """Exclude handoff paths and scheduling/output flags from cache identity."""
    config = Path(command[command.index('--config-file') + 1])
    fqbn = command[command.index('--fqbn') + 1]
    base, options = split_fqbn(fqbn)
    service = BoardService(command[0], config, config.parent / 'unused-logs')
    platform = service.installed_platforms().get(':'.join(base.split(':')[:2]))
    platform_files = []
    if platform:
        for name in ('boards.txt', 'boards.local.txt', 'platform.txt', 'platform.local.txt'):
            path = platform['folder'] / name
            platform_files.append([canonical_path(path),
                hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else None])
    libraries = []
    project_libraries = []
    seen = set()
    for index, value in enumerate(command[:-1]):
        if value not in ('--libraries', '--library'):
            continue
        folder = Path(command[index + 1])
        key = canonical_path(folder)
        if key in seen:
            continue
        seen.add(key)
        if value == '--libraries':
            libraries.append(key)
        else:
            # Project-local --library roots are explicit compiler inputs. Hash
            # their bytes so same-path edits invalidate retained build objects,
            # even when timestamps are preserved by a copy or deployment tool.
            project_libraries.append([key, library_fingerprint(folder)])
    identity = {'format': 1, 'cli': file_identity(command[0]),
                'config': canonical_path(config), 'configuration': hashlib.sha256(config.read_bytes()).hexdigest(),
                'fqbn': make_fqbn(base, options), 'platform': platform_files, 'libraries': libraries,
                'warnings': command[command.index('--warnings') + 1] if '--warnings' in command else 'default'}
    if project_libraries:
        # Preserve pre-existing cache keys for projects that do not opt in to
        # project-local library roots.
        identity['project_libraries'] = project_libraries
    return identity


def regular_files(folder):
    """List a single owned tree without following Windows reparse points."""
    folder = Path(folder).absolute()
    files = {}
    if not folder.exists():
        return files
    def check(path):
        if path.is_symlink() or getattr(path.lstat(), 'st_file_attributes', 0) & 0x400:
            raise ValueError('Ссылка в папке сборки не поддерживается: ' + str(path))
    check(folder)
    for parent, directories, names in os.walk(str(folder), followlinks=False):
        for name in directories + names:
            check(Path(parent) / name)
        for name in names:
            path = Path(parent) / name
            files[path.relative_to(folder).as_posix()] = path
    return files


class SharedBuildWorkspace:
    def __init__(self, root, identity, notify=lambda _text: None, cancel_event=None):
        self.root = Path(root).resolve()
        self.identity = identity
        self.key = hashlib.sha256(json.dumps(identity, sort_keys=True, ensure_ascii=False).encode('utf-8')).hexdigest()[:24]
        self.slot = self.root / self.key
        self.sketch = self.slot / SKETCH_NAME
        self.notify = notify
        self.cancel_event = cancel_event
        self.stream = None
        self.original = None

    def __enter__(self):
        self.slot.mkdir(parents=True, exist_ok=True)
        if self.slot.resolve().parent != self.root:
            raise ValueError('Папка кэша выходит за пределы каталога сборки.')
        self.stream = (self.slot / '.build.lock').open('a+b')
        reported = False
        try:
            while True:
                if self.cancel_event is not None and self.cancel_event.is_set():
                    raise BuildCancelled('Сборка отменена во время ожидания кэша.')
                try:
                    self.stream.seek(0)
                    msvcrt.locking(self.stream.fileno(), msvcrt.LK_NBLCK, 1)
                    break
                except OSError as exc:
                    if exc.errno not in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
                        raise
                    if not reported:
                        self.notify('Ожидание завершения другой сборки с теми же параметрами…\n')
                        reported = True
                    time.sleep(0.1)
            return self
        except Exception:
            self.stream.close()
            self.stream = None
            raise

    def __exit__(self, *_args):
        if self.stream:
            self.stream.close()
            self.stream = None

    def sync(self, project):
        if self.stream is None:
            raise RuntimeError('Синхронизация требует блокировки папки сборки.')
        project = Path(project).absolute()
        self.original = project
        source = regular_files(project)
        primary = project.name + '.ino'
        if primary not in source:
            raise ValueError('Не найден основной скетч: ' + str(project / primary))
        staged_primary = SKETCH_NAME + '.ino'
        if primary != staged_primary and staged_primary in source:
            raise ValueError('Имя flp2_sketch.ino зарезервировано для постоянной папки сборки.')
        incoming = {staged_primary if name == primary else name: path for name, path in source.items()}
        self.sketch.mkdir(parents=True, exist_ok=True)
        if self.sketch.resolve().parent != self.slot.resolve():
            raise ValueError('Некорректный путь постоянного скетча.')
        existing = regular_files(self.sketch)
        removed = sorted(set(existing) - set(incoming))
        # Only the private compiler copy is changed. Reject links before unlinking
        # any stale file; never recurse-delete a user's handoff or working copy.
        for name in removed:
            target = existing[name]
            target.resolve().relative_to(self.sketch.resolve())
            target.unlink()
        for parent, directories, _names in os.walk(str(self.sketch), topdown=False):
            for name in directories:
                directory = Path(parent) / name
                if not any(directory.iterdir()):
                    directory.rmdir()
        changed = unchanged = 0
        for name, path in incoming.items():
            target = self.sketch / name
            raw = path.read_bytes()
            if target.is_file() and target.read_bytes() == raw:
                unchanged += 1
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(raw)
            changed += 1
        (self.slot / 'profile.json').write_text(json.dumps(self.identity, ensure_ascii=False, indent=2), encoding='utf-8')
        return {'key': self.key, 'source_dir': str(self.sketch),
                'changed': changed, 'unchanged': unchanged, 'removed': len(removed)}

    def display_line(self, line):
        """Keep compiler diagnostics clickable in the actual editor project."""
        if not self.original:
            return line
        pairs = [(str(self.sketch / (SKETCH_NAME + '.ino')),
                  str(self.original / (self.original.name + '.ino'))),
                 (str(self.sketch), str(self.original))]
        for source, target in pairs:
            pattern = re.escape(source).replace(r'\\', r'[\\/]')
            line = re.sub(pattern, lambda _match, replacement=target: replacement, line, flags=re.IGNORECASE)
        return line


class BuildCancelled(Exception):
    """Raised when a build is cancelled while waiting for its shared cache."""
