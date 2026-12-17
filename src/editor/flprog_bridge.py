"""File handoff from FLProg; the future FLProg button only needs to invoke the BAT."""
import argparse
import hashlib
import json
import re
import shutil
import subprocess
import sys
import os
sys.dont_write_bytecode = True
import time
import uuid
from pathlib import Path

SOURCE = Path(__file__).resolve().parent
ROOT = SOURCE.parents[1]
sys.path.insert(0, str(SOURCE))
from board_service import BoardService, split_fqbn
from local_libraries import regular_library_files
from deployment import (portable_defaults, app_data_root, runtime_paths,
                        load_user_settings, configure_temporary_directory)
from flprog_transfer import (RECEIPT, compilation_profile, read_preferences, is_handoff_child, menu_input,
                             confirmed_legacy_fqbn,
                             optional_preferences_file, tree_fingerprint, atomic_json_write,
                             launch_result_path, validate_launch_request, LaunchRequestLock,
                             release_transfer_claim)
from rt_hw_formatter import format_rt_hw_file


def load_handoff(root=ROOT):
    target = app_data_root(root) / 'config/handoff.json'
    path = target if target.is_file() else Path(root) / 'config/handoff.json'
    settings = {'incoming_dir': str(app_data_root(root) / 'handoff'), 'mode': 'open', 'fqbn': '', 'keep_generated_projects': 10}
    if path.exists():
        data = json.loads(path.read_text(encoding='utf-8-sig'))
        if not isinstance(data, dict):
            raise ValueError('handoff.json должен содержать объект настроек.')
        settings.update(data)
        if not target.is_file() and settings.get('incoming_dir') == 'project':
            settings['incoming_dir'] = str(app_data_root(root) / 'handoff')
    if not all(isinstance(settings[k], str) for k in ('incoming_dir', 'mode', 'fqbn')):
        raise ValueError('Поля incoming_dir, mode и fqbn должны быть строками.')
    if not isinstance(settings['keep_generated_projects'], int) or settings['keep_generated_projects'] < 1:
        raise ValueError('keep_generated_projects должно быть целым числом не меньше 1.')
    timeout = settings.get('open_timeout_seconds', 30)
    if not isinstance(timeout, (int, float)) or not 1 <= timeout <= 120:
        raise ValueError('open_timeout_seconds должно быть числом от 1 до 120.')
    return settings


def find_input(argument, incoming):
    if argument:
        path = Path(argument).resolve()
        if path.is_dir():
            incoming = path
        elif path.is_file() and path.suffix.lower() == '.ino':
            return path
        else:
            raise ValueError('Файл .ino не найден: ' + str(path))
    candidates = sorted(incoming.glob('*.ino')) if incoming.is_dir() else []
    if len(candidates) != 1:
        raise ValueError('В папке обмена должен быть ровно один .ino (найдено %d): %s\n'
                         'Или передайте полный путь к нужному файлу первым аргументом FLP2.bat.' % (len(candidates), incoming))
    return candidates[0].resolve()


def import_sketch(source, root=ROOT, incoming=None, claim=True, preferences_template=None):
    source = Path(source)
    parent = app_data_root(root) / 'projects/from-flprog'
    parent.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime('%Y%m%d-%H%M%S') + '-' + uuid.uuid4().hex[:8]
    final_container = parent / stamp
    staging = parent / ('.staging-' + stamp)
    if final_container.exists() or staging.exists():
        raise ValueError('Идентификатор передачи уже существует; повторите запрос.')
    staging.mkdir()
    try:
        target, record = _import_sketch_into(source, root, incoming, claim, preferences_template,
                                             stamp, staging, final_container)
        if final_container.exists():
            raise ValueError('Папка передачи уже создана другим запросом.')
        os.rename(str(staging), str(final_container))
        target = final_container / target.relative_to(staging)
        return target, record
    except Exception:
        try:
            # staging is a UUID-named IDE-owned folder. Reject links before its cleanup.
            for path in staging.rglob('*'):
                if path.is_symlink() or getattr(path.lstat(), 'st_file_attributes', 0) & 0x400:
                    raise ValueError('Временная копия содержит ссылку; сохранена для ручной проверки: ' + str(staging))
            if staging.exists() and staging.parent.resolve() == parent.resolve():
                shutil.rmtree(str(staging))
        except OSError:
            pass
        raise


def _import_sketch_into(source, root, incoming, claim, preferences_template, stamp, container, final_container):
    # Keep a new workspace for each generation. A later press in FLProg cannot
    # silently overwrite edits already open in Studio, or race a running build.
    source = Path(source)
    snapshot = tree_fingerprint(source.parent) if incoming else None
    created_ns = source.parent.stat().st_ctime_ns
    raw = source.read_bytes()
    if len(raw) > 4_000_000 or b'\0' in raw:
        raise ValueError('Поддерживается текстовый .ino размером до 4 МБ.')
    raw.decode('utf-8-sig')
    name = re.sub(r'[^A-Za-z0-9_]', '_', source.stem).strip('_') or 'sketch'
    if not name[0].isalpha():
        name = 'sketch_' + name
    name = name[:63]
    project = container / name
    project.mkdir(parents=True)
    target = project / (name + '.ino')
    target.write_bytes(raw)
    # Common companion sources in the handoff directory are copied, never linked.
    # Other .ino files are not guessed to be part of this generated sketch.
    for sibling in source.parent.iterdir():
        if sibling.is_file() and not sibling.is_symlink() and (sibling.suffix in {'.h', '.hpp', '.c', '.cpp', '.S', '.s'}
                or sibling.name in ('preferences.txt', 'preferenses.txt')):
            shutil.copy2(str(sibling), str(project / sibling.name))
    for folder_name in ('src', 'data'):
        folder = source.parent / folder_name
        if folder.is_dir() and not folder.is_symlink():
            # symlinks=True copies the link itself rather than traversing outside
            # the generated project; symlink-containing handoffs are rejected.
            if any(item.is_symlink() for item in folder.rglob('*')):
                raise ValueError('Папка обмена не должна содержать символические ссылки: ' + str(folder))
            shutil.copytree(str(folder), str(project / folder_name))
    # Project-local Arduino libraries are a named input, not guessed sibling
    # dependencies. Preserve this standard collection for both direct opens
    # and FLProg menu handoffs so BuildService can use the exact project copy.
    libraries_folder = source.parent / 'libraries'
    if libraries_folder.exists():
        regular_library_files(libraries_folder)
        shutil.copytree(str(libraries_folder), str(project / 'libraries'))
    final_target = final_container / name / (name + '.ino')
    record = {'source': str(source), 'project': str(final_target), 'source_sha256': hashlib.sha256(raw).hexdigest(),
              'imported': stamp, 'created_at_ns': time.time_ns()}
    created_receipt = None
    if incoming:
        # Preserve every generated file before giving the editor ownership.
        for entry in source.parent.iterdir():
            destination = project / entry.name
            if entry.name == RECEIPT or destination.exists():
                continue
            if entry.is_dir():
                shutil.copytree(str(entry), str(destination))
            else:
                shutil.copy2(str(entry), str(destination))
        if tree_fingerprint(source.parent) != snapshot or tree_fingerprint(project) != snapshot:
            raise ValueError('FLProg изменил файлы во время приёма. Исходная папка сохранена; повторите передачу.')
        # Verify the handoff first, then format only Studio's copied .ino.
        # Keep distinct fingerprints so acknowledgement can validate both trees.
        formatted_groups = format_rt_hw_file(target)
        if preferences_template is not None:
            template_path, template_bytes = preferences_template
            # The generated input has already matched its complete fingerprint.
            # Add only to our private working copy; source ownership is unchanged.
            if any((project / name).exists() for name in ('preferences.txt', 'preferenses.txt')):
                raise ValueError('В передаче появился локальный preferences.txt; повторите приём проекта.')
            (project / 'preferences.txt').write_bytes(template_bytes)
            record['preferences_template'] = {'path': str(template_path),
                'sha256': hashlib.sha256(template_bytes).hexdigest()}
        record['source_files'] = snapshot
        record['files'] = tree_fingerprint(project)
        record['rt_hw_headers_formatted'] = formatted_groups
        receipt = {'folder': str(source.parent), 'incoming': str(incoming),
                   'created_ns': created_ns, 'token': uuid.uuid4().hex}
        if claim:
            try:
                with (source.parent / RECEIPT).open('x', encoding='utf-8') as stream:
                    json.dump({'token': receipt['token']}, stream)
                record['receipt'] = receipt
                created_receipt = source.parent / RECEIPT
            except FileExistsError:
                # A prior handoff still owns the input; do not take over its deletion.
                pass
    try:
        atomic_json_write(container / 'handoff.json', record)
    except Exception:
        if created_receipt is not None:
            try:
                if json.loads(created_receipt.read_text(encoding='utf-8')).get('token') == receipt['token']:
                    created_receipt.unlink()
            except (OSError, ValueError):
                pass
        raise
    return target, record


def wait_for_editor_open(result_path, request_id, project, process, timeout=30, expected_fqbn=''):
    """Require an editor acknowledgement for this exact launch request and project."""
    deadline = time.monotonic() + timeout
    result_path = Path(result_path)
    expected_project = Path(project).resolve()

    def read_ack():
        if not result_path.is_file():
            return None
        try:
            result = json.loads(result_path.read_text(encoding='utf-8-sig'))
        except (OSError, ValueError):
            return None
        if not isinstance(result, dict) or result.get('request_id') != request_id:
            raise ValueError('Файл подтверждения не соответствует идентификатору запроса.')
        try:
            actual_project = Path(result.get('project', '')).resolve()
        except (OSError, TypeError, ValueError):
            actual_project = None
        if actual_project != expected_project:
            raise ValueError('Редактор подтвердил открытие другого проекта.')
        if expected_fqbn:
            actual_fqbn = result.get('fqbn') or ''
            try:
                actual_normal = split_fqbn(actual_fqbn)
                expected_normal = split_fqbn(expected_fqbn)
            except ValueError:
                raise ValueError('Некорректный профиль платы в подтверждении запуска.')
            if actual_normal != expected_normal:
                raise ValueError('Редактор открыл проект с другим профилем платы.')
        if result.get('status') == 'opened':
            return result
        if result.get('status') in ('error', 'timeout'):
            raise ValueError(result.get('error') or 'Редактор не смог подтвердить открытие проекта.')
        return None

    while time.monotonic() < deadline:
        result = read_ack()
        if result:
            return result
        code = process.poll()
        if code is not None:
            error = 'Редактор завершился до подтверждения открытия (код %s).' % code
            with LaunchRequestLock(result_path, timeout=30):
                result = read_ack()
                if result:
                    return result
                if not result_path.exists():
                    atomic_json_write(result_path, {'request_id': request_id, 'status': 'error',
                        'project': str(expected_project), 'fqbn': expected_fqbn, 'error': error}, exclusive=True)
            raise ValueError(error)
        time.sleep(0.1)
    error = 'Редактор не подтвердил открытие проекта за %d секунд.' % timeout
    with LaunchRequestLock(result_path, timeout=30):
        result = read_ack()
        if result:
            return result
        if not result_path.exists():
            atomic_json_write(result_path, {'request_id': request_id, 'status': 'timeout',
                'project': str(expected_project), 'fqbn': expected_fqbn, 'error': error}, exclusive=True)
    raise TimeoutError(error)


def optional_compilation_profile(preferences, service, approvals=None):
    """An unavailable board must not prevent opening the transferred sketch."""
    values = read_preferences(preferences)
    parts = [values.get(key, '') for key in ('target_package', 'target_platform', 'board')]
    # Check every supplied identifier before treating an incomplete profile as absent.
    identifiers = parts + [item for key, value in values.items() if key.startswith('custom_')
                           for item in (key[7:], value)]
    if any(item and (not re.fullmatch(r'[A-Za-z0-9_.-]+', item) or '..' in item)
           for item in identifiers):
        raise ValueError('Некорректный идентификатор платы или параметра в preferences.txt.')
    if values.get('compiler.warning_level', 'default') not in ('none', 'default', 'more', 'all'):
        raise ValueError('Неизвестный compiler.warning_level: ' + values['compiler.warning_level'])
    if not all(parts):
        return None, 'В preferences.txt отсутствует описание платы. Выберите плату вручную.'
    try:
        profile = compilation_profile(preferences, service)
        approved = confirmed_legacy_fqbn(profile.get('legacy_confirmation'), approvals or {}, service)
        if approved:
            profile['fqbn'] = approved
            profile.pop('board_defaults_warning', None)
        return profile, ''
    except ValueError as exc:
        if str(exc).startswith(('Пакет платы не установлен:', 'Плата не найдена в установленном пакете:',
                                'Пакет платы не поддерживает сохранённые параметры:')):
            return None, str(exc)
        raise


def resolve_launch_fqbn(explicit, profile, configured, board_warning):
    """An explicit board supersedes the Classic profile and its warning."""
    if explicit is not None:
        fqbn = explicit
        board_warning = ''
    elif board_warning:
        return '', board_warning
    else:
        fqbn = profile['fqbn'] if profile else configured
    if fqbn:
        if fqbn != fqbn.strip() or fqbn.endswith(':'):
            raise ValueError('Неверный идентификатор платы: ' + fqbn)
        base, options = split_fqbn(fqbn)
        identifiers = base.split(':') + list(options) + list(options.values())
        if len(base.split(':')) != 3 or any(not re.fullmatch(r'[A-Za-z0-9_.-]+', item) or '..' in item
                                          for item in identifiers):
            raise ValueError('Неверный идентификатор платы: ' + fqbn)
    elif explicit is not None:
        raise ValueError('Пустой идентификатор платы --fqbn.')
    return fqbn, board_warning


def main(argv=None):
    parser = argparse.ArgumentParser(description='Приём кода от FLProg для «Среда прошивки для FLProg»')
    parser.add_argument('sketch', nargs='?', help='Путь к .ino или папке обмена; без аргумента берётся handoff.json')
    parser.add_argument('--incoming-dir', type=Path, help='Папка обмена вместо указанной в настройках')
    parser.add_argument('--mode', choices=['open', 'compile', 'prepare'], help='Открыть, открыть и собрать или только проверить передачу')
    parser.add_argument('--compile', action='store_true', help='Явно открыть и собрать (эквивалент --mode compile)')
    parser.add_argument('--fqbn', help='Явная плата и её параметры для режима compile')
    parser.add_argument('--flprog-menu', action='store_true', help='Принять prj_N и параметры из preferences.txt')
    args = parser.parse_args(argv)
    configure_temporary_directory(ROOT)
    paths = runtime_paths(ROOT)
    logs = paths['logs_dir']
    logs.mkdir(parents=True, exist_ok=True)
    record = None
    try:
        settings = load_handoff()
        # Opening a normal handoff must never inherit an older auto-build mode
        # from handoff.json. Compilation remains available only as an explicit action.
        mode = 'compile' if args.compile or args.mode == 'compile' else args.mode or 'open'
        if mode not in ('open', 'compile', 'prepare'):
            raise ValueError('Неизвестное действие батника: ' + str(mode))
        incoming_value = args.incoming_dir or settings['incoming_dir']
        incoming = Path(incoming_value)
        incoming = (incoming if incoming.is_absolute() else app_data_root(ROOT) / incoming).resolve()
        editor_settings = load_user_settings(ROOT)
        editor_settings.update(portable_defaults(ROOT, editor_settings))
        preferences_fallback = editor_settings['integration_dir']
        source = (menu_input(args.sketch, incoming, preferences_fallback) if args.flprog_menu
                  else find_input(args.sketch, incoming))
        profile = None
        board_warning = ''
        preferences_template = None
        if args.flprog_menu:
            selected_preferences = optional_preferences_file(source.parent, preferences_fallback)
            if selected_preferences is None:
                board_warning = 'Файл preferences.txt отсутствует. Выберите плату вручную.'
            else:
                preferences_bytes = selected_preferences.read_bytes()
                service = BoardService(editor_settings['arduino_cli'], editor_settings['cli_config'], logs / 'studio')
                profile, board_warning = optional_compilation_profile(selected_preferences, service,
                    editor_settings.get('legacy_board_approvals', {}))
                if selected_preferences.read_bytes() != preferences_bytes:
                    raise ValueError('Настройки платы изменились во время приёма; повторите передачу.')
                if selected_preferences.parent.resolve() != source.parent.resolve():
                    preferences_template = (selected_preferences, preferences_bytes)
        fqbn, board_warning = resolve_launch_fqbn(args.fqbn, profile, settings.get('fqbn', ''), board_warning)
        if mode == 'compile' and not fqbn and not board_warning:
            raise ValueError('Для автоматической сборки укажите --fqbn или fqbn в config/handoff.json.')
        # Explicit FLProg paths are always imported as a complete, fingerprinted
        # snapshot. They may be unrelated folders or standalone .ino files; only
        # an owned prj_N child of the configured incoming handoff may be claimed.
        explicit_source = args.sketch is not None
        import_incoming = incoming if (explicit_source or args.flprog_menu) else None
        claim = mode != 'prepare'
        if explicit_source:
            claim = claim and is_handoff_child(source.parent, incoming)
        project, record = import_sketch(source, incoming=import_incoming,
                                        claim=claim, preferences_template=preferences_template)
        record.update(mode=mode, fqbn=fqbn, compilation=profile,
                      keep_generated_projects=settings['keep_generated_projects'])
        if profile and profile.get('board_defaults_warning') and fqbn == profile.get('fqbn'):
            record['board_defaults_warning'] = profile['board_defaults_warning']
        if board_warning:
            record['board_warning'] = board_warning
        atomic_json_write(project.parent.parent / 'handoff.json', record)
        if mode != 'prepare':
            pythonw = ROOT / 'runtime/pythonw.exe'
            if not pythonw.is_file():
                pythonw = Path(sys.executable).with_name('pythonw.exe')
            command = [str(pythonw), '-I', '-B', '-X', 'utf8', str(SOURCE / 'launcher.py'), '--project', str(project)]
            if fqbn:
                command += ['--fqbn', fqbn]
            if mode == 'compile' and fqbn:
                command.append('--compile')
            if args.flprog_menu:
                command.append('--flprog-menu')
            log = logs / ('handoff-editor-' + record['imported'] + '.log')
            request_id = uuid.uuid4().hex
            result_path = launch_result_path(ROOT, request_id)
            validate_launch_request(ROOT, request_id, result_path)
            command += ['--launch-request-id', request_id, '--launch-result', str(result_path)]
            with log.open('w', encoding='utf-8') as output:
                process = subprocess.Popen(command, cwd=str(ROOT), stdout=output, stderr=output,
                    creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
            try:
                acknowledgement = wait_for_editor_open(result_path, request_id, project, process,
                                                        timeout=settings.get('open_timeout_seconds', 30),
                                                        expected_fqbn=fqbn)
            except Exception as exc:
                if 'receipt_released' not in record:
                    record['receipt_released'] = release_transfer_claim(record)
                record.update(launch_status='error', launch_error=str(exc), launch_request_id=request_id,
                              launch_result=str(result_path), editor_log=str(log), pid=process.pid)
                atomic_json_write(project.parent.parent / 'handoff.json', record)
                raise ValueError('%s. Входные файлы сохранены. Журнал: %s' % (exc, log))
            record.update(launch_status='opened', launch_request_id=request_id,
                          launch_result=str(result_path), editor_log=str(log), pid=process.pid,
                          opened_project=acknowledgement.get('project'), opened_fqbn=acknowledgement.get('fqbn'))
        try:
            atomic_json_write(logs / 'last-handoff.json', record)
        except OSError as exc:
            record['last_handoff_write_error'] = str(exc)
        print('Код принят: ' + str(project))
        print('Режим: ' + mode)
        return 0
    except (OSError, ValueError, KeyError) as exc:
        message = 'Ошибка передачи из FLProg: ' + str(exc)
        if record:
            if 'receipt_released' not in record:
                record['receipt_released'] = release_transfer_claim(record)
            record.update(launch_status='error', launch_error=str(exc))
            try:
                project_path = Path(record['project'])
                atomic_json_write(project_path.parent.parent / 'handoff.json', record)
            except (OSError, KeyError, ValueError):
                pass
        (logs / 'handoff-error.log').write_text(message + '\n', encoding='utf-8')
        print(message, file=sys.stderr)
        return 2


if __name__ == '__main__':
    raise SystemExit(main())
