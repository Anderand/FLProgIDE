"""Isolate Arduino CLI build caches when custom build properties are used."""
import hashlib
import json
from pathlib import Path

from deployment import _atomic_write_text, app_data_root, read_cli_configuration


def prepare_core_cache_config(command, profile_dir=None):
    """Return a command using a stable, private cache for its build properties.

    Arduino CLI's global core key includes the FQBN and core path, but does not
    include arbitrary build-property overrides. Preserve their order because a
    repeated property can override an earlier value.
    """
    command = list(command)
    properties = []
    for index, arg in enumerate(command):
        if arg in ('--build-property', '--build-properties'):
            if index + 1 >= len(command):
                raise ValueError('Не указано значение свойства сборки.')
            properties.append(command[index + 1])
        elif arg.startswith('--build-property='):
            properties.append(arg.split('=', 1)[1])
    if not properties:
        return command
    if '--config-file' not in command:
        raise ValueError('Не указана конфигурация Arduino CLI.')
    config_index = command.index('--config-file') + 1
    if config_index >= len(command):
        raise ValueError('Не указан файл конфигурации Arduino CLI.')
    config = Path(command[config_index]).resolve()
    if not config.is_file():
        raise ValueError('Файл конфигурации Arduino CLI не найден.')
    settings = read_cli_configuration(config, command[0])
    cache = settings.setdefault('build_cache', {})
    base = Path(cache.get('path') or app_data_root() / 'cache/compiler')
    if not base.is_absolute():
        base = config.parent / base
    base = base.resolve()
    # Do not inherit fallback caches, which may contain incompatible cores.
    cache.pop('extra_paths', None)
    cache['path'] = str(base)  # Include the original cache location in the key.
    cache['compilations_before_purge'] = 0
    identity = json.dumps({'config': settings, 'properties': properties},
                          sort_keys=True, ensure_ascii=False, separators=(',', ':'))
    key = hashlib.sha256(identity.encode('utf-8')).hexdigest()
    cache['path'] = str(base / 'variants' / key)
    directory = Path(profile_dir) if profile_dir is not None else app_data_root() / 'config/core-cache-profiles'
    destination = directory / (key + '.json')
    serialized = json.dumps(settings, ensure_ascii=False, sort_keys=True, indent=2)
    if not destination.is_file() or destination.read_text(encoding='utf-8') != serialized:
        _atomic_write_text(destination, serialized)
    command[config_index] = str(destination.resolve())
    return command
