"""Safe inspection and maintenance of FLProg's disposable build caches."""
from __future__ import annotations

import errno
import os
import subprocess
import time
from pathlib import Path

from deployment import app_data_root

PROFILE_MAX_AGE_SECONDS = 30 * 24 * 60 * 60
TEMP_MAX_AGE_SECONDS = 7 * 24 * 60 * 60
PROFILE_CACHE_LIMIT_BYTES = 1024 * 1024 * 1024
KEEP_NEWEST_PROFILES = 3
_REPARSE_POINT = 0x400
_LOCK_ERRORS = {errno.EACCES, errno.EAGAIN, errno.EDEADLK}


def _is_reparse(path: Path) -> bool:
    info = path.lstat()
    return path.is_symlink() or bool(getattr(info, 'st_file_attributes', 0) & _REPARSE_POINT)


def _strict_child(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
        return path != root
    except ValueError:
        return False


def _safe_tree(path: Path, root: Path, *, allow_missing=True) -> Path:
    """Validate the complete path and tree without traversing links."""
    root = Path(root).resolve()
    path = Path(os.path.abspath(path))
    if not _strict_child(path, root):
        raise ValueError(f'Каталог не является потомком хранилища: {path}')
    cursor = root
    relative = path.relative_to(root)
    for part in relative.parts:
        cursor = cursor / part
        if not cursor.exists() and not cursor.is_symlink():
            if allow_missing:
                return path
            raise FileNotFoundError(cursor)
        if _is_reparse(cursor):
            raise ValueError(f'Ссылка или точка повторной обработки запрещена: {cursor}')
    if path.exists():
        for parent, dirs, files in os.walk(path, followlinks=False):
            for name in dirs + files:
                child = Path(parent) / name
                if _is_reparse(child):
                    raise ValueError(f'Ссылка или точка повторной обработки запрещена: {child}')
    return path


def _measure(path: Path) -> tuple[int, int]:
    if not path.exists():
        return 0, 0
    size = count = 0
    for parent, _dirs, files in os.walk(path, followlinks=False):
        for name in files:
            item = Path(parent) / name
            if _is_reparse(item):
                raise ValueError(f'Ссылка или точка повторной обработки запрещена: {item}')
            info = item.stat(follow_symlinks=False)
            size += info.st_size
            count += 1
    return size, count


def _remove_tree(path: Path) -> tuple[int, int]:
    """Remove a previously validated tree bottom-up, never following links."""
    if not path.exists():
        return 0, 0
    size, count = _measure(path)
    for parent, dirs, files in os.walk(path, topdown=False, followlinks=False):
        for name in files:
            item = Path(parent) / name
            if _is_reparse(item):
                raise ValueError(f'Ссылка появилась во время очистки: {item}')
            item.unlink()
        for name in dirs:
            item = Path(parent) / name
            if _is_reparse(item):
                raise ValueError(f'Ссылка появилась во время очистки: {item}')
            item.rmdir()
    path.rmdir()
    return size, count


def _profile_locked(profile: Path) -> bool:
    lock_path = profile / '.build.lock'
    if not lock_path.exists():
        return False
    if _is_reparse(lock_path):
        raise ValueError(f'Файл блокировки не может быть ссылкой: {lock_path}')
    stream = lock_path.open('a+b')
    try:
        try:
            import msvcrt
            stream.seek(0)
            try:
                msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
            except OSError as exc:
                if exc.errno in _LOCK_ERRORS:
                    return True
                raise
            try:
                stream.seek(0)
                msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
            except OSError:
                pass
            return False
        except ImportError:
            # The application runs on Windows; on other platforms, an existing
            # lock file is conservatively treated as active.
            return True
    finally:
        stream.close()


def _cache_paths(root=None):
    storage = Path(root).resolve() if root is not None else Path(app_data_root()).resolve()
    return storage, storage / 'build' / 'shared-inputs', storage / 'cache' / 'compiler'


def inspect_cache(root=None) -> dict:
    """Return cache size and item counts, recording per-cache inspection errors."""
    storage, profiles, compiler = _cache_paths(root)
    result = {'ok': True, 'caches': {}, 'errors': []}
    for name, path in (('shared_inputs', profiles), ('compiler', compiler)):
        try:
            _safe_tree(path, storage)
            size, files = _measure(path)
            result['caches'][name] = {'path': str(path), 'bytes': size, 'files': files}
        except Exception as exc:
            result['ok'] = False
            result['errors'].append({'path': str(path), 'error': str(exc)})
    return result


def clear_caches(root=None) -> dict:
    """Manually clear only shared-input profiles and compiler object cache."""
    storage, profiles, compiler = _cache_paths(root)
    result = {'ok': True, 'bytes_removed': 0, 'files_removed': 0,
              'removed': [], 'skipped': [], 'errors': []}
    try:
        if _arduino_cli_running():
            result['ok'] = False
            result['errors'].append({'error': 'Arduino CLI is running; cache cleanup was refused.'})
            return result
    except Exception as exc:
        result['ok'] = False
        result['errors'].append({'error': 'Could not verify whether Arduino CLI is running: ' + str(exc)})
        return result
    try:
        _safe_tree(profiles, storage)
        locked_profiles = [str(profile) for profile in _profile_slots(profiles)
                           if _profile_locked(profile)]
        if locked_profiles:
            result['ok'] = False
            result['errors'].append({
                'path': str(profiles),
                'error': 'Cache cleanup was refused because a shared-input profile is in use.',
                'locked_profiles': locked_profiles,
            })
            return result
    except Exception as exc:
        result['ok'] = False
        result['errors'].append({'name': 'shared_inputs', 'path': str(profiles),
                                 'error': 'Could not verify shared-input profile locks: ' + str(exc)})
        return result
    for name, path in (('shared_inputs', profiles), ('compiler', compiler)):
        try:
            _safe_tree(path, storage)
            byte_count, file_count = _remove_tree(path)
            result['bytes_removed'] += byte_count
            result['files_removed'] += file_count
            result['removed'].append({'name': name, 'path': str(path),
                                      'bytes': byte_count, 'files': file_count})
        except FileNotFoundError:
            result['skipped'].append({'name': name, 'path': str(path), 'reason': 'missing'})
        except Exception as exc:
            result['ok'] = False
            result['errors'].append({'name': name, 'path': str(path), 'error': str(exc)})
    return result


def _arduino_cli_running() -> bool:
    """Best-effort Windows process check; fail closed if inspection fails."""
    completed = subprocess.run(
        ['tasklist', '/FI', 'IMAGENAME eq arduino-cli.exe', '/FO', 'CSV', '/NH'],
        capture_output=True, text=True, check=True,
        creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
    return any('arduino-cli.exe' in line.lower() for line in completed.stdout.splitlines())


def _profile_slots(profile_root: Path):
    if not profile_root.exists():
        return []
    if not profile_root.is_dir():
        raise ValueError(f'Корень профилей не является каталогом: {profile_root}')
    slots = []
    for item in profile_root.iterdir():
        if _is_reparse(item):
            raise ValueError(f'Ссылка в корне профилей запрещена: {item}')
        if item.is_dir():
            slots.append(item)
    return sorted(slots, key=lambda p: (p.stat().st_mtime, p.name), reverse=True)


def _prune_profiles(storage: Path, path: Path, now: float):
    summary = {'bytes_removed': 0, 'files_removed': 0, 'removed': [],
               'skipped': [], 'errors': []}
    try:
        _safe_tree(path, storage)
        slots = _profile_slots(path)
        # Always preserve the newest configured number, even if they are stale.
        total = 0
        for slot in slots:
            _safe_tree(slot, storage)
            total += _measure(slot)[0]
        for slot in reversed(slots[KEEP_NEWEST_PROFILES:]):
            try:
                if _profile_locked(slot):
                    summary['skipped'].append({'path': str(slot), 'reason': 'locked'})
                    continue
                stale = now - slot.stat().st_mtime > PROFILE_MAX_AGE_SECONDS
                over_limit = total > PROFILE_CACHE_LIMIT_BYTES
                if not stale and not over_limit:
                    continue
                _safe_tree(slot, storage)
                byte_count, file_count = _remove_tree(slot)
                total -= byte_count
                summary['bytes_removed'] += byte_count
                summary['files_removed'] += file_count
                summary['removed'].append({'path': str(slot), 'bytes': byte_count,
                                           'files': file_count,
                                           'reason': 'age' if stale else 'size_limit'})
            except Exception as exc:
                summary['errors'].append({'path': str(slot), 'error': str(exc)})
    except Exception as exc:
        summary['errors'].append({'path': str(path), 'error': str(exc)})
    return summary


def _prune_temp_root(storage: Path, path: Path, now: float):
    summary = {'bytes_removed': 0, 'files_removed': 0, 'removed': [],
               'skipped': [], 'errors': []}
    try:
        _safe_tree(path, storage)
        if not path.exists():
            return summary
        for item in path.iterdir():
            try:
                _safe_tree(item, storage)
                if not item.is_dir():
                    summary['skipped'].append({'path': str(item), 'reason': 'not_directory'})
                    continue
                # Include child timestamps so writes to an existing file keep
                # a long-running operation's directory alive.
                latest_mtime = item.stat().st_mtime
                for parent, dirs, files in os.walk(item, followlinks=False):
                    for child in dirs + files:
                        latest_mtime = max(latest_mtime, (Path(parent) / child).stat().st_mtime)
                if now - latest_mtime <= TEMP_MAX_AGE_SECONDS:
                    summary['skipped'].append({'path': str(item), 'reason': 'recent'})
                    continue
                byte_count, file_count = _remove_tree(item)
                summary['bytes_removed'] += byte_count
                summary['files_removed'] += file_count
                summary['removed'].append({'path': str(item), 'bytes': byte_count,
                                           'files': file_count})
            except Exception as exc:
                summary['errors'].append({'path': str(item), 'error': str(exc)})
    except Exception as exc:
        summary['errors'].append({'path': str(path), 'error': str(exc)})
    return summary


def prune_stale(root=None, *, now=None) -> dict:
    """Prune old/over-quota profiles and old upload/export temp directories.

    Compiler object cache is intentionally excluded from automatic pruning.
    """
    storage, profiles, _compiler = _cache_paths(root)
    now = time.time() if now is None else float(now)
    details = {
        'shared_inputs': _prune_profiles(storage, profiles, now),
        'upload_artifacts': _prune_temp_root(storage, storage / 'build' / 'upload-artifacts', now),
        'ready_upload_artifacts': _prune_temp_root(storage, storage / 'build' / 'ready-upload-artifacts', now),
        'export_staging': _prune_temp_root(storage, storage / 'build' / 'export-staging', now),
    }
    removed = [entry for value in details.values() for entry in value['removed']]
    skipped = [entry for value in details.values() for entry in value['skipped']]
    errors = [entry for value in details.values() for entry in value['errors']]
    return {'ok': not errors, 'bytes_removed': sum(x['bytes'] for x in removed),
            'files_removed': sum(x['files'] for x in removed), 'removed': removed,
            'skipped': skipped, 'errors': errors, 'details': details}

# Singular aliases used by the editor service boundary.
def clear_cache(root=None) -> dict:
    return clear_caches(root)


def prune_cache(root=None, *, now=None) -> dict:
    return prune_stale(root, now=now)
