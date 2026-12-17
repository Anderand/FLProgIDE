"""Safe publication of firmware produced by one Arduino CLI compile."""
from __future__ import annotations

import hashlib
import json
import os
import re
import time
import uuid
from pathlib import Path

from shared_build_cache import regular_files
from firmware_hash import sha256_file


def _check_directory(path):
    path = Path(path)
    if path.is_symlink() or getattr(path.lstat(), 'st_file_attributes', 0) & 0x400:
        raise ValueError('Ссылка в каталоге экспорта не поддерживается: ' + str(path))


def create_staging(app_root):
    """Create and validate the private root for per-operation CLI output."""
    app_root = Path(app_root).resolve()
    build_root = app_root / 'build'
    build_root.mkdir(parents=True, exist_ok=True)
    _check_directory(build_root)
    root = build_root / 'export-staging'
    root.mkdir(parents=True, exist_ok=True)
    _check_directory(root)
    if root.resolve().parent != build_root.resolve():
        raise ValueError('Каталог временной сборки выходит за пределы приложения.')
    return root


def publish_payload(payload, app_root, project, fqbn, timestamp, compile_seconds, esp32_core_version=None):
    """Validate and atomically publish this build's complete output directory."""
    payload = Path(payload).absolute()
    _check_directory(payload)
    staging_root = Path(app_root).resolve() / 'build' / 'export-staging'
    _check_directory(staging_root)
    _check_directory(payload.parent)
    staging_root = staging_root.resolve()
    payload = payload.resolve()
    payload.relative_to(staging_root)
    files = regular_files(payload)
    nonempty = {name: path for name, path in files.items() if path.stat().st_size > 0}
    if not nonempty:
        raise ValueError('Сборка не создала непустых файлов прошивки.')
    auxiliary = {'.map', '.json', '.txt', '.o', '.a', '.d', '.csv', '.log'}
    if not any(Path(name).suffix.casefold() not in auxiliary for name in nonempty):
        raise ValueError('Найдены только служебные файлы сборки; результат не содержит файла прошивки.')

    records = []
    for name, path in sorted(files.items()):
        if name.casefold() == 'flp2-export.json':
            raise ValueError('Выходной файл использует зарезервированное имя flp2-export.json.')
        resolved = path.resolve()
        resolved.relative_to(payload)
        size, digest = sha256_file(path)
        records.append({'path': name, 'size': size, 'sha256': digest})
    metadata = {'fqbn': fqbn, 'source_project': str(Path(project).resolve()),
                'timestamp': timestamp, 'build_seconds': compile_seconds, 'files': records}
    if esp32_core_version is not None:
        metadata['esp32_core_version'] = esp32_core_version
    (payload / 'flp2-export.json').write_text(
        json.dumps(metadata, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')

    project_path = Path(project).resolve()
    slug = re.sub(r'[^A-Za-z0-9._-]+', '_', project_path.name).strip('._-') or 'project'
    path_hash = hashlib.sha256(os.path.normcase(str(project_path)).encode('utf-8')).hexdigest()[:12]
    firmware_root = Path(app_root).resolve() / 'firmware'
    firmware_root.mkdir(parents=True, exist_ok=True)
    _check_directory(firmware_root)
    parent = firmware_root / (slug[:64] + '-' + path_hash)
    parent.mkdir(parents=True, exist_ok=True)
    _check_directory(parent)
    if parent.resolve().parent != firmware_root.resolve():
        raise ValueError('Каталог опубликованных файлов выходит за пределы приложения.')
    destination = parent / (time.strftime('%Y%m%d-%H%M%S') + '-' + uuid.uuid4().hex)
    # Both paths are on the same volume, so directory rename publishes everything at once.
    if destination.exists():
        raise FileExistsError('Папка экспорта уже существует: ' + str(destination))
    os.rename(str(payload), str(destination))
    return str(destination), [str(destination / name) for name in sorted(files)]
