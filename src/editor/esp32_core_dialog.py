"""Choose the ESP32 Arduino core for the current sketch."""
import queue
import threading
from pathlib import Path
import tkinter as tk
from tkinter import ttk, messagebox

from esp32_core import (DEFAULT_ESP32_CORE_VERSION, ESP32_CORE_VERSIONS, esp32_core_config, esp32_core_status,
                        resolve_esp32_fqbn, validate_esp32_board)
from esp32_flprog_boards import _BASES as FLPROG_LEGACY_BOARDS, repair_flprog_boards
from esp32_core_installer import (CoreInstallCancelled, CoreInstallError,
                                   install_esp32_core)
from project_core_settings import load_project_core, save_project_core
from board_service import split_fqbn


def show_core_dialog(parent, app):
    if not app.project:
        messagebox.showerror('Ядро ESP32', 'Сначала откройте проект.', parent=parent)
        return
    project = app.project
    try:
        current = load_project_core(project)
    except (OSError, ValueError) as exc:
        messagebox.showerror('Ядро ESP32', str(exc), parent=parent)
        return
    dialog = tk.Toplevel(parent)
    dialog.title('Ядро Arduino ESP32')
    dialog.transient(parent)
    dialog.resizable(False, False)
    frame = ttk.Frame(dialog, padding=16)
    frame.pack(fill='both', expand=True)
    ttk.Label(frame, text='Версия ядра для проекта ' + project.name).pack(anchor='w')
    selected = tk.StringVar(dialog, value=current)
    status = tk.StringVar(dialog, value='Проверяю установленные ядра…')
    radios = {}
    for version in ESP32_CORE_VERSIONS:
        radios[version] = ttk.Radiobutton(frame, text=version, variable=selected, value=version,
                                         command=lambda: refresh(), state='disabled')
        radios[version].pack(anchor='w', pady=3)
    ttk.Label(frame, textvariable=status, wraplength=430).pack(anchor='w', pady=10)
    progress = ttk.Progressbar(frame, mode='indeterminate', length=430)
    buttons = ttk.Frame(frame)
    buttons.pack(fill='x')
    results = queue.Queue()
    statuses = {}
    boards = {}
    cancel_event = threading.Event()
    busy = False
    installing = False
    config = app.config_data['cli_config']
    cli = app.config_data['arduino_cli']
    fqbn = app.config_data.get('fqbn', '')
    is_esp32 = fqbn.startswith('esp32:esp32:')
    base = split_fqbn(fqbn)[0] if is_esp32 else fqbn

    def can_prepare(version, info, board):
        return (is_esp32 and version != DEFAULT_ESP32_CORE_VERSION
                and info.get('available') and not board.get('available')
                and base.rsplit(':', 1)[-1] in FLPROG_LEGACY_BOARDS)

    def prepare_boards(version):
        default = esp32_core_status(config, DEFAULT_ESP32_CORE_VERSION, cli=cli)
        if not default.get('available'):
            raise ValueError(default.get('reason') or 'Основное ядро недоступно.')
        source = Path(default['data_root']) / 'packages/esp32/hardware/esp32' / DEFAULT_ESP32_CORE_VERSION
        target = Path(statuses[version]['data_root']) / 'packages/esp32/hardware/esp32' / version
        repair_flprog_boards(source, target)

    def update_buttons():
        version = selected.get()
        info = statuses.get(version, {})
        board = boards.get(version, {})
        prepare = can_prepare(version, info, board)
        ready = bool(info.get('available')) and (not is_esp32 or bool(board.get('available')) or prepare)
        apply.configure(state='normal' if not busy and ready else 'disabled')
        can_install = (version in ESP32_CORE_VERSIONS[1:] and version in statuses
                       and not info.get('available'))
        install.configure(state='normal' if not busy and can_install else 'disabled')
        repair.configure(state='normal' if not busy and prepare else 'disabled')
        cancel.configure(text='Отменить установку' if installing else 'Отмена',
                         state='normal')

    def refresh():
        version = selected.get()
        info = statuses.get(version, {})
        board = boards.get(version, {})
        status.set(info.get('reason') or board.get('reason') or
                   ('Плата поддерживается. После смены ядра проверьте её параметры в менеджере плат.'
                    if board else 'Ядро доступно.'))
        update_buttons()

    def inspect_version(version):
        info = esp32_core_status(config, version, cli=cli)
        board = (esp32_core_status(config, version, base, cli=cli)
                 if info.get('available') and is_esp32 else {})
        return info, board

    def inspect():
        for version in ESP32_CORE_VERSIONS:
            try:
                info, board = inspect_version(version)
            except Exception as exc:
                info, board = {'available': False, 'reason': str(exc)}, {}
            results.put(('status', version, info, board))

    def set_busy(value, is_install=False):
        nonlocal busy, installing
        busy, installing = value, is_install
        for radio in radios.values():
            radio.configure(state='disabled' if busy else 'normal')
        if busy:
            progress.pack(fill='x', before=buttons, pady=(0, 10))
            progress.start(12)
        else:
            progress.stop()
            progress.pack_forget()
        update_buttons()

    def label_version(version):
        suffix = ' · по умолчанию' if version == ESP32_CORE_VERSIONS[0] else ''
        suffix += ' · установлено' if statuses[version].get('available') else ' · не установлено'
        radios[version].configure(text=version + suffix, state='disabled' if busy else 'normal')

    def poll():
        while True:
            try:
                result = results.get_nowait()
            except queue.Empty:
                break
            if result[0] == 'status':
                _, version, info, board = result
                statuses[version], boards[version] = info, board
                label_version(version)
                if len(statuses) == len(ESP32_CORE_VERSIONS):
                    refresh()
            elif result[0] == 'output':
                if installing and not cancel_event.is_set():
                    status.set(result[1][:500])
            elif result[0] == 'installed':
                _, version, info, board, error, cancelled = result
                statuses[version], boards[version] = info, board
                set_busy(False)
                label_version(version)
                refresh()
                if error:
                    status.set('Установка отменена.' if cancelled else 'Ошибка установки: ' + error)
                else:
                    status.set('Ядро ' + version + ' установлено. Можно сохранить выбор.')
            elif result[0] == 'validated':
                _, version, error = result
                set_busy(False)
                if error:
                    status.set(error)
                else:
                    save(version)
                    return
            elif result[0] == 'repaired':
                _, version, info, board, error = result
                statuses[version], boards[version] = info, board
                set_busy(False)
                label_version(version)
                refresh()
                if error:
                    status.set('Ошибка подготовки плат: ' + error)
                elif board.get('available'):
                    status.set('Платы FLProg подготовлены. Плата поддерживается.')
        dialog.after(80, poll)

    def save(version):
        try:
            save_project_core(project, version)
        except (OSError, ValueError) as exc:
            messagebox.showerror('Ядро ESP32', str(exc), parent=dialog)
            return
        close()
        app.core_changed()
        if parent is not app:
            parent.core_changed()

    def accept():
        if busy:
            return
        version = selected.get()
        prepare = can_prepare(version, statuses.get(version, {}), boards.get(version, {}))
        if version == current and not prepare:
            close()
            return
        if not statuses.get(version, {}).get('available'):
            refresh()
            return
        if not is_esp32:
            save(version)
            return
        if not boards.get(version, {}).get('available') and not prepare:
            refresh()
            return
        set_busy(True)
        status.set('Подготавливаю и проверяю плату…' if prepare else 'Проверяю поддержку платы…')
        def worker():
            try:
                if prepare:
                    prepare_boards(version)
                cfg = esp32_core_config(config, version, cli=cli)
                validate_esp32_board(cli, cfg, base)
                if split_fqbn(fqbn)[1]:
                    resolve_esp32_fqbn(cli, cfg, fqbn, version)
                results.put(('validated', version, None))
            except Exception as exc:
                results.put(('validated', version, str(exc)))
        threading.Thread(target=worker, daemon=True).start()

    def start_install():
        version = selected.get()
        if (busy or version not in ESP32_CORE_VERSIONS[1:] or version not in statuses
                or statuses[version].get('available')):
            return
        cancel_event.clear()
        set_busy(True, True)
        status.set('Устанавливаю ядро ' + version + '…')
        def worker():
            error = None
            cancelled = False
            try:
                install_esp32_core(config, cli, version,
                                   on_output=lambda line: results.put(('output', str(line))),
                                   cancel_event=cancel_event)
            except CoreInstallCancelled as exc:
                error, cancelled = str(exc) or 'Установка отменена.', True
            except CoreInstallError as exc:
                error = str(exc) or type(exc).__name__
            except Exception as exc:
                error = str(exc) or type(exc).__name__
            try:
                info, board = inspect_version(version)
            except Exception as exc:
                info, board = {'available': False, 'reason': str(exc)}, {}
            results.put(('installed', version, info, board, error, cancelled))
        threading.Thread(target=worker, daemon=True).start()

    def start_repair():
        version = selected.get()
        if (busy or not is_esp32 or version == DEFAULT_ESP32_CORE_VERSION
                or not statuses.get(version, {}).get('available')
                or boards.get(version, {}).get('available')):
            return
        set_busy(True)
        status.set('Подготавливаю платы FLProg для ядра ' + version + '…')
        def worker():
            error = None
            try:
                prepare_boards(version)
            except Exception as exc:
                error = str(exc) or type(exc).__name__
            try:
                info, board = inspect_version(version)
            except Exception as exc:
                info, board = {'available': False, 'reason': str(exc)}, {}
            results.put(('repaired', version, info, board, error))
        threading.Thread(target=worker, daemon=True).start()

    def close():
        if installing:
            cancel_event.set()
            status.set('Отменяю установку…')
            cancel.configure(state='disabled')
            return
        if busy:
            return
        dialog.destroy()
        if parent is not app and parent.winfo_exists():
            parent.grab_set()

    apply = ttk.Button(buttons, text='Сохранить', command=accept, state='disabled')
    apply.pack(side='right')
    cancel = ttk.Button(buttons, text='Отмена', command=close)
    cancel.pack(side='right', padx=8)
    install = ttk.Button(buttons, text='Установить', command=start_install, state='disabled')
    install.pack(side='left')
    repair = ttk.Button(buttons, text='Подготовить платы FLProg', command=start_repair, state='disabled')
    repair.pack(side='left', padx=6)
    dialog.protocol('WM_DELETE_WINDOW', close)
    dialog.grab_set()
    threading.Thread(target=inspect, daemon=True).start()
    dialog.after(80, poll)
