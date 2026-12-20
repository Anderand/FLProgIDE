"""Project-selectable ESP32 cores in isolated Arduino CLI data directories."""

import json
from pathlib import Path

from board_service import BoardService, CliError, make_fqbn, split_fqbn
from deployment import _atomic_write_text, read_cli_configuration

DEFAULT_ESP32_CORE_VERSION = '3.3.11'
ESP32_CORE_VERSIONS = (DEFAULT_ESP32_CORE_VERSION, '2.0.17', '2.0.9')
ESP32_INDEX_URL = 'https://espressif.github.io/arduino-esp32/package_esp32_index.json'

# These settings disable optional peripherals. Older cores may lack the menu.
_NEUTRAL_LEGACY_OPTIONS = {
    'JTAGAdapter': 'default', 'MSCOnBoot': 'default', 'DFUOnBoot': 'default',
    'EraseFlash': 'none',
}


def resolve_esp32_fqbn(cli, config, fqbn, version, settings=None):
    """Resolve saved options against the selected platform without modifying the project."""
    version = normalize_esp32_core_version(version)
    base, options = split_fqbn(fqbn)
    if not base.startswith('esp32:esp32:'):
        raise ValueError('Выберите плату ESP32.')
    service = BoardService(cli or '', config, Path(config).parent)
    details = service.details(base, settings)
    base = split_fqbn(details['fqbn'])[0]
    allowed = {menu['option']: {value['value'] for value in menu['values']}
               for menu in details['config_options']}
    resolved, notes, invalid = {}, [], []
    for key, value in options.items():
        if value in allowed.get(key, set()):
            resolved[key] = value
        elif (version != DEFAULT_ESP32_CORE_VERSION and key not in allowed
              and _NEUTRAL_LEGACY_OPTIONS.get(key) == value):
            notes.append('%s=%s: меню отсутствует в ядре %s' % (key, value, version))
        else:
            invalid.append('%s=%s' % (key, value))
    if invalid:
        raise ValueError('Ядро ESP32 %s не поддерживает параметры %s. '
                         'Выберите совместимые параметры платы или другую версию ядра.'
                         % (version, ', '.join(invalid)))
    effective = make_fqbn(base, resolved) if resolved else base
    service.details(effective, settings)
    return effective, notes


def normalize_esp32_core_version(value):
    """Missing values are projects created before core selection existed."""
    if value is None or value == '':
        return DEFAULT_ESP32_CORE_VERSION
    if value not in ESP32_CORE_VERSIONS:
        raise ValueError('Неизвестная версия ядра ESP32: ' + str(value))
    return value


def _core_data_root(configuration, version):
    data = Path(configuration['directories']['data']).resolve()
    return data if version == DEFAULT_ESP32_CORE_VERSION else data / 'core-data' / ('esp32-' + version)


def esp32_core_status(config, version, fqbn=None, cli=None):
    """Inspect local files only. This never installs or downloads a core."""
    version = normalize_esp32_core_version(version)
    try:
        config = Path(config)
        settings = read_cli_configuration(config, cli or '')
        root = _core_data_root(settings, version)
        platform = root / 'packages/esp32/hardware/esp32' / version
        if not (platform / 'boards.txt').is_file() or not (platform / 'platform.txt').is_file():
            return {'available': False, 'reason': 'Ядро ESP32 %s не установлено в %s.' % (version, root)}
        if fqbn:
            base, _ = split_fqbn(fqbn)
            if not base.startswith('esp32:esp32:'):
                return {'available': False, 'reason': 'Выберите плату ESP32.'}
            settings = dict(settings, directories=dict(settings['directories'], data=str(root)))
            service = BoardService(cli or '', config, config.parent)
            selected = service._installed_platform('esp32', 'esp32', settings)
            if not selected or selected['folder'].resolve() != platform.resolve():
                return {'available': False, 'reason': 'Выбранное ядро ESP32 перекрыто другим пакетом платы.'}
            effective, notes = resolve_esp32_fqbn(cli or '', config, fqbn, version, settings)
        else:
            effective, notes = None, []
        return {'available': True, 'reason': '', 'data_root': str(root),
                'effective_fqbn': effective, 'option_notes': notes}
    except (KeyError, OSError, ValueError, TypeError, CliError) as exc:
        return {'available': False, 'reason': str(exc)}


def esp32_core_config(config, version, cli=None, fqbn=None):
    """Return a CLI config with a private data root for the selected version."""
    version = normalize_esp32_core_version(version)
    status = esp32_core_status(config, version, fqbn, cli)
    if not status['available']:
        raise ValueError(status['reason'])
    config = Path(config)
    if version == DEFAULT_ESP32_CORE_VERSION:
        return config
    settings = read_cli_configuration(config, cli or '')
    settings.setdefault('directories', {})['data'] = status['data_root']
    settings['directories']['downloads'] = str(Path(status['data_root']) / 'downloads')
    settings.setdefault('board_manager', {})['additional_urls'] = [ESP32_INDEX_URL]
    output = Path(status['data_root']) / 'arduino-cli.json'
    serialized = json.dumps(settings, ensure_ascii=False, indent=2)
    if not output.exists() or output.read_text(encoding='utf-8') != serialized:
        _atomic_write_text(output, serialized)
    return output


def validate_esp32_board(cli, config, fqbn):
    """Validate board and saved menu options against the selected CLI config."""
    return BoardService(cli, config, Path(config).parent).details(fqbn)
