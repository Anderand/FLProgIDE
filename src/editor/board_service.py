"""Cached local board metadata and package operations through Arduino CLI."""
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path
from urllib.parse import unquote, urlparse


class CliError(RuntimeError):
    pass


def is_flprog_board(board):
    name = board.get('name', '').casefold()
    identifier = board.get('fqbn', '').rsplit(':', 1)[-1].casefold()
    return 'flprog' in name or 'flprpog' in name or identifier.startswith(('flp_', 'genflprog'))


def board_sort_key(board):
    return not is_flprog_board(board), board['name'].casefold().replace('flprpog', 'flprog'), board['fqbn']


def split_fqbn(fqbn):
    parts = fqbn.strip().split(':', 3)
    if len(parts) < 3 or not all(parts[:3]):
        raise ValueError('Неверный идентификатор платы: ' + fqbn)
    options = {}
    if len(parts) == 4 and parts[3]:
        for item in parts[3].split(','):
            key, sep, value = item.partition('=')
            if not sep or not key or not value:
                raise ValueError('Неверный параметр платы: ' + item)
            options[key] = value
    return ':'.join(parts[:3]), options


def make_fqbn(base, options):
    return split_fqbn(base)[0] + (':' + ','.join('%s=%s' % pair for pair in sorted(options.items())) if options else '')


def option_defaults(details):
    return {o['option']: next((v['value'] for v in o['values'] if v.get('selected')), o['values'][0]['value'])
            for o in details.get('config_options', []) if o.get('values')}


def validate_options(details, options):
    allowed = {o['option']: {v['value'] for v in o['values']} for o in details.get('config_options', [])}
    invalid = ['%s=%s' % (k, v) for k, v in options.items() if k not in allowed or v not in allowed[k]]
    if invalid:
        raise ValueError('Пакет платы не поддерживает сохранённые параметры: ' + ', '.join(invalid))


def parse_urls(text):
    urls = []
    for line in text.splitlines():
        value = line.strip()
        if not value:
            continue
        parsed = urlparse(value)
        if parsed.scheme not in ('http', 'https') or not parsed.netloc or re.search(r'[\s,]', value):
            raise ValueError('Укажите полный HTTP(S) адрес каталога, по одному на строку:\n' + value)
        if value not in urls:
            urls.append(value)
    return urls


def version_key(version):
    main, _, suffix = version.partition('-')
    return tuple(int(x) if x.isdigit() else 0 for x in main.split('.')), not bool(suffix), suffix


class BoardService:
    def __init__(self, cli, config, log_dir, classic_root=None, classic_mappings=None):
        self.cli, self.config, self.log_dir = Path(cli), Path(config), Path(log_dir)
        self.classic_root = classic_root
        self.classic_mappings = classic_mappings if classic_mappings is not None else {}
        package_root = Path(__file__).resolve().parents[2]
        try:
            self.log_dir.resolve().relative_to(package_root)
            from deployment import app_data_root
            self.log_dir = app_data_root(package_root) / 'logs/boards'
        except ValueError:
            pass
        self._cache = {}

    @staticmethod
    def signature(path):
        try:
            stat = path.stat()
            return str(path), stat.st_mtime_ns, stat.st_size
        except FileNotFoundError:
            return str(path), None, None

    def cached_file(self, path, reader):
        signature = self.signature(path)
        previous = self._cache.get(path)
        if previous is None or previous[0] != signature:
            previous = (signature, reader(path) if signature[1] is not None else None)
            self._cache[path] = previous
        return previous[1]

    def properties(self, folder, kind, scope=''):
        """Read only names or the selected board's menus, preserving file order."""
        paths = [folder / (kind + '.txt'), folder / (kind + '.local.txt')]
        signature = tuple(self.signature(path) for path in paths)
        cache_key = (folder, kind, scope)
        previous = self._cache.get(cache_key)
        if previous and previous[0] == signature:
            return previous[1]
        props, overrides = {}, {}
        host_os = 'windows' if os.name == 'nt' else ('macosx' if sys.platform == 'darwin' else 'linux')
        for path in paths:
            lines = self.cached_file(path, lambda p: p.read_text(encoding='utf-8-sig').splitlines()) or []
            for line in lines:
                line = line.strip()
                if not line or line.startswith('#') or '=' not in line:
                    continue
                if kind == 'boards':
                    if scope and not line.startswith(('menu.', scope + '.menu.', scope + '.name')):
                        continue
                    if not scope and '.name' not in line and '.hide' not in line:
                        continue
                key, value = (part.strip() for part in line.split('=', 1))
                parts = key.split('.')
                suffix = parts[-1] if parts[-1] in ('windows', 'linux', 'macosx') else ''
                if suffix:
                    parts = parts[:-1]
                if kind == 'platform':
                    keep = parts in (['name'], ['version'])
                elif scope:
                    keep = (len(parts) == 2 and parts[0] == 'menu') or (
                        len(parts) == 4 and parts[:2] == [scope, 'menu']) or parts == [scope, 'name']
                else:
                    keep = len(parts) == 2 and parts[1] in ('name', 'hide')
                if not keep:
                    continue
                if suffix and suffix != host_os:
                    continue
                key = '.'.join(parts)
                if suffix:
                    props.setdefault(key, value)
                    overrides[key] = value
                else:
                    props[key] = value
        props.update(overrides)
        self._cache[cache_key] = (signature, props)
        return props

    def installed_platforms(self, configuration=None):
        directories = (configuration or self.configuration())['directories']
        found = {}
        for boards_file in (Path(directories['data']) / 'packages').glob('*/hardware/*/*/boards.txt'):
            folder = boards_file.parent
            vendor, arch, version = folder.parents[2].name, folder.parent.name, folder.name
            key = vendor + ':' + arch
            if key not in found or version_key(version) > version_key(found[key]['version']):
                found[key] = {'folder': folder, 'version': version}
        # Sketchbook hardware overrides a package with the same vendor/architecture.
        for boards_file in (Path(directories['user']) / 'hardware').glob('*/*/boards.txt'):
            folder = boards_file.parent
            found[folder.parent.name + ':' + folder.name] = {'folder': folder, 'version': ''}
        for key, platform in found.items():
            props = self.properties(platform['folder'], 'platform')
            platform['name'] = props.get('name', key)
            platform['version'] = platform['version'] or props.get('version', '0.0.0')
        return found

    def _installed_platform(self, vendor, arch, configuration=None):
        """Resolve one installed platform without enumerating unrelated families."""
        for component in (vendor, arch):
            drive, _tail = os.path.splitdrive(component)
            if (not component or component in ('.', '..') or drive or
                    '/' in component or '\\' in component or '\x00' in component):
                raise ValueError('Неверный идентификатор пакета платы: %s:%s' % (vendor, arch))
        config = configuration or self.configuration()
        directories = config['directories']
        user_folder = Path(directories['user']) / 'hardware' / vendor / arch
        if (user_folder / 'boards.txt').is_file():
            folder, version = user_folder, ''
        else:
            family = Path(directories['data']) / 'packages' / vendor / 'hardware' / arch
            candidates = [(item.parent.name, item.parent) for item in family.glob('*/boards.txt')]
            if not candidates:
                return None
            version, folder = max(candidates, key=lambda item: version_key(item[0]))
        props = self.properties(folder, 'platform')
        return {'folder': folder, 'version': version or props.get('version', '0.0.0'),
                'name': props.get('name', vendor + ':' + arch)}

    def command(self, args):
        return [str(self.cli)] + list(args) + ['--config-file', str(self.config), '--no-color']

    def query(self, *args):
        try:
            result = subprocess.run(self.command(list(args) + ['--json']), stdout=subprocess.PIPE,
                stderr=subprocess.PIPE, encoding='utf-8', errors='replace', timeout=120,
                creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise CliError(str(exc)) from exc
        if result.returncode:
            raise CliError((result.stderr + '\n' + result.stdout).strip())
        try:
            return json.loads(result.stdout)
        except ValueError as exc:
            raise CliError('Arduino CLI вернул некорректные данные:\n' + result.stdout[:1500]) from exc

    def boards(self, configuration=None):
        return self._boards_from_platforms(self.installed_platforms(configuration))

    def _boards_from_platforms(self, platforms):
        boards = []
        for key, platform in platforms.items():
            props = self.properties(platform['folder'], 'boards')
            for prop, name in props.items():
                identifier, field = prop.split('.', 1)
                if field == 'name' and identifier + '.hide' not in props:
                    boards.append({'name': name, 'fqbn': key + ':' + identifier})
        return sorted(boards, key=board_sort_key)

    def details(self, fqbn, configuration=None):
        base, overrides = split_fqbn(fqbn)
        vendor, arch, board = base.split(':')
        platform = self._installed_platform(vendor, arch, configuration)
        if not platform:
            raise ValueError('Пакет платы не установлен: ' + base)
        props = self.properties(platform['folder'], 'boards', board)
        # Some Classic projects saved the build.board macro as the board ID.
        # Accept this known spelling only when the installed FLProg definition
        # explicitly identifies the same macro.
        if board + '.name' not in props and base == 'esp32:esp32:esp32c6_dev_eis':
            target = 'esp32c6_eis'
            candidate = self.properties(platform['folder'], 'boards', target)
            macro = None
            for filename in ('boards.txt', 'boards.local.txt'):
                path = platform['folder'] / filename
                lines = self.cached_file(path, lambda p: p.read_text(encoding='utf-8-sig').splitlines()) or []
                for line in lines:
                    key, separator, value = line.partition('=')
                    if separator and key.strip() == target + '.build.board':
                        macro = value.strip()
            if (macro == 'ESP32C6_DEV_EIS' and
                    is_flprog_board({'name': candidate.get(target + '.name', ''), 'fqbn': 'esp32:esp32:' + target})):
                board = target
                base = 'esp32:esp32:' + target
                fqbn = make_fqbn(base, overrides)
                props = candidate
        if board + '.name' not in props:
            raise ValueError('Плата не найдена в установленном пакете: ' + base)
        options = []
        for key, label in props.items():
            if not key.startswith('menu.'):
                continue
            menu = key[5:]
            prefix = board + '.menu.' + menu + '.'
            values = [{'value': k[len(prefix):], 'value_label': v}
                      for k, v in props.items() if k.startswith(prefix)]
            if values:
                selected = overrides.get(menu, values[0]['value'])
                for value in values:
                    if value['value'] == selected:
                        value['selected'] = True
                options.append({'option': menu, 'option_label': label, 'values': values})
        details = {'name': props[board + '.name'], 'fqbn': fqbn,
                   'version': platform['version'], 'config_options': options}
        validate_options(details, overrides)
        return details

    def configuration(self):
        environment = tuple(sorted((k, v) for k, v in os.environ.items() if k.startswith('ARDUINO_')))
        signature = self.signature(self.config), environment
        previous = self._cache.get('configuration')
        if previous and previous[0] == signature:
            return previous[1]
        try:
            config = json.loads(self.config.read_text(encoding='utf-8-sig'))
        except (OSError, ValueError):
            config = {}
        directories = config.get('directories', {})
        if environment or not all(directories.get(k) and Path(directories[k]).is_absolute() for k in ('data', 'user')):
            # CLI resolves YAML, defaults, environment overrides and relative paths.
            config = self.query('config', 'dump').get('config', {})
        self._cache['configuration'] = signature, config
        return config

    def platforms(self, configuration=None):
        config = configuration or self.configuration()
        data_dir = Path(config['directories']['data'])
        indexes = ['package_index.json']
        indexes += [Path(unquote(urlparse(url).path)).name
                    for url in config.get('board_manager', {}).get('additional_urls', [])]
        available = {}
        for filename in dict.fromkeys(indexes):
            if not filename:
                continue
            index = self.cached_file(data_dir / filename, lambda p: json.loads(p.read_text(encoding='utf-8-sig')))
            for package in (index or {}).get('packages', []):
                for release in package.get('platforms', []):
                    key = package['name'] + ':' + release['architecture']
                    platform = available.setdefault(key, {'id': key, 'maintainer': package.get('maintainer', ''),
                        'installed_version': '', 'releases': {}})
                    platform['releases'][release['version']] = release
        for key, installed in self.installed_platforms(config).items():
            platform = available.setdefault(key, {'id': key, 'maintainer': key.split(':')[0], 'releases': {}})
            platform['installed_version'] = installed['version']
            # Keep manually installed versions visible without inventing an archive URL.
            platform['releases'].setdefault(installed['version'], {'name': installed['name'],
                'version': installed['version'], 'boards': []})
        for platform in available.values():
            platform['latest_version'] = max(platform['releases'], key=version_key)
        return sorted(available.values(), key=lambda p: p['id'].casefold())

    def catalog(self):
        # No package indexes, library discovery or compiler initialization here.
        config = self.configuration()
        return self._with_classic({'boards': self.boards(config), 'config': config}, refresh=True)

    def _with_classic(self, data, refresh):
        if not self.classic_root:
            return data
        from classic_boards import classic_mapping_key, load_classic_catalog
        rows, message = load_classic_catalog(
            self.classic_root, self.config.parent.parent / 'cache/classic-catalog', allow_refresh=refresh)
        installed = {board['fqbn'] for board in data['boards']}
        profiles = []
        for row in rows:
            parts = [row[key] for key in ('package', 'platform', 'board')]
            target = ':'.join(parts) if all(parts) else ''
            # Arduino identifiers are case-sensitive, including on Windows.
            fqbn = target if target in installed else ''
            mapping_key = classic_mapping_key(self.classic_root, row['id'], row['name'])
            mapped = self.classic_mappings.get(mapping_key)
            manual_mapping = not fqbn and isinstance(mapped, str) and bool(mapped)
            if manual_mapping and mapped in installed:
                fqbn = mapped
            profiles.append(dict(row, fqbn=fqbn, target=target, mapping_key=mapping_key,
                                 manual_mapping=manual_mapping))
        data.update(classic_profiles=sorted(profiles, key=lambda p: (p['name'].casefold(), p['id'])),
                    classic_message=message)
        return data

    def local_catalog(self, packages_dir=None, sketchbook_dir=None):
        """Read installed board metadata without CLI or package-index reads."""
        config = {}
        try:
            value = json.loads(self.config.read_text(encoding='utf-8-sig'))
            if isinstance(value, dict):
                config = value
        except (OSError, ValueError):
            pass
        directories = dict(config.get('directories', {}))
        if packages_dir:
            package_path = Path(packages_dir).resolve()
            directories['data'] = str(package_path.parent if package_path.name.casefold() == 'packages' else package_path)
        if sketchbook_dir:
            directories['user'] = str(Path(sketchbook_dir).resolve())
        if not all(directories.get(key) and Path(directories[key]).is_absolute() for key in ('data', 'user')):
            raise CliError('Локальный каталог плат недоступен: задайте абсолютные папки packages и sketchbook в настройках.')
        config['directories'] = directories
        installed = self.installed_platforms(config)
        packages = []
        for key, platform in installed.items():
            version = platform['version']
            release = {'name': platform['name'], 'version': version, 'boards': []}
            packages.append({'id': key, 'maintainer': key.split(':', 1)[0],
                'installed_version': version, 'releases': {version: release}, 'latest_version': version})
        return self._with_classic({'boards': self._boards_from_platforms(installed),
                'platforms': sorted(packages, key=lambda p: p['id'].casefold()),
                'platforms_complete': False, 'config': config}, refresh=False)

    def run(self, args, emit):
        self.log_dir.mkdir(parents=True, exist_ok=True)
        log = self.log_dir / ('packages-' + time.strftime('%Y%m%d-%H%M%S') + '-%d.log' % time.time_ns())
        started = time.perf_counter()
        command = self.command(args)
        tail = []
        with log.open('w', encoding='utf-8') as stream:
            def output(line):
                stream.write(line)
                stream.flush()
                emit(line)
            output(subprocess.list2cmdline(command) + '\n\n')
            try:
                with subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                        encoding='utf-8', errors='replace', creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0)) as process:
                    for line in process.stdout:
                        output(line)
                        tail = (tail + [line])[-12:]
                    code = process.wait()
            except OSError as exc:
                output(str(exc) + '\n')
                raise CliError(str(exc)) from exc
            output('\nВремя операции: %.2f с. %s.\nЖурнал: %s\n' %
                   (time.perf_counter()-started, 'УСПЕШНО' if code == 0 else 'ОШИБКА', log))
        if code:
            raise CliError('Arduino CLI завершился с кодом %d.\n%s\nЖурнал: %s' % (code, ''.join(tail), log))
        return str(log)

    def save_urls(self, urls, emit):
        args = ['config', 'set', 'board_manager.additional_urls'] + urls if urls else ['config', 'delete', 'board_manager.additional_urls']
        self.run(args, emit)

    def preserve_overrides(self, platform_id, installed, data_dir):
        """Keep local definitions, including the previously imported FLProg board."""
        vendor, arch = platform_id.split(':', 1)
        folder = Path(data_dir) / 'packages' / vendor / 'hardware' / arch / installed
        from deployment import app_data_root
        backup = app_data_root() / 'config/board-overlays' / vendor / arch
        backup.mkdir(parents=True, exist_ok=True)
        for name in ('boards.local.txt', 'platform.local.txt'):
            source = folder / name
            if source.is_file():
                (backup / name).write_bytes(source.read_bytes())
        upstream = folder / 'boards.txt.upstream'
        # FLProg distributions embed their profiles directly into boards.txt.
        # Preserve complete definitions even when there is no upstream snapshot.
        boards_file = folder / 'boards.txt'
        if boards_file.is_file():
            lines = boards_file.read_text(encoding='utf-8-sig').splitlines()
            profiles = {line.split('.name=', 1)[0] for line in lines if '.name=' in line
                        and is_flprog_board({'name': line.split('.name=', 1)[1], 'fqbn': line.split('.name=', 1)[0]})}
            extra = [line for line in lines if line.split('.', 1)[0] in profiles and '=' in line]
            menus = {line.split('.menu.', 1)[1].split('.', 1)[0] for line in extra if '.menu.' in line}
            extra += [line for line in lines if line.startswith('menu.') and line.split('=', 1)[0][5:] in menus]
            if extra:
                local = backup / 'boards.local.txt'
                existing = local.read_text(encoding='utf-8') if local.exists() else ''
                keys = {line.split('=', 1)[0] for line in existing.splitlines() if '=' in line}
                local.write_text(existing + '\n' + '\n'.join(line for line in extra if line.split('=', 1)[0] not in keys) + '\n', encoding='utf-8')
        if upstream.is_file() and (folder / 'boards.txt').is_file():
            original = set(upstream.read_text(encoding='utf-8-sig').splitlines())
            extra = [line for line in (folder / 'boards.txt').read_text(encoding='utf-8-sig').splitlines()
                     if line and not line.lstrip().startswith('#') and '=' in line and line not in original]
            if extra:
                local = backup / 'boards.local.txt'
                previous = local.read_text(encoding='utf-8') if local.exists() else ''
                keys = {line.split('=', 1)[0] for line in previous.splitlines() if '=' in line}
                local.write_text(previous + '\n' + '\n'.join(line for line in extra if line.split('=', 1)[0] not in keys) + '\n', encoding='utf-8')
        return backup

    def install(self, platform_id, version, installed, emit):
        if not re.fullmatch(r'[\w.-]+:[\w.-]+', platform_id) or not re.fullmatch(r'[\w.+-]+', version):
            raise ValueError('Некорректное имя или версия пакета.')
        config = self.configuration()
        data_dir = config['directories']['data']
        backup = self.preserve_overrides(platform_id, installed, data_dir) if installed else None
        log = self.run(['core', 'install', platform_id + '@' + version], emit)
        if backup:
            vendor, arch = platform_id.split(':', 1)
            folder = Path(data_dir) / 'packages' / vendor / 'hardware' / arch / version
            for source in backup.glob('*.local.txt'):
                target = folder / source.name
                # Installed package's local file, if any, retains unrelated definitions.
                existing = target.read_text(encoding='utf-8-sig') if target.exists() else ''
                overrides = source.read_text(encoding='utf-8')
                keys = {line.split('=', 1)[0] for line in overrides.splitlines() if '=' in line}
                existing = '\n'.join(line for line in existing.splitlines() if line.split('=', 1)[0] not in keys)
                target.write_text(existing + '\n' + overrides, encoding='utf-8')
                emit('Сохранены локальные определения: %s\n' % target)
        return log
