"""Safe, cancellable project archive creation for the FLProg IDE."""
from __future__ import annotations

import hashlib
import os
import tempfile
import time
import zipfile
from pathlib import Path


ARCHIVE_OMIT_ROOT_DIRS = {'build', '.build', 'cache', '.cache', 'caches', 'logs', '.logs'}
CHUNK_SIZE = 1024 * 1024
_UNSET = object()


class ArchiveCancelled(Exception):
    """Raised when the caller requests cancellation before archive publication."""


def _is_reparse(path):
    try:
        st = path.lstat()
    except OSError:
        raise
    return path.is_symlink() or bool(getattr(st, 'st_file_attributes', 0) & 0x400)


def project_archive_entries(project):
    project = Path(project)
    if _is_reparse(project):
        raise ValueError('Папка скетча не должна быть ссылкой: ' + str(project))
    files, empty_dirs, omitted = [], [], []

    def onerror(exc):
        raise exc

    for current, directories, names in os.walk(str(project), topdown=True,
                                               onerror=onerror, followlinks=False):
        current_path = Path(current)
        if current_path.resolve() == project.resolve():
            omitted.extend(current_path / name for name in directories
                           if name.casefold() in ARCHIVE_OMIT_ROOT_DIRS)
            directories[:] = [name for name in directories
                              if name.casefold() not in ARCHIVE_OMIT_ROOT_DIRS]
        for name in directories + names:
            path = current_path / name
            if _is_reparse(path):
                raise ValueError('Ссылки в скетче не поддерживаются: ' + str(path))
        if not directories and not names:
            empty_dirs.append(current_path)
        files.extend(current_path / name for name in names)
    return files, empty_dirs, omitted


def _check_cancel(cancel_event):
    if cancel_event is not None and cancel_event.is_set():
        raise ArchiveCancelled('Создание архива отменено; прежний архив сохранён.')


def _notify(progress, stage, done, total):
    if progress is not None:
        progress(stage, done, total)


def _file_hash(path, cancel_event=None, progress=None, stage='Проверка файлов', done=0, total=0):
    digest = hashlib.sha256()
    with Path(path).open('rb') as stream:
        while True:
            _check_cancel(cancel_event)
            chunk = stream.read(CHUNK_SIZE)
            if not chunk:
                break
            digest.update(chunk)
            done += len(chunk)
            _notify(progress, stage, done, total)
    return digest.hexdigest()


def _snapshot(project, cancel_event=None, progress=None, stage='Проверка проекта'):
    files, empty_dirs, omitted = project_archive_entries(project)
    total = 0
    for path in files:
        _check_cancel(cancel_event)
        total += path.stat().st_size
    hashes = {}
    done = 0
    _notify(progress, stage, 0, total)
    for path in files:
        _check_cancel(cancel_event)
        hashes[path.relative_to(project).as_posix()] = _file_hash(
            path, cancel_event, progress, stage, done, total)
        done += path.stat().st_size
        _notify(progress, stage, done, total)
    return (hashes,
            sorted(path.relative_to(project).as_posix() for path in empty_dirs),
            sorted(path.name.casefold() for path in omitted))


def project_archive_snapshot(project):
    return _snapshot(Path(project))


def project_file_snapshot(files, project):
    return {path.relative_to(project).as_posix(): _file_hash(path) for path in files}


def project_zip_snapshot(archive, project_name, cancel_event=None, progress=None):
    files, empty_dirs = {}, []
    prefix = project_name + '/'
    total = sum(info.file_size for info in archive.infolist() if not info.is_dir())
    done = 0
    for info in archive.infolist():
        _check_cancel(cancel_event)
        name = info.filename.replace('\\', '/')
        if name.endswith('/'):
            relative = name[len(prefix):-1] if name.startswith(prefix) else None
            if relative:
                empty_dirs.append(relative)
            continue
        if not name.startswith(prefix):
            raise ValueError('В ZIP обнаружена запись вне папки проекта: ' + name)
        relative = name[len(prefix):]
        digest = hashlib.sha256()
        with archive.open(info, 'r') as stream:
            while True:
                _check_cancel(cancel_event)
                chunk = stream.read(CHUNK_SIZE)
                if not chunk:
                    break
                digest.update(chunk)
                done += len(chunk)
                _notify(progress, 'Проверка ZIP', done, total)
        files[relative] = digest.hexdigest()
    return files, sorted(empty_dirs)


def _is_inside(path, directory):
    try:
        Path(path).resolve().relative_to(Path(directory).resolve())
        return True
    except ValueError:
        return False


def destination_signature(destination):
    """Return a stable-enough identity for detecting an archive changed after selection."""
    try:
        stat = Path(destination).stat()
    except FileNotFoundError:
        return None
    if not Path(destination).is_file():
        raise ValueError('Путь назначения не является файлом.')
    return (getattr(stat, 'st_dev', None), getattr(stat, 'st_ino', None),
            getattr(stat, 'st_mtime_ns', int(stat.st_mtime * 1000000000)), stat.st_size)


def create_project_archive(project, destination, *, cancel_event=None, progress=None,
                           expected_destination=_UNSET):
    """Build and atomically publish a verified ZIP. Existing destination survives failures."""
    project = Path(project).resolve()
    destination = Path(destination).resolve()
    if not project.is_dir():
        raise ValueError('Папка проекта не найдена: ' + str(project))
    if _is_inside(destination, project):
        raise ValueError('ZIP-архив нужно сохранить вне папки проекта.')
    if expected_destination is _UNSET:
        expected_destination = destination_signature(destination)
    destination.parent.mkdir(parents=True, exist_ok=True)
    staged = None
    try:
        _check_cancel(cancel_event)
        files, empty_dirs, omitted = project_archive_entries(project)
        expected = _snapshot(project, cancel_event, progress, 'Подготовка снимка')
        total = sum(path.stat().st_size for path in files)
        done = 0
        _notify(progress, 'Запись ZIP', 0, total)
        with tempfile.NamedTemporaryFile(prefix='.' + destination.name + '.', suffix='.tmp',
                                         dir=str(destination.parent), delete=False) as stream:
            staged = Path(stream.name)
        with zipfile.ZipFile(staged, mode='w', compression=zipfile.ZIP_DEFLATED) as archive:
            for directory in empty_dirs:
                _check_cancel(cancel_event)
                archive.writestr((Path(project.name) / directory.relative_to(project)).as_posix() + '/', '')
            for source in files:
                _check_cancel(cancel_event)
                archive_name = (Path(project.name) / source.relative_to(project)).as_posix()
                info = zipfile.ZipInfo.from_file(str(source), archive_name)
                info.compress_type = zipfile.ZIP_DEFLATED
                with source.open('rb') as input_stream, archive.open(info, 'w') as output_stream:
                    while True:
                        _check_cancel(cancel_event)
                        chunk = input_stream.read(CHUNK_SIZE)
                        if not chunk:
                            break
                        output_stream.write(chunk)
                        done += len(chunk)
                        _notify(progress, 'Запись ZIP', done, total)
        _check_cancel(cancel_event)
        with zipfile.ZipFile(staged, mode='r') as archive:
            actual_zip = project_zip_snapshot(archive, project.name, cancel_event, progress)
        if actual_zip != (expected[0], expected[1]):
            raise OSError('Проверка ZIP не совпала с контрольным списком файлов проекта.')
        _check_cancel(cancel_event)
        current = _snapshot(project, cancel_event, progress, 'Проверка изменений проекта')
        if current != expected:
            raise OSError('Скетч изменился во время архивации; ZIP не опубликован.')
        _check_cancel(cancel_event)
        if destination_signature(destination) != expected_destination:
            raise OSError('Файл назначения изменился после выбора; прежний архив сохранён.')
        if expected_destination is None:
            if os.name == 'nt':
                # Windows rename refuses to replace a path created by another process.
                os.rename(str(staged), str(destination))
                staged = None
            else:
                # link() atomically publishes only when no destination exists.
                os.link(str(staged), str(destination))
                staged.unlink()
                staged = None
        else:
            # Existing archive is replaced only after its identity was rechecked.
            os.replace(str(staged), str(destination))
            staged = None
        return {'ok': True, 'destination': destination, 'omitted': omitted,
                'files': len(files), 'bytes': total}
    finally:
        if staged is not None:
            try:
                staged.unlink()
            except OSError:
                pass
