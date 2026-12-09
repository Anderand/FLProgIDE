"""File handoff from FLProg; the future FLProg button only needs to invoke the BAT."""
import argparse
import hashlib
import json
import re
import shutil
import subprocess
import sys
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
from flprog_transfer import (RECEIPT, compilation_profile, is_handoff_child, menu_input,
                             preferences_file, tree_fingerprint)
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
    stamp = time.strftime('%Y%m%d-%H%M%S') + '-' + uuid.uuid4().hex[:8]
    container = app_data_root(root) / 'projects/from-flprog' / stamp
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
    record = {'source': str(source), 'project': str(target), 'source_sha256': hashlib.sha256(raw).hexdigest(),
              'imported': stamp, 'created_at_ns': time.time_ns()}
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
            except FileExistsError:
                # A prior handoff still owns the input; do not take over its deletion.
                pass
    (container / 'handoff.json').write_text(json.dumps(record, ensure_ascii=False, indent=2), encoding='utf-8')
    return target, record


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
        preferences_template = None
        if args.flprog_menu:
            selected_preferences = preferences_file(source.parent, preferences_fallback)
            preferences_bytes = selected_preferences.read_bytes()
            service = BoardService(editor_settings['arduino_cli'], editor_settings['cli_config'], logs / 'studio')
            profile = compilation_profile(selected_preferences, service)
            if selected_preferences.read_bytes() != preferences_bytes:
                raise ValueError('Настройки платы изменились во время приёма; повторите передачу.')
            if selected_preferences.parent.resolve() != source.parent.resolve():
                preferences_template = (selected_preferences, preferences_bytes)
        fqbn = args.fqbn or (profile['fqbn'] if profile else settings.get('fqbn', ''))
        if mode == 'compile' and not fqbn:
            raise ValueError('Для автоматической сборки укажите --fqbn или fqbn в config/handoff.json.')
        if fqbn:
            split_fqbn(fqbn)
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
        (project.parent.parent / 'handoff.json').write_text(json.dumps(record, ensure_ascii=False, indent=2), encoding='utf-8')
        if mode != 'prepare':
            pythonw = ROOT / 'runtime/pythonw.exe'
            if not pythonw.is_file():
                pythonw = Path(sys.executable).with_name('pythonw.exe')
            command = [str(pythonw), '-I', '-B', '-X', 'utf8', str(SOURCE / 'launcher.py'), '--project', str(project)]
            if fqbn:
                command += ['--fqbn', fqbn]
            if mode == 'compile':
                command.append('--compile')
            if args.flprog_menu:
                command.append('--flprog-menu')
            log = logs / ('handoff-editor-' + record['imported'] + '.log')
            with log.open('w', encoding='utf-8') as output:
                process = subprocess.Popen(command, cwd=str(ROOT), stdout=output, stderr=output,
                    creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
            record.update(pid=process.pid, editor_log=str(log))
        (logs / 'last-handoff.json').write_text(json.dumps(record, ensure_ascii=False, indent=2), encoding='utf-8')
        print('Код принят: ' + str(project))
        print('Режим: ' + mode)
        return 0
    except (OSError, ValueError, KeyError) as exc:
        message = 'Ошибка передачи из FLProg: ' + str(exc)
        (logs / 'handoff-error.log').write_text(message + '\n', encoding='utf-8')
        print(message, file=sys.stderr)
        return 2


if __name__ == '__main__':
    raise SystemExit(main())
