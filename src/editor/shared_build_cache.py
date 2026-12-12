"""Stable compiler inputs for separately retained FLProg handoffs."""
import errno
import hashlib
import json
import msvcrt
import os
import re
import time
from contextlib import contextmanager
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
    vendor, architecture, _board = base.split(':', 2)
    configuration = service.configuration()
    platform = service._installed_platform(vendor, architecture, configuration)
    platform_files = []
    if platform:
        for name in ('boards.txt', 'boards.local.txt', 'platform.txt', 'platform.local.txt'):
            path = platform['folder'] / name
            platform_files.append([canonical_path(path),
                hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else None])
    libraries = []
    project_libraries = []
    project_root = Path(command[-1])
    if project_root.is_file():
        project_root = project_root.parent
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
            try:
                relative = folder.resolve().relative_to(project_root.resolve()).as_posix()
                project_libraries.append(['project', relative, library_fingerprint(folder)])
            except ValueError:
                project_libraries.append(['external', key, library_fingerprint(folder)])
    properties = [command[index + 1] for index, value in enumerate(command[:-1])
                  if value in ('--build-property', '--build-properties') and index + 1 < len(command)]
    identity = {'format': 2, 'cli': file_identity(command[0]),
                'config': canonical_path(config), 'configuration': hashlib.sha256(config.read_bytes()).hexdigest(),
                'fqbn': make_fqbn(base, options), 'platform': platform_files, 'libraries': libraries,
                'warnings': command[command.index('--warnings') + 1] if '--warnings' in command else 'default',
                'build_properties': sorted(properties)}
    if project_libraries:
        # Preserve pre-existing cache keys for projects that do not opt in to
        # project-local library roots.
        identity['project_libraries'] = project_libraries
    return identity


def regular_files(folder, exclude_build=False):
    """List one owned tree without links; optionally omit only its root build directory."""
    folder = Path(os.path.abspath(folder))
    files = {}
    if not folder.exists():
        return files
    if not folder.is_dir():
        raise ValueError('Путь должен быть каталогом: ' + str(folder))
    def check(path):
        if path.is_symlink() or getattr(path.lstat(), 'st_file_attributes', 0) & 0x400:
            raise ValueError('Ссылка в папке сборки не поддерживается: ' + str(path))

    def onerror(exc):
        raise exc

    check(folder)
    for parent, directories, names in os.walk(str(folder), topdown=True,
                                               followlinks=False, onerror=onerror):
        current = Path(parent)
        is_root = current == folder
        omitted = set()
        if exclude_build and is_root:
            omitted = {name for name in directories if name.casefold() == 'build'}
            directories[:] = [name for name in directories if name not in omitted]
        for name in directories + names:
            if name in omitted:
                continue
            path = Path(parent) / name
            check(path)
            try:
                path.relative_to(folder)
            except ValueError:
                raise ValueError('Путь файла вышел за пределы папки сборки: ' + str(path))
        for name in names:
            if name in omitted:
                continue
            path = Path(parent) / name
            relative = path.relative_to(folder).as_posix()
            files[relative] = path
    return files


def _same_file_contents(left, right, chunk_size=1024 * 1024):
    """Compare bytes in bounded memory; metadata never substitutes for content."""
    left, right = Path(left), Path(right)
    try:
        if left.stat().st_size != right.stat().st_size:
            return False
        with left.open('rb') as left_stream, right.open('rb') as right_stream:
            while True:
                left_chunk = left_stream.read(chunk_size)
                right_chunk = right_stream.read(chunk_size)
                if left_chunk != right_chunk:
                    return False
                if not left_chunk:
                    return True
    except OSError:
        return False


def _remove_empty_directories(folder, excluded_root_dirs=()):
    """Remove empty owned directories, without entering excluded root subtrees."""
    folder = Path(folder)
    excluded = {name.casefold() for name in excluded_root_dirs}
    directories = []

    def onerror(exc):
        raise exc

    for parent, names, _files in os.walk(str(folder), topdown=True,
                                          followlinks=False, onerror=onerror):
        current = Path(parent)
        for name in names:
            path = current / name
            if path.is_symlink() or getattr(path.lstat(), 'st_file_attributes', 0) & 0x400:
                raise ValueError('Ссылка появилась во время очистки папки сборки: ' + str(path))
        if current == folder:
            names[:] = [name for name in names if name.casefold() not in excluded]
        directories.extend(current / name for name in names)
    for directory in reversed(directories):
        if not directory.exists():
            continue
        if directory.is_symlink() or getattr(directory.lstat(), 'st_file_attributes', 0) & 0x400:
            raise ValueError('Ссылка появилась во время очистки папки сборки: ' + str(directory))
        if not any(directory.iterdir()):
            directory.rmdir()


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
        self.root.parent.mkdir(parents=True, exist_ok=True)
        reported = False
        while True:
            if self.cancel_event is not None and self.cancel_event.is_set():
                raise BuildCancelled('Сборка отменена во время ожидания кэша.')
            with cache_maintenance_lock(self.root.parent):
                self.slot.mkdir(parents=True, exist_ok=True)
                if self.slot.resolve().parent != self.root:
                    raise ValueError('Папка кэша выходит за пределы каталога сборки.')
                stream = (self.slot / '.build.lock').open('a+b')
                try:
                    stream.seek(0)
                    msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
                    self.stream = stream
                    return self
                except OSError as exc:
                    stream.close()
                    if exc.errno not in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
                        raise
            if not reported:
                self.notify('Ожидание завершения другой сборки с теми же параметрами…\n')
                reported = True
            time.sleep(0.1)

    def __exit__(self, *_args):
        if self.stream:
            self.stream.close()
            self.stream = None

    def sync(self, project):
        if self.stream is None:
            raise RuntimeError('Синхронизация требует блокировки папки сборки.')
        project = Path(project).absolute()
        self.original = project
        expected_libraries = [item for item in self.identity.get('project_libraries', []) if item[0] == 'project']
        for _kind, relative, digest in expected_libraries:
            if library_fingerprint(project / relative) != digest:
                raise ValueError('Локальная библиотека изменилась после расчёта ключа кэша; повторите сборку.')
        source = regular_files(project, exclude_build=True)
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
        existing = regular_files(self.sketch, exclude_build=True)
        removed = sorted(set(existing) - set(incoming))
        # Only the private compiler copy is changed. Reject links before unlinking
        # any stale file; never recurse-delete a user's handoff or working copy.
        for name in removed:
            target = existing[name]
            target.resolve().relative_to(self.sketch.resolve())
            target.unlink()
        _remove_empty_directories(self.sketch, excluded_root_dirs=('build',))
        changed = unchanged = 0
        for name, path in incoming.items():
            target = self.sketch / name
            if target.is_file() and _same_file_contents(path, target):
                unchanged += 1
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            with path.open('rb') as source, target.open('wb') as destination:
                while True:
                    chunk = source.read(1024 * 1024)
                    if not chunk:
                        break
                    destination.write(chunk)
            changed += 1
        for _kind, relative, digest in expected_libraries:
            source_library = project / relative
            cached_library = self.sketch / relative
            if (library_fingerprint(source_library) != digest or
                    library_fingerprint(cached_library) != digest):
                raise ValueError('Локальная библиотека изменилась во время копирования; повторите сборку.')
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


@contextmanager
def cache_maintenance_lock(storage, cancel_event=None, timeout=30):
    """Coordinate cache creation and deletion without serializing profile builds."""
    path = Path(storage) / '.cache-maintenance.lock'
    path.parent.mkdir(parents=True, exist_ok=True)
    stream = path.open('a+b')
    started = time.monotonic()
    try:
        if os.name == 'nt':
            import msvcrt
            while True:
                try:
                    stream.seek(0)
                    msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
                    break
                except OSError as exc:
                    if exc.errno not in (errno.EACCES, errno.EAGAIN):
                        raise
                    if cancel_event is not None and cancel_event.is_set():
                        raise BuildCancelled('Операция отменена при ожидании общей блокировки кэша.')
                    if timeout is not None and time.monotonic() - started >= timeout:
                        raise TimeoutError('Истекло время ожидания общей блокировки кэша.')
                    time.sleep(0.05)
        else:
            import fcntl
            fcntl.flock(stream.fileno(), fcntl.LOCK_EX)
        yield
    finally:
        try:
            if os.name == 'nt':
                stream.seek(0)
                msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(stream.fileno(), fcntl.LOCK_UN)
        except (OSError, NameError):
            pass
        stream.close()


class BuildActivityLock:
    """Cross-process profile activity marker for builds that do not use shared inputs."""
    def __init__(self, storage, profile, cancel_event=None, timeout=120):
        self.storage = Path(storage)
        self.profile = profile
        self.cancel_event = cancel_event
        self.timeout = timeout
        self.stream = None

    def __enter__(self):
        active = self.storage / 'active-builds'
        active.mkdir(parents=True, exist_ok=True)
        key = hashlib.sha256(json.dumps(self.profile, sort_keys=True).encode('utf-8')).hexdigest()
        path = active / (key + '.lock')
        started = time.monotonic()
        while True:
            if self.cancel_event is not None and self.cancel_event.is_set():
                raise BuildCancelled('Сборка отменена при ожидании блокировки профиля.')
            with cache_maintenance_lock(self.storage, self.cancel_event):
                stream = path.open('a+b')
                try:
                    stream.seek(0)
                    msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
                    self.stream = stream
                    return self
                except OSError as exc:
                    stream.close()
                    if exc.errno not in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
                        raise
            if self.timeout is not None and time.monotonic() - started >= self.timeout:
                raise TimeoutError('Истекло время ожидания сборки того же профиля.')
            time.sleep(0.1)

    def __exit__(self, *_args):
        if self.stream:
            self.stream.close()
            self.stream = None
