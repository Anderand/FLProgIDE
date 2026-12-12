"""ASCII-safe invocation wrapper for the recognized RP2040 6.0.0 linker recipe."""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

from board_service import BoardService, split_fqbn


PYTHON_EXECUTABLE = sys.executable
RUNNER_PATH = Path(__file__).with_name('rp2040_link_runner.py')
RECIPE_PROPERTY = 'recipe.c.combine.pattern'
RECOGNIZED_VERSION = '6.0.0'
RECOGNIZED_RECIPE = (
    '"{compiler.path}{compiler.c.elf.cmd}" "-L{build.path}" {compiler.c.elf.flags} '
    '{compiler.c.elf.extra_flags} {compiler.ldflags} '
    '"-Wl,--script={build.path}/memmap_default.ld" '
    '"-Wl,-Map,{build.path}/{build.project_name}.map" '
    '-o "{build.path}/{build.project_name}.elf" -Wl,--no-warn-rwx-segments '
    '-Wl,--start-group {object_files} "{build.path}/{archive_file}" '
    '"{build.path}/boot2.o" "{runtime.platform.path}/lib/{build.chip}/ota.o" '
    '{compiler.libraries.ldflags} "{runtime.platform.path}/lib/{build.chip}/{build.libpico}" '
    '"{runtime.platform.path}/lib/{build.chip}/{build.libpicow}"  {compiler.libbearssl} '
    '-lm -lc {build.flags.libstdcpp} -lc -Wl,--end-group'
)


def _windows_runtime():
    return os.name == 'nt'


def _contains_non_ascii(value):
    return any(ord(character) > 127 for character in str(value))


def _ui_language(work_root):
    try:
        settings = json.loads((Path(work_root) / 'config' / 'settings.json').read_text(encoding='utf-8-sig'))
    except (OSError, ValueError, TypeError):
        settings = {}
    return 'en' if isinstance(settings, dict) and settings.get('language') == 'en' else 'ru'


def _python_executable():
    executable = Path(PYTHON_EXECUTABLE)
    if executable.name.casefold() == 'pythonw.exe':
        sibling = executable.with_name('python.exe')
        if sibling.is_file():
            return str(sibling)
        return ''
    return str(executable)


def _last_option(command, option):
    result = None
    index = 0
    while index < len(command):
        value = str(command[index])
        if value == option and index + 1 < len(command):
            result = str(command[index + 1])
            index += 2
            continue
        prefix = option + '='
        if value.startswith(prefix):
            result = value[len(prefix):]
        index += 1
    return result


def _explicit_recipe_override(command):
    for index, item in enumerate(command):
        value = str(item)
        if value == '--build-properties':
            return 'build-properties file'
        if value.startswith('--build-properties='):
            return 'build-properties file'
        if value == '--build-property' and index + 1 < len(command):
            property_value = str(command[index + 1]).strip()
            if property_value.partition('=')[0].strip() == RECIPE_PROPERTY:
                return 'explicit build-property'
        if value.startswith('--build-property='):
            property_value = value.split('=', 1)[1].strip()
            if property_value.partition('=')[0].strip() == RECIPE_PROPERTY:
                return 'explicit build-property'
    return None


def _read_cli_config(path):
    """Read the app's JSON config without invoking Arduino CLI or parsing arbitrary YAML."""
    try:
        value = json.loads(Path(path).read_text(encoding='utf-8-sig'))
    except (OSError, ValueError, TypeError):
        return None
    return value if isinstance(value, dict) else None


def _platform_values(folder):
    values = {}
    suffix = '.windows' if _windows_runtime() else '.linux'
    for filename in ('platform.txt', 'platform.local.txt'):
        path = Path(folder) / filename
        if not path.exists():
            continue
        if path.is_symlink() or not path.is_file():
            raise ValueError('Файл настроек платформы недоступен как обычный файл.')
        for line in path.read_text(encoding='utf-8-sig').splitlines():
            line = line.strip()
            if not line or line.startswith('#') or '=' not in line:
                continue
            key, value = (part.strip() for part in line.split('=', 1))
            if key.endswith(suffix):
                values[key[:-len(suffix)]] = value
            elif not any(key.endswith(item) for item in ('.windows', '.linux', '.macosx')):
                values[key] = value
    return values


def _configuration(config, config_path):
    directories = config.get('directories')
    if not isinstance(directories, dict):
        return None
    selected = dict(directories)
    # Honor Arduino CLI's documented directory environment overrides without asking CLI to resolve config.
    for key, environment in (('data', 'ARDUINO_DIRECTORIES_DATA'),
                             ('user', 'ARDUINO_DIRECTORIES_USER')):
        if os.environ.get(environment):
            selected[key] = os.environ[environment]
    if not all(selected.get(key) and Path(selected[key]).is_absolute() for key in ('data', 'user')):
        return None
    return {'directories': selected}


def _diagnostic(reason, language='ru', detail=None):
    reasons = {
        'config': ('не удалось прочитать JSON-конфигурацию Arduino CLI',
                   'could not read the Arduino CLI JSON configuration'),
        'override': ('пользовательское переопределение %s сохранено',
                     'the user-defined %s was preserved'),
        'platform-path': ('не удалось определить установленную платформу без запуска CLI',
                          'the installed platform could not be resolved without launching CLI'),
        'platform-missing': ('платформа RP2040 не установлена',
                             'the RP2040 platform is not installed'),
        'platform-read': ('не удалось прочитать метаданные платформы',
                          'platform metadata could not be read'),
        'version': ('версия платформы %s не поддерживается',
                    'platform version %s is unsupported'),
        'recipe': ('рецепт компоновки не совпадает с поддерживаемым рецептом RP2040 6.0.0',
                   'the linker recipe is not the recognized RP2040 6.0.0 recipe'),
        'runner': ('не найден встроенный Python runner',
                   'the embedded Python runner is unavailable'),
    }
    index = 1 if language == 'en' else 0
    reason_text = reasons[reason][index]
    if reason == 'override' and detail == 'explicit build-property':
        detail = 'user-defined build-property' if language == 'en' else 'пользовательское свойство build-property'
    elif reason == 'override' and detail == 'build-properties file':
        detail = 'build-properties file' if language == 'en' else 'файл build-properties'
    if detail is not None:
        reason_text %= detail
    if language == 'en':
        return 'RP2040: ASCII-safe linker wrapper was not applied (%s); the original recipe is unchanged.' % reason_text
    return 'RP2040: безопасный вызов компоновщика не включён (%s); исходная команда не изменена.' % reason_text


def prepare_rp2040_link(command, work_root):
    """Return a command copy with the exact supported RP2040 recipe wrapped when needed.

    The build identity must be calculated from the original command before this helper is called.
    This function does not mutate the caller's sequence or write files.
    """
    prepared = list(command)
    if not _windows_runtime() or not prepared:
        return prepared, ''
    fqbn = _last_option(prepared, '--fqbn')
    config_path = _last_option(prepared, '--config-file')
    if not fqbn or not config_path:
        return prepared, ''
    try:
        base, _options = split_fqbn(fqbn)
    except (TypeError, ValueError):
        return prepared, ''
    parts = base.split(':')
    if len(parts) != 3 or parts[1].casefold() != 'rp2040':
        return prepared, ''
    language = _ui_language(work_root)

    override = _explicit_recipe_override(prepared)
    if override and _contains_non_ascii(work_root):
        return prepared, _diagnostic('override', language, override)

    config = _read_cli_config(config_path)
    if config is None:
        return prepared, _diagnostic('config', language)
    work_root = Path(work_root)
    build_cache = config.get('build_cache') or {}
    cache_path = build_cache.get('path') if isinstance(build_cache, dict) else None
    if not (_contains_non_ascii(work_root) or (cache_path and _contains_non_ascii(cache_path))):
        return prepared, ''

    if override:
        return prepared, _diagnostic('override', language, override)
    configuration = _configuration(config, config_path)
    if configuration is None:
        return prepared, _diagnostic('platform-path', language)
    try:
        service = BoardService(prepared[0], config_path, work_root / 'logs' / 'boards')
        vendor, architecture, _board = parts
        platform = service._installed_platform(vendor, architecture, configuration)
        if not platform:
            return prepared, _diagnostic('platform-missing', language)
        values = _platform_values(platform['folder'])
    except (OSError, ValueError, KeyError, TypeError):
        return prepared, _diagnostic('platform-read', language)

    version = str(values.get('version') or platform.get('version') or '')
    recipe = values.get(RECIPE_PROPERTY)
    if version != RECOGNIZED_VERSION:
        return prepared, _diagnostic('version', language, version or 'unknown')
    if recipe != RECOGNIZED_RECIPE:
        return prepared, _diagnostic('recipe', language)

    runner = Path(RUNNER_PATH).resolve()
    python = _python_executable()
    if not python or not runner.is_file() or not Path(python).is_file():
        return prepared, _diagnostic('runner', language)
    wrapped = '"%s" -I -B -X utf8 "%s" "{build.path}" %s' % (python, runner, recipe)
    prepared.extend(['--build-property', RECIPE_PROPERTY + '=' + wrapped])
    return prepared, ('Пути к объектам RP2040 будут переданы относительно временной папки сборки.'
                      if language == 'ru' else
                      'RP2040 object paths will be passed relative to the temporary build directory.')
