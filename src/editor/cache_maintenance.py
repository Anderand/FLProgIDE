"""Safe inspection and maintenance of FLProg's disposable build caches."""
from __future__ import annotations

import errno
import json
import os
import re
import subprocess
import time
from pathlib import Path

from deployment import app_data_root
from shared_build_cache import cache_maintenance_lock

PROFILE_MAX_AGE_SECONDS = 30 * 24 * 60 * 60
TEMP_MAX_AGE_SECONDS = 7 * 24 * 60 * 60
PROFILE_CACHE_LIMIT_BYTES = 1024 * 1024 * 1024
EXACT_CACHE_LIMIT_BYTES = 2 * 1024 * 1024 * 1024
EXACT_CACHE_MAX_ENTRIES = 16
KEEP_NEWEST_PROFILES = 3
KEEP_NEWEST_COMPILER_OBJECTS = 3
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
            info = item.lstat()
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


def _lock_file_busy(lock_path: Path) -> bool:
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


def _profile_locked(profile: Path) -> bool:
    return _lock_file_busy(profile / '.build.lock')


def _active_builds(storage: Path):
    root = storage / 'build' / 'active-builds'
    if not root.exists():
        return []
    active = []
    for path in root.glob('*.lock'):
        if _lock_file_busy(path):
            active.append(str(path))
    return active


def _cache_paths(root=None):
    storage = Path(root).resolve() if root is not None else Path(app_data_root()).resolve()
    return storage, storage / 'build' / 'shared-inputs', storage / 'cache' / 'compiler'


def inspect_cache(root=None) -> dict:
    """Return cache size and item counts, recording per-cache inspection errors."""
    storage, profiles, compiler = _cache_paths(root)
    result = {'ok': True, 'caches': {}, 'errors': []}
    for name, path in (('shared_inputs', profiles), ('compiler', compiler),
                       ('exact_artifacts', storage / 'build' / 'exact-artifacts')):
        try:
            _safe_tree(path, storage)
            size, files = _measure(path)
            result['caches'][name] = {'path': str(path), 'bytes': size, 'files': files}
        except Exception as exc:
            result['ok'] = False
            result['errors'].append({'path': str(path), 'error': str(exc)})
    return result


def _clear_caches_locked(root=None) -> dict:
    """Manually clear disposable build caches after checking active builds."""
    storage, profiles, compiler = _cache_paths(root)
    result = {'ok': True, 'bytes_removed': 0, 'files_removed': 0,
              'removed': [], 'skipped': [], 'errors': []}
    try:
        active_builds = _active_builds(storage)
        if active_builds:
            result['ok'] = False
            result['errors'].append({'path': str(storage / 'build'),
                'error': 'Очистка отклонена: выполняется сборка.', 'active_builds': active_builds})
            return result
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
    for name, path in (('shared_inputs', profiles), ('compiler', compiler),
                       ('exact_artifacts', storage / 'build' / 'exact-artifacts')):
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


def clear_caches(root=None) -> dict:
    storage, _profiles, _compiler = _cache_paths(root)
    with cache_maintenance_lock(storage / 'build'):
        return _clear_caches_locked(root)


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


def _prune_profiles(storage: Path, path: Path, now: float, limit_bytes=PROFILE_CACHE_LIMIT_BYTES):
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
                over_limit = total > limit_bytes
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


def _exact_entries(storage: Path, root: Path):
    """List only complete cache entries with the expected on-disk layout."""
    _safe_tree(root, storage)
    if not root.exists():
        return []
    entries = []
    for item in root.iterdir():
        if not item.is_dir() or not re.fullmatch(r'[0-9a-f]{64}', item.name):
            continue
        _safe_tree(item, storage)
        if {child.name for child in item.iterdir()} != {'manifest.json', 'payload'}:
            continue
        manifest = item / 'manifest.json'
        payload = item / 'payload'
        if not manifest.is_file() or not payload.is_dir() or manifest.stat().st_size > 1024 * 1024:
            continue
        try:
            data = json.loads(manifest.read_text(encoding='utf-8'))
            if not isinstance(data, dict) or not data or not all(
                    isinstance(name, str) and isinstance(value, list) and len(value) == 2 and
                    isinstance(value[0], int) and isinstance(value[1], str) and
                    re.fullmatch(r'[0-9a-f]{64}', value[1])
                    for name, value in data.items()):
                continue
        except (ValueError, OSError, UnicodeError):
            continue
        size, count = _measure(item)
        entries.append((manifest.stat().st_mtime, item, size, count))
    return sorted(entries, key=lambda entry: (entry[0], entry[1].name))


def _prune_exact_artifacts(storage: Path, root: Path, now: float):
    summary = {'bytes_removed': 0, 'files_removed': 0, 'removed': [],
               'skipped': [], 'errors': []}
    try:
        entries = _exact_entries(storage, root)
        total = sum(entry[2] for entry in entries)
        count = len(entries)
        for stamp, item, size, _files in entries:
            stale = now - stamp > PROFILE_MAX_AGE_SECONDS
            if not stale and count <= EXACT_CACHE_MAX_ENTRIES and total <= EXACT_CACHE_LIMIT_BYTES:
                break
            _safe_tree(item, storage)
            byte_count, file_count = _remove_tree(item)
            total -= size
            count -= 1
            summary['bytes_removed'] += byte_count
            summary['files_removed'] += file_count
            summary['removed'].append({'path': str(item), 'bytes': byte_count, 'files': file_count,
                                       'reason': 'age' if stale else 'size_limit'})
    except Exception as exc:
        summary['errors'].append({'path': str(root), 'error': str(exc)})
    return summary


def _compiler_objects(storage: Path, compiler: Path, category: str):
    root = compiler / category
    _safe_tree(root, storage)
    if not root.exists():
        return []
    objects = []
    for item in root.iterdir():
        if _is_reparse(item):
            raise ValueError(f'Ссылка в кэше компилятора запрещена: {item}')
        if not item.is_dir() or not re.fullmatch(r'[0-9a-fA-F]{32}', item.name):
            continue
        _safe_tree(item, storage)
        latest_mtime = item.stat().st_mtime
        for parent, dirs, files in os.walk(item, followlinks=False):
            for child in dirs + files:
                latest_mtime = max(latest_mtime, (Path(parent) / child).stat().st_mtime)
        objects.append((latest_mtime, item))
    return sorted(objects, key=lambda value: (value[0], value[1].name.casefold()))


def _compiler_sketch_objects(storage: Path, compiler: Path):
    """Collect sketch caches from the default and isolated property profiles."""
    roots = [compiler]
    variants = compiler / 'variants'
    _safe_tree(variants, storage)
    if variants.exists():
        roots.extend(item for item in variants.iterdir()
                     if item.is_dir() and re.fullmatch(r'[0-9a-f]{64}', item.name))
    objects = [entry for root in roots for entry in _compiler_objects(storage, root, 'sketches')]
    return sorted(objects, key=lambda value: (value[0], str(value[1]).casefold()))


def _prune_total_cache(storage: Path, profiles: Path, compiler: Path,
                       total_cache_limit_mib: int) -> dict:
    """Soft quota: prune only recognized compiler objects, after preserving profile policy."""
    summary = {'bytes_removed': 0, 'files_removed': 0, 'removed': [],
               'skipped': [], 'errors': [], 'bytes_before': 0, 'bytes_after': 0}
    limit_bytes = total_cache_limit_mib * 1024 * 1024
    try:
        active = _active_builds(storage)
        if active:
            summary['skipped'].append({'reason': 'active_build', 'active_builds': active})
            return summary
        if _arduino_cli_running():
            summary['skipped'].append({'reason': 'arduino_cli_running'})
            return summary
        _safe_tree(profiles, storage)
        locked_profiles = [str(profile) for profile in _profile_slots(profiles)
                           if _profile_locked(profile)]
        if locked_profiles:
            summary['skipped'].append({'reason': 'profile_locked', 'profiles': locked_profiles})
            return summary
        _safe_tree(compiler, storage)
        exact = storage / 'build' / 'exact-artifacts'
        _safe_tree(exact, storage)
        profile_bytes = _measure(profiles)[0]
        compiler_bytes = _measure(compiler)[0]
        total_bytes = profile_bytes + compiler_bytes + _measure(exact)[0]
        summary['bytes_before'] = total_bytes
        if total_bytes > limit_bytes:
            entries = _exact_entries(storage, exact)
            # Retain the three newest exact builds, as for compiler objects.
            for _stamp, item, _size, _files in entries[:-KEEP_NEWEST_COMPILER_OBJECTS]:
                if total_bytes <= limit_bytes:
                    break
                _safe_tree(item, storage)
                byte_count, file_count = _remove_tree(item)
                total_bytes -= byte_count
                summary['bytes_removed'] += byte_count
                summary['files_removed'] += file_count
                summary['removed'].append({'path': str(item), 'name': item.name,
                    'category': 'exact_artifacts', 'bytes': byte_count, 'files': file_count,
                    'reason': 'total_cache_limit'})
        # Keep core archives until an explicit clear, even above the soft quota.
        objects = _compiler_sketch_objects(storage, compiler) if total_bytes > limit_bytes else []
        for _last_used, item in objects[:-KEEP_NEWEST_COMPILER_OBJECTS]:
            if total_bytes <= limit_bytes:
                break
            if _profile_locked(item):
                summary['skipped'].append({'path': str(item), 'reason': 'locked'})
                continue
            _safe_tree(item, storage)
            byte_count, file_count = _remove_tree(item)
            total_bytes -= byte_count
            summary['bytes_removed'] += byte_count
            summary['files_removed'] += file_count
            summary['removed'].append({'path': str(item), 'name': item.name,
                'category': 'sketches', 'bytes': byte_count, 'files': file_count,
                'reason': 'total_cache_limit'})
        summary['bytes_after'] = total_bytes
        if total_bytes > limit_bytes:
            summary['skipped'].append({'reason': 'soft_limit_unmet',
                'limit_bytes': limit_bytes, 'remaining_bytes': total_bytes})
    except Exception as exc:
        summary['errors'].append({'path': str(compiler), 'error': str(exc)})
    return summary


def _prune_stale_locked(root=None, *, now=None, profile_limit_mib=1024,
                        total_cache_limit_mib=0) -> dict:
    """Prune old/over-quota profiles and old upload/export temp directories.

    Compiler objects are excluded unless a nonzero total soft limit is explicitly configured.
    """
    storage, profiles, _compiler = _cache_paths(root)
    now = time.time() if now is None else float(now)
    if (not isinstance(profile_limit_mib, int) or isinstance(profile_limit_mib, bool) or
            not 64 <= profile_limit_mib <= 65536):
        profile_limit_mib = 1024
    if (not isinstance(total_cache_limit_mib, int) or isinstance(total_cache_limit_mib, bool) or
            (total_cache_limit_mib != 0 and not 64 <= total_cache_limit_mib <= 65536)):
        total_cache_limit_mib = 0
    limit_bytes = profile_limit_mib * 1024 * 1024
    active_builds = _active_builds(storage)
    if active_builds:
        skipped = [{'path': path, 'reason': 'active_build'} for path in active_builds]
        return {'ok': True, 'bytes_removed': 0, 'files_removed': 0, 'removed': [],
                'skipped': skipped, 'errors': [], 'details': {}}
    details = {
        'shared_inputs': _prune_profiles(storage, profiles, now, limit_bytes),
        'exact_artifacts': _prune_exact_artifacts(storage, storage / 'build' / 'exact-artifacts', now),
        'upload_artifacts': _prune_temp_root(storage, storage / 'build' / 'upload-artifacts', now),
        'ready_upload_artifacts': _prune_temp_root(storage, storage / 'build' / 'ready-upload-artifacts', now),
        'export_staging': _prune_temp_root(storage, storage / 'build' / 'export-staging', now),
    }
    if total_cache_limit_mib:
        details['total_cache'] = _prune_total_cache(storage, profiles, _compiler,
                                                    total_cache_limit_mib)
    removed = [entry for value in details.values() for entry in value['removed']]
    skipped = [entry for value in details.values() for entry in value['skipped']]
    errors = [entry for value in details.values() for entry in value['errors']]
    return {'ok': not errors, 'bytes_removed': sum(x['bytes'] for x in removed),
            'files_removed': sum(x['files'] for x in removed), 'removed': removed,
            'skipped': skipped, 'errors': errors, 'details': details}


def prune_stale(root=None, *, now=None, profile_limit_mib=1024,
                total_cache_limit_mib=0) -> dict:
    storage, _profiles, _compiler = _cache_paths(root)
    with cache_maintenance_lock(storage / 'build'):
        return _prune_stale_locked(root, now=now, profile_limit_mib=profile_limit_mib,
                                   total_cache_limit_mib=total_cache_limit_mib)

# Singular aliases used by the editor service boundary.
def clear_cache(root=None) -> dict:
    return clear_caches(root)


def prune_cache(root=None, *, now=None, profile_limit_mib=1024,
                total_cache_limit_mib=0) -> dict:
    return prune_stale(root, now=now, profile_limit_mib=profile_limit_mib,
                       total_cache_limit_mib=total_cache_limit_mib)
