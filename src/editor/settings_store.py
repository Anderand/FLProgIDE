"""Locked, atomic settings JSON storage. Compatible with Python 3.8.

Only settings.json uses this module; SDK/CLI configuration is independent.
"""
import copy
import json
import os
import tempfile
import threading
import time
import uuid
import warnings
from contextlib import contextmanager
from pathlib import Path


class SettingsError(OSError):
    """Settings cannot be recovered safely; never replace with defaults."""


_threads = {}
_threads_guard = threading.Lock()
_missing = object()


@contextmanager
def _lock(path, timeout=30):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    key = os.path.normcase(str(path.resolve()))
    with _threads_guard:
        guard = _threads.setdefault(key, threading.RLock())
    with guard:
        # OS lock is released on process exit, including crashes. No stale lock deletion.
        with path.with_name(path.name + '.lock').open('a+b') as handle:
            handle.seek(0, os.SEEK_END)
            if handle.tell() == 0:
                handle.write(b'\0')
                handle.flush()
            deadline = time.monotonic() + timeout
            while True:
                try:
                    handle.seek(0)
                    if os.name == 'nt':
                        import msvcrt
                        msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                    else:
                        import fcntl
                        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except OSError:
                    if time.monotonic() >= deadline:
                        raise SettingsError('Истекло время ожидания блокировки настроек: ' + str(path))
                    time.sleep(0.025)
            try:
                yield
            finally:
                handle.seek(0)
                if os.name == 'nt':
                    msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def _object(raw):
    value = json.loads(raw.decode('utf-8-sig'))
    if not isinstance(value, dict):
        raise ValueError('Настройки должны содержать JSON-объект')
    return value


def _atomic(path, raw):
    path = Path(path)
    descriptor, name = tempfile.mkstemp(prefix=path.name + '.', suffix='.tmp', dir=str(path.parent))
    try:
        with os.fdopen(descriptor, 'wb') as handle:
            handle.write(raw)
            handle.flush()
            os.fsync(handle.fileno())
        # Windows readers/antivirus can briefly hold a non-delete-sharing handle.
        # Keep the complete old file until replacement succeeds; never truncate it.
        deadline = time.monotonic() + 5
        while True:
            try:
                os.replace(name, str(path))
                break
            except PermissionError:
                if time.monotonic() >= deadline:
                    raise
                time.sleep(0.01)
    finally:
        try:
            os.unlink(name)
        except FileNotFoundError:
            pass


def _quarantine(path, raw):
    dest = path.with_name(path.name + '.corrupt.' + time.strftime('%Y%m%d_%H%M%S') + '.' + uuid.uuid4().hex)
    _atomic(dest, raw)
    return dest


def _notify(path, message, callback):
    record = time.strftime('%Y-%m-%d %H:%M:%S ') + message
    with path.with_name(path.name + '.recovery.log').open('a', encoding='utf-8') as handle:
        handle.write(record + '\n')
        handle.flush()
    if callback:
        callback(message)
    else:
        warnings.warn(message, RuntimeWarning)


def _read_locked(path, defaults, callback):
    backup = path.with_name(path.name + '.bak')
    raw = path.read_bytes() if path.exists() else None
    if raw is not None:
        try:
            data = _object(raw)
        except (ValueError, UnicodeError):
            data = None
        if data is not None:
            # A valid primary is always eligible as the last known good backup.
            if not backup.exists() or backup.read_bytes() != raw:
                if backup.exists():
                    try:
                        _object(backup.read_bytes())
                    except (ValueError, UnicodeError):
                        _quarantine(backup, backup.read_bytes())
                _atomic(backup, raw)
            return data
        quarantined = _quarantine(path, raw)
    else:
        quarantined = None
    if backup.exists():
        try:
            good = backup.read_bytes()
            data = _object(good)
        except (ValueError, UnicodeError) as exc:
            raise SettingsError('Настройки и резерв повреждены; файлы сохранены без сброса: ' + str(path)) from exc
        _atomic(path, good)
        _notify(path, 'Настройки восстановлены из ' + str(backup) + '; оригинал: ' + str(quarantined), callback)
        return data
    if raw is not None:
        raise SettingsError('Настройки повреждены, исправный резерв отсутствует; оригинал: ' + str(quarantined))
    return copy.deepcopy(defaults or {})


def load_settings(path, defaults=None, on_recovery=None, *, seed=False):
    path = Path(path)
    with _lock(path):
        absent = not path.exists() and not path.with_name(path.name + ".bak").exists()
        data = _read_locked(path, defaults, on_recovery)
        if seed and absent:
            raw = json.dumps(data, ensure_ascii=False, indent=2, allow_nan=False).encode("utf-8")
            _atomic(path, raw)
            _atomic(path.with_name(path.name + ".bak"), raw)
        return data


def _merge(latest, baseline, wanted):
    """Apply only local changes; preserve concurrent unknown keys, nested maps and deletions."""
    result = copy.deepcopy(latest)
    for key in set(baseline) | set(wanted):
        before, after = baseline.get(key, _missing), wanted.get(key, _missing)
        if before == after:
            continue
        if after is _missing:
            result.pop(key, None)
        elif isinstance(after, dict) and isinstance(result.get(key), dict) and (isinstance(before, dict) or before is _missing):
            result[key] = _merge(result[key], before if isinstance(before, dict) else {}, after)
        else:
            result[key] = copy.deepcopy(after)
    return result


def save_settings(path, data, baseline=None, on_recovery=None):
    if not isinstance(data, dict):
        raise SettingsError('Настройки должны содержать JSON-объект')
    try:
        # Reject bad local state before reading/recovering/touching primary or backup.
        json.dumps(data, ensure_ascii=False, allow_nan=False)
    except (ValueError, TypeError) as exc:
        raise SettingsError('Настройки содержат значение, несовместимое с JSON: ' + str(exc)) from exc
    path = Path(path)
    with _lock(path):
        latest = _read_locked(path, {}, on_recovery)
        # No baseline means an explicit update, not deletion of keys absent from the caller.
        merged = _merge(latest, baseline if baseline is not None else {}, data)
        try:
            raw = json.dumps(merged, ensure_ascii=False, indent=2, allow_nan=False).encode('utf-8')
        except (ValueError, TypeError) as exc:
            raise SettingsError('Объединённые настройки несовместимы с JSON: ' + str(exc)) from exc
        _object(raw)
        _atomic(path, raw)
        _atomic(path.with_name(path.name + '.bak'), raw)
        return merged
