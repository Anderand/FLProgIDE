"""Portable per-sketch ESP32 core preference."""
import json
import os
import tempfile
from pathlib import Path

from esp32_core import DEFAULT_ESP32_CORE_VERSION, normalize_esp32_core_version

PROJECT_CORE_FILE = '.flprog-ide.json'


def load_project_core(project):
    if not project:
        return DEFAULT_ESP32_CORE_VERSION
    path = Path(project) / PROJECT_CORE_FILE
    if not path.exists():
        return DEFAULT_ESP32_CORE_VERSION
    data = json.loads(path.read_text(encoding='utf-8-sig'))
    if not isinstance(data, dict):
        raise ValueError('Некорректные настройки проекта: ' + str(path))
    return normalize_esp32_core_version(data.get('esp32_core_version'))


def save_project_core(project, version):
    path = Path(project) / PROJECT_CORE_FILE
    version = normalize_esp32_core_version(version)
    data = json.loads(path.read_text(encoding='utf-8-sig')) if path.exists() else {}
    if not isinstance(data, dict):
        raise ValueError('Некорректные настройки проекта: ' + str(path))
    data['esp32_core_version'] = version
    fd, temporary = tempfile.mkstemp(prefix=path.name + '.', suffix='.tmp', dir=str(path.parent))
    try:
        with os.fdopen(fd, 'w', encoding='utf-8', newline='\n') as stream:
            json.dump(data, stream, ensure_ascii=False, indent=2)
            stream.write('\n')
        os.replace(temporary, str(path))
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def project_build_core(project, fqbn, firmware_package=None):
    # Prebuilt firmware and other architectures do not use an ESP32 compiler.
    if firmware_package or not str(fqbn or '').startswith('esp32:esp32:'):
        return DEFAULT_ESP32_CORE_VERSION
    return load_project_core(project)
