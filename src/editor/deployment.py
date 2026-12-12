"""Resolve the editor embedded in a FLProg directory without machine-specific paths."""
import json
import os
import subprocess
import tempfile
import uuid
from pathlib import Path
from builtin_tools import prepare_builtin_tools
from settings_store import load_settings



def app_data_root(root=None):
    """The stable per-user writable home, independent of the installation."""
    roaming = os.environ.get('APPDATA') or str(Path.home() / 'AppData/Roaming')
    return (Path(roaming) / 'flprog/ide').resolve()


def user_settings_path(root=None):
    return app_data_root(root) / 'config/settings.json'


def load_user_settings(root):
    """Seed per-user settings once, preserving the installed defaults unchanged."""
    root = Path(root).resolve()
    target = user_settings_path(root)
    source = root / 'config/settings.json'
    if target.is_file() or target.with_name(target.name + '.bak').is_file():
        return load_settings(target)
    if source.is_file():
        defaults = json.loads(source.read_text(encoding='utf-8-sig'))
        if not isinstance(defaults, dict):
            raise ValueError('settings.json должен содержать объект настроек.')
        return load_settings(target, defaults, seed=True)
    return load_settings(target)


def integration_directory(root, settings=None):
    root, settings = Path(root).resolve(), settings or {}
    overrides = settings.get('path_overrides', {})
    value = overrides.get('integration_dir') or settings.get('integration_dir')
    if value:
        return resolve_path(root, value)
    selected = overrides.get('flprog_root') or settings.get('flprog_root')
    if selected:
        installation = resolve_path(root, selected)
    else:
        installation = root.parent.parent if root.parent.name.casefold() == 'bin' else root
    return installation / 'bin/FLProgIDE'


def runtime_paths(root, settings=None):
    """Create mutable directories only in the user's application data tree."""
    base = app_data_root(root)
    paths = {'app_data_dir': base, 'integration_dir': integration_directory(root, settings),
             'handoff_dir': base / 'handoff', 'logs_dir': base / 'logs',
             'build_dir': base / 'build', 'cache_dir': base / 'cache',
             'downloads_dir': base / 'downloads', 'temp_dir': base / 'temp',
             'projects_dir': base / 'projects', 'config_dir': base / 'config'}
    for key, path in paths.items():
        if key != 'integration_dir':
            path.mkdir(parents=True, exist_ok=True)
    return paths


def configure_temporary_directory(root=None):
    temporary = app_data_root(root) / 'temp'
    temporary.mkdir(parents=True, exist_ok=True)
    for name in ('TMP', 'TEMP', 'TMPDIR'):
        os.environ[name] = str(temporary)
    tempfile.tempdir = str(temporary)
    return temporary


def _atomic_write_text(path, text, encoding='utf-8'):
    """Replace one owned configuration file atomically in its destination folder."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + '.' + uuid.uuid4().hex + '.tmp')
    try:
        with temporary.open('w', encoding=encoding, newline='') as stream:
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(str(temporary), str(path))
    finally:
        try:
            temporary.unlink()
        except FileNotFoundError:
            pass


def read_cli_configuration(path, cli):
    if not path.exists():
        return {}
    try:
        return json.loads(path.read_text(encoding='utf-8-sig'))
    except ValueError:
        # CLI's `config set` writes YAML even when the filename ends in .json.
        # Let CLI read its own format; do not lose URLs changed in the manager.
        try:
            result = subprocess.run([str(cli), 'config', 'dump', '--config-file', str(path), '--json'],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, encoding='utf-8', errors='replace', timeout=30,
                creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
        except (OSError, subprocess.SubprocessError) as exc:
            raise ValueError('Не удалось прочитать конфигурацию CLI: ' + str(exc)) from exc
        if result.returncode:
            raise ValueError('Не удалось прочитать конфигурацию CLI: ' + result.stderr)
        return json.loads(result.stdout)['config']


PATH_FIELDS = ('arduino_cli', 'cli_config', 'packages_dir', 'flprog_libraries',
               'ide_libraries', 'sketchbook_dir', 'integration_dir')
FLPROG_DIRECTORIES = ('packages_dir', 'flprog_libraries', 'ide_libraries', 'sketchbook_dir')


def resolve_path(root, value):
    path = Path(os.path.expandvars(str(value).strip())).expanduser()
    return (path if path.is_absolute() else Path(root) / path).resolve()


def flprog_path_values(root, value):
    """Resolve an installation or its enclosing folder without modifying it."""
    if not str(value).strip():
        raise ValueError('Выберите папку FLProg, рядом с flp.exe и ideV8.')
    folder = resolve_path(root, value)
    if not (folder / 'ideV8').is_dir() and (folder / 'FLProg/ideV8').is_dir():
        folder = folder / 'FLProg'
    if not (folder / 'ideV8').is_dir():
        raise ValueError('В выбранной папке не найдена ideV8. Укажите папку FLProg или папку, содержащую FLProg.')
    workspace = runtime_paths(root)
    portable = folder / 'ideV8' / 'portable'
    paths = {'flprog_root': folder, 'packages_dir': portable / 'packages',
             'flprog_libraries': folder / 'ideV8/portable/sketchbook/libraries',
             'ide_libraries': folder / 'ideV8/libraries',
             'sketchbook_dir': portable / 'sketchbook'}
    for key in ('flprog_libraries', 'ide_libraries'):
        if not paths[key].is_dir():
            raise ValueError('В установке FLProg не найдена папка: ' + str(paths[key]))
    for key in ('packages_dir', 'sketchbook_dir'):
        paths[key].mkdir(parents=True, exist_ok=True)
    return {key: str(path) for key, path in paths.items()}


def stored_path(root, value):
    """Keep paths within the portable installation relative to its folder."""
    root, path = Path(root).resolve(), resolve_path(root, value)
    bases = [root]
    marker = root / 'config/portable.json'
    if marker.is_file():
        manifest = json.loads(marker.read_text(encoding='utf-8-sig'))
        flprog = resolve_path(root, manifest.get('flprog_root', '../..'))
        if (flprog / 'ideV8').is_dir():
            bases.append(flprog)
    for base in bases:
        try:
            path.relative_to(base)
            return os.path.relpath(str(path), str(root)).replace('\\', '/')
        except ValueError:
            pass
    return str(path)


def portable_defaults(root, settings=None):
    root = Path(root).resolve()
    settings = settings or {}
    workspace = runtime_paths(root, settings)
    marker = root / 'config/portable.json'
    overrides = settings.get('path_overrides', {})
    manifest = json.loads(marker.read_text(encoding='utf-8-sig')) if marker.is_file() else {}
    selected_root = overrides.get('flprog_root', manifest.get('flprog_root', '../..'))
    flprog = resolve_path(root, selected_root) if selected_root else None
    ide = flprog / 'ideV8' if flprog else None
    portable = ide / 'portable' if ide else None
    embedded = marker.is_file() and ide is not None and ide.is_dir()
    defaults = {
        'arduino_cli': root / 'tools/arduino-cli/arduino-cli.exe',
        'cli_config': workspace['config_dir'] / 'arduino-cli.json',
        'packages_dir': portable / 'packages' if embedded else workspace['app_data_dir'] / 'data/packages',
        'sketchbook_dir': portable / 'sketchbook' if embedded else workspace['app_data_dir'] / 'data/sketchbook',
        'flprog_libraries': portable / 'sketchbook/libraries' if embedded else workspace['app_data_dir'] / 'libraries/flprog',
        'ide_libraries': ide / 'libraries' if embedded else workspace['app_data_dir'] / 'libraries/arduino',
    }
    if not marker.is_file():
        defaults.update({key: settings[key] for key in ('arduino_cli', 'cli_config') if settings.get(key)})
    paths = {key: resolve_path(root, overrides.get(key) or value) for key, value in defaults.items()}
    # Old portable settings point into bin. Keep those as input templates only.
    config_path = paths['cli_config']
    try:
        config_path.relative_to(root)
        config_path = workspace['config_dir'] / 'arduino-cli.json'
    except ValueError:
        pass
    old_config = paths['cli_config']
    paths['cli_config'] = config_path
    if not config_path.exists():
        template = old_config if old_config.is_file() else root / 'config/arduino-cli.json'
        if template.is_file():
            config = read_cli_configuration(template, paths['arduino_cli'])
        else:
            config = {}
    else:
        config = read_cli_configuration(config_path, paths['arduino_cli'])
    if not marker.is_file():
        directories = config.get('directories', {})
        if 'packages_dir' not in overrides and directories.get('data'):
            paths['packages_dir'] = resolve_path(root, directories['data']) / 'packages'
        if 'sketchbook_dir' not in overrides and directories.get('user'):
            paths['sketchbook_dir'] = resolve_path(root, directories['user'])
    if paths['packages_dir'].name.casefold() != 'packages':
        raise ValueError('Укажите папку packages с пакетами ядер, а не папку отдельного производителя.')
    if not config_path.exists():
        preferences = portable / 'preferences.txt' if portable else None
        urls = []
        if preferences and preferences.is_file():
            for line in preferences.read_text(encoding='utf-8-sig').splitlines():
                if line.startswith('boardsmanager.additional.urls='):
                    urls = [u.strip() for u in line.split('=', 1)[1].split(',') if u.strip()]
        config.setdefault('board_manager', {}).setdefault('additional_urls', urls)
    # A standalone editor can open before cores have been installed or selected.
    for key in ('packages_dir', 'sketchbook_dir', 'flprog_libraries', 'ide_libraries'):
        if key not in overrides and (not embedded or key in ('packages_dir', 'sketchbook_dir')):
            paths[key].mkdir(parents=True, exist_ok=True)
    prepare_builtin_tools(root, paths['packages_dir'])
    config.setdefault('directories', {}).update(data=str(paths['packages_dir'].parent),
        downloads=str(workspace['downloads_dir']), user=str(paths['sketchbook_dir']))
    config.setdefault('build_cache', {}).update(path=str(workspace['cache_dir'] / 'compiler'), compilations_before_purge=0)
    serialized = json.dumps(config, ensure_ascii=False, indent=2)
    if not config_path.exists() or config_path.read_text(encoding='utf-8') != serialized:
        config_path.parent.mkdir(parents=True, exist_ok=True)
        _atomic_write_text(config_path, serialized, encoding='utf-8')
    libraries = list(dict.fromkeys(str(paths[key]) for key in ('flprog_libraries', 'ide_libraries')))
    return dict({key: str(path) for key, path in dict(paths, **workspace).items()}, library_roots=libraries,
                extra_libraries=libraries, flprog_root=str(flprog) if embedded else '')


def path_values(root, settings):
    """Read the directory controls without launching CLI for normal JSON config."""
    result = {key: settings.get(key, '') for key in PATH_FIELDS}
    result['flprog_root'] = settings.get('flprog_root', '')
    result['integration_dir'] = str(integration_directory(root, settings))
    if all(result[key] for key in PATH_FIELDS):
        return result
    config = read_cli_configuration(Path(settings['cli_config']), settings['arduino_cli'])
    directories = config.get('directories', {})
    sketchbook = Path(directories.get('user') or app_data_root(root) / 'data/sketchbook')
    libraries = settings.get('library_roots') or [str(app_data_root(root) / 'libraries')]
    defaults = {'packages_dir': str(Path(directories.get('data') or app_data_root(root) / 'data') / 'packages'),
                'sketchbook_dir': str(sketchbook), 'flprog_libraries': libraries[0],
                'ide_libraries': libraries[1] if len(libraries) > 1 else str(sketchbook / 'libraries')}
    for key, value in defaults.items():
        result[key] = result[key] or value
    return result


def save_path_settings(root, settings, values):
    if any(not str(values.get(key, '')).strip() for key in PATH_FIELDS):
        raise ValueError('Заполните все пути к файлам и каталогам.')
    paths = {key: resolve_path(root, values[key]) for key in PATH_FIELDS}
    for key in ('arduino_cli', 'cli_config'):
        if not paths[key].is_file():
            raise ValueError('Файл не найден: ' + str(paths[key]))
    packages = paths['packages_dir']
    if packages.name.casefold() != 'packages' and (packages / 'packages').is_dir():
        paths['packages_dir'] = packages / 'packages'
    if paths['packages_dir'].name.casefold() != 'packages':
        raise ValueError('Выберите папку packages, внутри которой находятся esp32, esp8266 и другие пакеты.')
    for key in ('packages_dir', 'sketchbook_dir', 'flprog_libraries', 'ide_libraries'):
        if not paths[key].is_dir():
            raise ValueError('Папка не найдена: ' + str(paths[key]))
    if paths['integration_dir'].exists() and not paths['integration_dir'].is_dir():
        raise ValueError('Папка интеграции не является каталогом: ' + str(paths['integration_dir']))
    updated = dict(settings)
    updated['path_overrides'] = {key: stored_path(root, path) for key, path in paths.items()}
    if 'flprog_root' in values:
        selected_root = str(values['flprog_root']).strip()
        installation = flprog_path_values(root, selected_root)['flprog_root'] if selected_root else ''
        updated['path_overrides']['flprog_root'] = stored_path(root, installation) if installation else ''
    elif 'flprog_root' in settings.get('path_overrides', {}):
        updated['path_overrides']['flprog_root'] = settings['path_overrides']['flprog_root']
    updated.update(portable_defaults(root, updated))
    return updated


def sketch_path(value):
    path = Path(value).resolve()
    if path.is_dir():
        path = path / (path.name + '.ino')
    primary = path.parent / (path.parent.name + '.ino')
    if not path.is_file() or path.suffix.casefold() != '.ino' or not primary.is_file():
        raise ValueError('Укажите существующий скетч .ino или его папку.\nИмя основного .ino должно совпадать с именем папки:\n' + str(path))
    return path
