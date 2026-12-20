"""FLProg menu preferences and conservative cleanup of generated projects."""
import hashlib
import json
import msvcrt
import os
import re
import shutil
import errno
import time
import tempfile
import uuid
from pathlib import Path

from board_service import make_fqbn, option_defaults, split_fqbn, validate_options


RECEIPT = '.flp2-received.json'
GENERATED_NAME = r'prj_[0-9]+'
WORKSPACE_NAME = r'[0-9]{8}-[0-9]{6}-[a-f0-9]{8}'


def atomic_json_write(path, value, exclusive=False):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + '.' + uuid.uuid4().hex + '.tmp')
    try:
        with temporary.open('w', encoding='utf-8', newline='') as stream:
            json.dump(value, stream, ensure_ascii=False, indent=2)
            stream.flush()
            os.fsync(stream.fileno())
        if exclusive:
            if os.name == 'nt':
                # Windows os.rename is atomic and fails if the destination exists.
                os.rename(str(temporary), str(path))
            else:
                os.link(str(temporary), str(path))
        else:
            os.replace(str(temporary), str(path))
    finally:
        try:
            temporary.unlink()
        except FileNotFoundError:
            pass


def launch_result_path(root, request_id):
    if not re.fullmatch(r'[0-9a-f]{32}', str(request_id)):
        raise ValueError('Неверный идентификатор запроса запуска.')
    from deployment import app_data_root
    return (app_data_root(root) / 'logs/launch-results' / (request_id + '.json')).resolve()


def validate_launch_request(root, request_id, result_path):
    expected = launch_result_path(root, request_id)
    supplied = Path(result_path).resolve()
    if supplied != expected:
        raise ValueError('Файл результата запуска должен находиться в launch-results и соответствовать идентификатору запроса.')
    return expected


def normalize_direct_sketch_argument(arguments):
    """Translate only a first positional .ino into --project without losing argv text."""
    values = list(arguments)
    if values and not str(values[0]).startswith('-') and Path(values[0]).suffix.casefold() == '.ino':
        return ['--project', values[0]] + values[1:]
    return values


class LaunchRequestLock:
    """Serialize timeout cancellation against the editor's final open acknowledgement."""
    def __init__(self, result_path, timeout=30):
        self.path = Path(result_path).with_suffix('.lock')
        self.timeout = timeout
        self.stream = None

    def __enter__(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.stream = self.path.open('a+b')
        started = time.monotonic()
        try:
            import msvcrt
            while True:
                try:
                    self.stream.seek(0)
                    msvcrt.locking(self.stream.fileno(), msvcrt.LK_NBLCK, 1)
                    return self
                except OSError as exc:
                    if exc.errno not in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
                        raise
                    if self.timeout is not None and time.monotonic() - started >= self.timeout:
                        raise TimeoutError('Истекло время ожидания блокировки запроса запуска.')
                    time.sleep(0.05)
        except Exception:
            self.stream.close()
            self.stream = None
            raise

    def __exit__(self, *_args):
        if self.stream:
            self.stream.close()
            self.stream = None


def optional_preferences_file(folder, fallback=None):
    for directory in (folder, fallback):
        if directory is None:
            continue
        for name in ('preferences.txt', 'preferenses.txt'):
            path = Path(directory) / name
            if os.path.lexists(str(path)) and has_reparse_ancestor(path):
                raise ValueError('Файл настроек не должен быть ссылкой: ' + str(path))
            if path.is_file():
                return path
    return None


def preferences_file(folder, fallback=None):
    path = optional_preferences_file(folder, fallback)
    if path is not None:
        return path
    raise ValueError('Не найден preferences.txt (или preferenses.txt) рядом со скетчем или в папке интеграции FLProg IDE.')


def read_preferences(path):
    raw = Path(path).read_bytes()
    try:
        text = raw.decode('utf-8-sig')
    except UnicodeDecodeError:
        text = raw.decode('cp1251')
    result = {}
    for line in text.splitlines():
        if not line.strip() or line.lstrip().startswith(('#', '!')):
            continue
        key, separator, value = line.partition('=')
        if separator:
            result[key.strip()] = re.sub(r'\\u([0-9a-fA-F]{4})',
                lambda match: chr(int(match[1], 16)), value.strip())
    return result


def compilation_profile(path, board_service):
    preferences = read_preferences(path)
    parts = [preferences.get(key, '') for key in ('target_package', 'target_platform', 'board')]
    if not all(re.fullmatch(r'[A-Za-z0-9_.-]+', part) for part in parts):
        raise ValueError('В preferences.txt нужны target_package, target_platform и board.')
    base = ':'.join(parts)
    details = board_service.details(base)
    options = option_defaults(details)
    prefix = parts[2] + '_'
    selected, foreign_defaults, mismatched = {}, set(), []
    source_boards, source_details = None, {}
    for key, raw in preferences.items():
        if not key.startswith('custom_'):
            continue
        key = key[7:]
        if raw.startswith(prefix):
            selected[key] = raw[len(prefix):]
            continue
        # Classic can retain menu values from a previously selected board.
        # Accept them only when that board and its exact menu value are known.
        if source_boards is None:
            try:
                source_boards = [b['fqbn'] for b in board_service.boards()
                                 if b['fqbn'].startswith(':'.join(parts[:2]) + ':')]
            except TypeError:
                source_boards = []
        matches = [fqbn for fqbn in source_boards
                   if raw.startswith(fqbn.rsplit(':', 1)[-1] + '_')]
        if not matches:
            mismatched.append(key)
            continue
        source = max(matches, key=len)
        if source not in source_details:
            source_details[source] = board_service.details(source)
        source_options = {o['option']: {v['value'] for v in o['values']}
                          for o in source_details[source].get('config_options', [])}
        value = raw[len(source.rsplit(':', 1)[-1]) + 1:]
        if value not in source_options.get(key, set()):
            mismatched.append(key)
            continue
        if option_defaults(source_details[source]).get(key) == value:
            foreign_defaults.add(key)
        else:
            # A value from another board may have different hardware semantics,
            # even when the target exposes the same menu and value.
            mismatched.append(key)
    if mismatched:
        raise ValueError('Пакет платы не поддерживает сохранённые параметры: ' + ', '.join(sorted(mismatched)))
    supported = {item['option'] for item in details.get('config_options', [])}
    skipped = sorted(foreign_defaults | {key for key, value in selected.items()
                                        if key not in supported and value == 'default'})
    for key in skipped:
        selected.pop(key, None)
    validate_options(details, selected)
    options.update(selected)
    warnings = preferences.get('compiler.warning_level', 'default')
    if warnings not in ('none', 'default', 'more', 'all'):
        raise ValueError('Неизвестный compiler.warning_level: ' + warnings)
    profile = {'fqbn': make_fqbn(details.get('fqbn', base), options), 'board_name': details['name'],
               'warnings': warnings, 'verbose': preferences.get('build.verbose', 'false').lower() == 'true'}
    if skipped:
        profile['legacy_confirmation'] = {'source_fqbn': make_fqbn(base, {key[7:]: value
            for key, value in preferences.items() if key.startswith('custom_')}),
            'core_version': details.get('version', ''), 'skipped_keys': skipped}
        reason = ('Параметры Classic от другой платы или без поддержки в пакете: ' if foreign_defaults
                  else 'Пакет не поддерживает параметры Classic: ')
        profile['board_defaults_warning'] = (reason + ', '.join(skipped) +
            '. Используются значения по умолчанию пакета. Проверьте и примените параметры платы перед сборкой. '
            'Сохранённые значения: ' + ', '.join(key + '=' + preferences['custom_' + key] for key in skipped) + '.')
    return profile


def confirmation_key(identity):
    return json.dumps(identity, sort_keys=True, separators=(',', ':'))


def confirmed_legacy_fqbn(identity, approvals, service):
    """Return a still-valid approval for precisely this source and installed core."""
    if not identity or not identity.get('core_version'):
        return None
    fqbn = approvals.get(confirmation_key(identity))
    if not isinstance(fqbn, str):
        return None
    try:
        source_base, _ = split_fqbn(identity['source_fqbn'])
        base, options = split_fqbn(fqbn)
        if base != source_base:
            return None
        details = service.details(fqbn)
        if details.get('version') != identity['core_version']:
            return None
        validate_options(details, options)
        if set(options) != set(option_defaults(details)):
            return None
        return fqbn
    except (ValueError, KeyError):
        return None


def is_reparse(path):
    return bool(path.lstat().st_file_attributes & 0x400)


def tree_fingerprint(folder):
    """Do not follow symlinks/junctions or fingerprint files outside the folder."""
    folder = Path(folder)
    if is_reparse(folder) or not folder.is_dir():
        raise ValueError('Папка передачи не должна быть ссылкой: ' + str(folder))
    files = {}
    for parent, directories, names in os.walk(str(folder), followlinks=False):
        for name in directories + names:
            path = Path(parent) / name
            if is_reparse(path):
                raise ValueError('Ссылки в папке передачи не поддерживаются: ' + str(path))
        for name in names:
            path = Path(parent) / name
            if path.parent == folder and name == RECEIPT:
                continue
            digest = hashlib.sha256()
            with path.open('rb') as stream:
                for chunk in iter(lambda: stream.read(1024 * 1024), b''):
                    digest.update(chunk)
            files[path.relative_to(folder).as_posix()] = digest.hexdigest()
    return files


def owned_child(folder, parent, pattern):
    folder, parent = Path(folder).absolute(), Path(parent).resolve()
    return (bool(re.fullmatch(pattern, folder.name)) and folder.parent.resolve() == parent
            and not is_reparse(folder) and folder.resolve().parent == parent)


def is_handoff_child(folder, incoming):
    """Whether folder is a strictly owned generated child of the handoff directory."""
    return owned_child(folder, incoming, GENERATED_NAME)


def has_reparse_ancestor(path):
    path = Path(path).absolute()
    while True:
        if is_reparse(path):
            return True
        if path.parent == path:
            return False
        path = path.parent


def menu_input(argument, incoming, preferences_fallback=None):
    incoming = Path(incoming).resolve()
    if argument:
        supplied = Path(argument)
        if not supplied.is_absolute() and (incoming / supplied).exists():
            supplied = incoming / supplied
        supplied = supplied.absolute()
        if supplied.is_file():
            folder = supplied.parent
            if supplied.suffix.lower() != '.ino':
                raise ValueError('Переданный файл должен иметь расширение .ino.')
            if has_reparse_ancestor(supplied):
                raise ValueError('Ссылки в папке передачи не поддерживаются: ' + str(supplied))
        else:
            folder = supplied
            if has_reparse_ancestor(folder) or not folder.is_dir():
                raise ValueError('Переданная папка недоступна или является ссылкой: ' + str(folder))
            sketches = sorted(path for path in folder.glob('*.ino')
                              if path.is_file() and not is_reparse(path))
            if len(sketches) != 1:
                raise ValueError('В переданной папке должен быть ровно один скетч верхнего уровня .ino.')
            supplied = sketches[0]
        if has_reparse_ancestor(folder):
            raise ValueError('Папка передачи не должна быть ссылкой: ' + str(folder))
        if folder.is_dir():
            tree_fingerprint(folder)
        return supplied
    candidates = []
    for folder in incoming.glob('prj_*'):
        if not is_handoff_child(folder, incoming) or (folder / RECEIPT).exists():
            continue
        sketch = folder / (folder.name + '.ino')
        if sketch.is_file():
            if has_reparse_ancestor(sketch):
                raise ValueError('Ссылки в папке передачи не поддерживаются: ' + str(sketch))
            tree_fingerprint(folder)
            candidates.append(sketch)
    if not candidates:
        raise ValueError('Нет новой папки prj_N со скетчем в ' + str(incoming))
    return max(candidates, key=lambda path: (path.stat().st_mtime_ns, path.parent.stat().st_ctime_ns))


class WorkspaceLease:
    """An OS lock protects an open generated project, even with unsaved edits."""
    def __init__(self, root, project):
        self.path = self.stream = None
        self.managed = False
        parent = Path(root) / 'projects/from-flprog'
        container = Path(project).parent
        try:
            if not owned_child(container, parent, WORKSPACE_NAME) or not (container / 'handoff.json').is_file():
                return
        except OSError:
            return
        lock_dir = Path(root) / 'logs/handoff-locks'
        lock_dir.mkdir(parents=True, exist_ok=True)
        self.path = lock_dir / (container.name + '.lock')
        self.stream = self.path.open('a+b')
        try:
            if self.stream.tell() == 0:
                self.stream.write(b'1')
                self.stream.flush()
            self.stream.seek(0)
            msvcrt.locking(self.stream.fileno(), msvcrt.LK_NBLCK, 1)
            if not Path(project).is_dir():
                raise ValueError('Рабочая папка проекта уже удалена.')
            self.managed = True
        except OSError as exc:
            self.stream.close()
            self.stream = None
            raise ValueError('Этот проект уже открыт в другом окне или очищается.') from exc
        except Exception:
            self.close()
            raise

    def close(self):
        if self.stream:
            self.stream.close()
            self.stream = None
            try:
                self.path.unlink()
            except OSError:
                pass


def remove_received_source(record):
    receipt = record.get('receipt')
    if not receipt:
        return False
    folder = Path(receipt['folder'])
    try:
        if not is_handoff_child(folder, receipt['incoming']):
            return False
        if folder.stat().st_ctime_ns != receipt['created_ns']:
            return False
        marker = folder / RECEIPT
        if json.loads(marker.read_text(encoding='utf-8')).get('token') != receipt['token']:
            return False
        expected_source_files = (record['source_files'] if 'source_files' in record
                                 else record['files'])
        if tree_fingerprint(folder) != expected_source_files:
            return False
        # The absolute parent, exact folder name and absence of reparse points
        # have just been established. Never remove the project root itself.
        shutil.rmtree(str(folder))
        return True
    except (OSError, ValueError, KeyError):
        return False


def release_transfer_claim(record):
    """Remove only this IDE's receipt marker after a failed launch; keep source files."""
    receipt = record.get('receipt') if isinstance(record, dict) else None
    if not receipt:
        return False
    folder = Path(receipt.get('folder', ''))
    marker = folder / RECEIPT
    try:
        if not is_handoff_child(folder, receipt.get('incoming', '')):
            return False
        if folder.stat().st_ctime_ns != receipt.get('created_ns'):
            return False
        value = json.loads(marker.read_text(encoding='utf-8'))
        if value.get('token') != receipt.get('token'):
            return False
        marker.unlink()
        return True
    except (OSError, ValueError, KeyError, TypeError):
        return False


def validate_transfer(root, project):
    container = Path(project).parent
    if not owned_child(container, Path(root) / 'projects/from-flprog', WORKSPACE_NAME):
        raise ValueError('Некорректная рабочая папка передачи.')
    record_path = container / 'handoff.json'
    record = json.loads(record_path.read_text(encoding='utf-8'))
    if Path(record['project']).resolve().parent != Path(project).resolve():
        raise ValueError('Запись передачи не соответствует открытому проекту.')
    # Only acknowledge an exact working copy before removing the generated input.
    if tree_fingerprint(project) != record.get('files'):
        raise ValueError('Рабочая копия отличается от принятого скетча; исходная папка сохранена.')
    return record


def acknowledge_transfer(root, project, remove_source=True):
    record = validate_transfer(root, project)
    container = Path(project).parent
    record['accepted'] = True
    record['source_removed'] = remove_received_source(record) if remove_source else False
    atomic_json_write(container / 'handoff.json', record)
    return record


def cleanup_transfers(root, keep=10, current=None):
    parent = (Path(root) / 'projects/from-flprog').resolve()
    if not parent.is_dir():
        return
    records = []
    for container in parent.iterdir():
        try:
            if not owned_child(container, parent, WORKSPACE_NAME):
                continue
            record = json.loads((container / 'handoff.json').read_text(encoding='utf-8'))
            if record.get('accepted') and record.get('files'):
                records.append((container, record))
        except (OSError, ValueError, AttributeError):
            continue
    records.sort(key=lambda item: (item[1].get('created_at_ns', 0)
        if isinstance(item[1].get('created_at_ns', 0), int) else 0, item[0].name), reverse=True)
    for container, record in records[max(1, int(keep)):]:
        lease = None
        try:
            project = Path(record['project']).parent
            if current and project.resolve() == Path(current).resolve():
                continue
            if not owned_child(project, container, GENERATED_NAME):
                continue
            lease = WorkspaceLease(root, project)
            if not lease.managed:
                continue
            if tree_fingerprint(project) != record['files']:
                continue
            # Preserve unexpected files someone may have placed beside the sketch.
            if any(path.name not in (project.name, 'handoff.json') and
                   not re.fullmatch(r'\.flp2-open-[a-f0-9]{32}\.lock', path.name)
                   for path in container.iterdir()):
                continue
            if not owned_child(container, parent, WORKSPACE_NAME):
                continue
            tree_fingerprint(container)  # Reparse-point guard immediately before deletion.
            remove_received_source(record)
            shutil.rmtree(str(container))
        except (OSError, ValueError, KeyError):
            continue
        finally:
            if lease:
                lease.close()
