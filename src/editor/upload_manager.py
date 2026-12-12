"""Nonblocking USB/OTA selection before a user-requested firmware upload."""
import queue
import hashlib
import copy
import shutil
import threading
import tkinter as tk
from tkinter import messagebox, filedialog, ttk
from pathlib import Path

from board_service import split_fqbn
from editor_widgets import PANEL, MUTED
from editor_theme import FONT_SMALL, FONT_STRONG, CONTROL_GAP, DIALOG_PAD, center_dialog, dialog_header, dialog_footer, dialog_body
from port_service import (discover_ports, upload_target, upload_speed, public_target, ota_default_port,
                          DiscoveryCancelled)
from uf2_service import discover_uf2_drives, copy_uf2_to_drive


BOARD_SPEED = 'Из параметров платы'
MODES = {'USB / COM': 'serial', 'OTA по сети': 'network', 'UF2 / BOOTSEL': 'uf2'}


def available_modes(architecture):
    modes = dict(MODES)
    if architecture not in ('esp32', 'esp8266'):
        modes.pop('OTA по сети')
    if architecture != 'rp2040':
        modes.pop('UF2 / BOOTSEL')
    return modes


class UploadDialog(tk.Toplevel):
    def __init__(self, app, initial_protocol=None, auto_discover=True, firmware_package=None):
        super().__init__(app)
        self.app = app
        self.withdraw()
        self.title('Прошивка контроллера · Среда прошивки для FLProg')
        self.configure(bg=PANEL)
        self.transient(app)
        self.resizable(False, False)
        self.queue = queue.Queue()
        self.auto_discover = bool(auto_discover)
        self._closed = False
        self._protocol_generations = {'serial': 0, 'network': 0}
        self._discovery_pending = {}
        self._discovery_workers = {}
        self._found_by_protocol = {'serial': [], 'network': []}
        self.found_ports = []
        self.displayed_ports = {}
        if not hasattr(app, '_upload_discovery_lock'):
            app._upload_discovery_lock = threading.Lock()
            app._upload_discovery_active = {}
        self._discovery_lock = app._upload_discovery_lock
        self._discovery_active = app._upload_discovery_active
        self.base = split_fqbn(app.config_data['fqbn'])[0]
        self.architecture = self.base.split(':')[1]
        self.mode_values = available_modes(self.architecture)
        previous = app.config_data.get('upload_targets', {}).get(self.base, {})
        profiles = app.config_data.get('upload_profiles', {}).get(self.base, {})
        serial = profiles.get('serial', previous if previous.get('protocol', 'serial') == 'serial' else {})
        network = profiles.get('network', previous if previous.get('protocol') == 'network' else {})
        protocol = initial_protocol or profiles.get('mode', previous.get('protocol', 'serial'))
        self.mode = tk.StringVar(value=next((label for label, key in self.mode_values.items() if key == protocol), 'USB / COM'))
        self.current_protocol = self.mode_values[self.mode.get()]
        self.firmware_package = firmware_package
        self.address = tk.StringVar(value=serial.get('address', ''))
        self.speed = tk.StringVar(value=str(serial.get('speed') or BOARD_SPEED))
        self.host = tk.StringVar(value=network.get('address', ''))
        self.ota_port = tk.StringVar(value=str(network.get('ota_port') or ota_default_port(self.base)))
        self.password = tk.StringVar(value='')
        self.verify = tk.BooleanVar(value=bool(previous.get('verify', False)))
        subtitle = ('Передача проверенного пакета без перекомпиляции.' if firmware_package else
                    'Сборка актуального кода и запись через USB или по сети.')
        dialog_header(self, 'Прошивка контроллера', subtitle)
        footer = dialog_footer(self)
        body = dialog_body(self)
        title = 'Пакет: ' + Path(firmware_package).name if firmware_package else 'Проект: ' + app.project.name
        app.label(body, title, font=FONT_STRONG).pack(anchor='w')
        app.label(body, 'Плата: ' + app.board_name(), font=FONT_SMALL, fg=MUTED).pack(anchor='w', pady=(4, 12))
        modes = tk.Frame(body, bg=PANEL)
        modes.pack(fill='x', pady=(0, 12))
        app.label(modes, 'Режим', font=FONT_SMALL, fg=MUTED).pack(side='left', padx=(0, 12))
        self.mode_box = ttk.Combobox(modes, textvariable=self.mode, values=list(self.mode_values), state='readonly', width=23)
        self.mode_box.pack(side='left')
        self.mode_box.bind('<<ComboboxSelected>>', self.change_mode)
        self.refresh_btn = ttk.Button(modes, text='Обновить COM-порты', command=self.refresh)
        self.refresh_btn.pack(side='right')
        self.ports = ttk.Treeview(body, columns=('port', 'device', 'board'), show='headings', height=4, selectmode='browse')
        for name, title, width in (('port', 'Адрес / порт', 145), ('device', 'Подключение', 230), ('board', 'Распознана плата', 210)):
            self.ports.heading(name, text=title)
            self.ports.column(name, width=width, stretch=False)
        self.ports.pack(fill='x')
        self.ports.bind('<<TreeviewSelect>>', self.select_port)
        controls = tk.Frame(body, bg=PANEL)
        controls.pack(fill='x', pady=(12, 8))
        self.serial_frame = tk.Frame(controls, bg=PANEL)
        app.label(self.serial_frame, 'COM-порт', font=FONT_SMALL, fg=MUTED).grid(row=0, column=0, sticky='w', pady=(0, 6))
        ttk.Entry(self.serial_frame, textvariable=self.address, width=15).grid(row=1, column=0, sticky='w')
        app.label(self.serial_frame, 'Скорость прошивки, бод', font=FONT_SMALL, fg=MUTED).grid(row=0, column=1, sticky='w', padx=(20, 0), pady=(0, 6))
        speeds = [BOARD_SPEED, '9600', '19200', '38400', '57600', '115200', '230400', '460800', '921600', '1000000', '1500000', '2000000']
        ttk.Combobox(self.serial_frame, textvariable=self.speed, values=speeds, width=26).grid(row=1, column=1, sticky='w', padx=(20, 0))
        self.network_frame = tk.Frame(controls, bg=PANEL)
        app.label(self.network_frame, 'IP-адрес или имя контроллера', font=FONT_SMALL, fg=MUTED).grid(row=0, column=0, sticky='w', pady=(0, 6))
        app.label(self.network_frame, 'Порт OTA', font=FONT_SMALL, fg=MUTED).grid(row=0, column=1, sticky='w', padx=(16, 0), pady=(0, 6))
        ttk.Entry(self.network_frame, textvariable=self.host, width=42).grid(row=1, column=0, sticky='ew')
        ttk.Entry(self.network_frame, textvariable=self.ota_port, width=10).grid(row=1, column=1, sticky='w', padx=(16, 0))
        app.label(self.network_frame, 'Пароль OTA — если задан в контроллере; не сохраняется', font=FONT_SMALL, fg=MUTED).grid(row=2, column=0, columnspan=2, sticky='w', pady=(12, 6))
        ttk.Entry(self.network_frame, textvariable=self.password, show='*', width=42).grid(row=3, column=0, columnspan=2, sticky='ew')
        self.uf2_frame = tk.Frame(controls, bg=PANEL)
        app.label(self.uf2_frame,
                  'Сначала Studio соберёт UF2 из текущего проекта. После успешной сборки появится поиск BOOTSEL-диска; COM-порт не нужен.',
                  font=FONT_SMALL, fg=MUTED, wraplength=560, justify='left').pack(anchor='w')
        self.verify_box = ttk.Checkbutton(body, text='Проверить запись, если поддерживается платой', variable=self.verify)
        self.verify_box.pack(anchor='w', pady=(4, 8))
        self.hint = app.label(body, '', justify='left', font=FONT_SMALL, fg=MUTED, wraplength=590)
        self.hint.pack(anchor='w')
        self.status = app.label(body, '', justify='left', font=FONT_SMALL, fg=MUTED, wraplength=590)
        self.status.pack(anchor='w', pady=(12, 0))
        self.submit_btn = ttk.Button(footer, text='Прошить готовый пакет' if firmware_package else 'Собрать и прошить',
                                     style='Accent.TButton', command=self.submit)
        self.submit_btn.pack(side='right')
        ttk.Button(footer, text='Отмена', command=self.close).pack(side='right', padx=(0, CONTROL_GAP))
        self.protocol('WM_DELETE_WINDOW', self.close)
        self.bind('<Escape>', lambda _event: self.close())
        app.install_shortcuts(self)
        self.change_mode()
        self.deiconify()
        self.grab_set()
        self.poll_job = self.after(100, self.poll)
        self.speed_trace = self.speed.trace_add('write', self.remember_speed)
        if self.auto_discover and self.current_protocol == 'serial':
            self.refresh()
        elif self.current_protocol != 'uf2':
            self.status.configure(text='Автопоиск отключён. Укажите адрес вручную или нажмите кнопку обновления списка.')

    def remember_speed(self, *_args):
        text = self.speed.get().strip()
        # Ignore empty/incomplete manual input; keep the last valid preference.
        if not text:
            return
        try:
            speed = upload_speed(None if text == BOARD_SPEED else text)
        except ValueError:
            return
        settings = self.app.config_data
        had_profiles = 'upload_profiles' in settings
        old_profiles = copy.deepcopy(settings.get('upload_profiles'))
        profiles = settings.setdefault('upload_profiles', {}).setdefault(self.base, {})
        previous = self.app.config_data.get('upload_targets', {}).get(self.base, {})
        fallback = previous if previous.get('protocol', 'serial') == 'serial' else {}
        serial = dict(profiles.get('serial', fallback))
        if 'speed' in serial and serial['speed'] == speed:
            return
        serial['speed'] = speed
        profiles['serial'] = public_target(serial)
        if self.app.persist() is False:
            if had_profiles:
                settings['upload_profiles'] = old_profiles
            else:
                settings.pop('upload_profiles', None)
            self.status.configure(text='Скорость действует в текущем окне; сохранить настройки не удалось.')

    def change_mode(self, _event=None):
        protocol = self.mode_values[self.mode.get()]
        previous = self.current_protocol
        changed = protocol != previous
        self.current_protocol = protocol
        if changed and previous in self._protocol_generations:
            self._cancel_protocol(previous)
        self.serial_frame.pack_forget()
        self.network_frame.pack_forget()
        self.uf2_frame.pack_forget()
        if protocol == 'network':
            self.network_frame.pack(fill='x')
        elif protocol == 'serial':
            self.serial_frame.pack(fill='x')
        else:
            self.uf2_frame.pack(fill='x')
        self.verify_box.configure(state='disabled' if protocol in ('network', 'uf2') else 'normal')
        self.submit_btn.configure(text='Собрать UF2…' if protocol == 'uf2' else
                                  'Прошить готовый пакет' if self.firmware_package else 'Собрать и прошить')
        if protocol == 'uf2':
            self.refresh_btn.pack_forget()
            self.ports.pack_forget()
        else:
            self.refresh_btn.pack(side='right')
            self.refresh_btn.configure(text='Найти устройства OTA' if protocol == 'network' else 'Обновить COM-порты')
            self.ports.pack(fill='x')
        payload = 'проверенный экспорт без перекомпиляции' if self.firmware_package else 'текущий проект после сборки'
        self.hint.configure(text=('OTA: ESP32 / ESP8266 с уже работающей ArduinoOTA и доступом к сети.\nIP можно ввести вручную или выполнить поиск кнопкой. Для ESP32 нужен раздел Flash с поддержкой OTA.\nПроверку передачи выполняет OTA-загрузчик. Будет записан ' + payload + '.' if protocol == 'network' else
            'UF2 будет собран только для текущего проекта и выбранного FQBN. После сборки можно выбрать BOOTSEL-диск, повторить поиск без компиляции или сохранить файл вручную.' if protocol == 'uf2' else
            'Скорость можно выбрать или ввести вручную; значение сохраняется сразу.\n«Из параметров платы» использует скорость выбранного профиля.\nБудет записан ' + payload + '.'))
        self.render_ports()
        center_dialog(self, self.app)
        if changed and protocol == 'serial' and self.auto_discover:
            self.refresh()

    def render_ports(self):
        self.ports.delete(*self.ports.get_children())
        self.displayed_ports = {}
        protocol = self.mode_values[self.mode.get()]
        if protocol == 'uf2':
            self.status.configure(text='Сборка UF2 начнётся после нажатия кнопки.')
            return
        for port in self.found_ports:
            if port['protocol'] != protocol:
                continue
            item = 'port-' + str(len(self.displayed_ports))
            self.displayed_ports[item] = port
            address = port['address'] + (':' + str(port['ota_port']) if protocol == 'network' else '')
            self.ports.insert('', 'end', iid=item, values=(address, port['device'], port['boards']))
        if not self._has_current_search():
            count = len(self.displayed_ports)
            self.status.configure(text=('Найдено устройств: %d. Выберите нужное или укажите адрес вручную.' % count) if count else
                                  'Устройства не найдены. Обновите список или укажите адрес вручную.')

    def select_port(self, _event=None):
        selected = self.ports.selection()
        port = self.displayed_ports.get(selected[0]) if selected else None
        if port:
            if port['protocol'] == 'network':
                self.host.set(port['address'])
                self.ota_port.set(str(port['ota_port']))
            else:
                self.address.set(port['address'])

    def refresh(self):
        if self._closed:
            return
        protocol = self.mode_values[self.mode.get()]
        if protocol == 'uf2':
            self.status.configure(text='Сначала соберите UF2; поиск BOOTSEL-диска откроется после успешной сборки.')
            return
        self.current_protocol = protocol
        self._protocol_generations[protocol] += 1
        generation = self._protocol_generations[protocol]
        self._discovery_pending[protocol] = generation
        self.status.configure(text='Поиск COM-портов…' if protocol == 'serial' else 'Поиск устройств OTA (не более 8 с)…')
        self._start_pending_discovery(protocol)

    def _has_current_search(self):
        protocol = self.current_protocol
        if self._discovery_pending.get(protocol) == self._protocol_generations[protocol]:
            return True
        with self._discovery_lock:
            active = self._discovery_active.get(protocol)
            return bool(active and active['owner'] == id(self)
                        and active['generation'] == self._protocol_generations[protocol]
                        and not active['cancel_event'].is_set())

    def _start_pending_discovery(self, protocol):
        if self._closed or protocol != self.current_protocol:
            return
        generation = self._discovery_pending.get(protocol)
        if generation is None:
            return
        cancel_event = threading.Event()
        record = {'owner': id(self), 'generation': generation, 'cancel_event': cancel_event}
        with self._discovery_lock:
            active = self._discovery_active.get(protocol)
            if active is not None:
                active['cancel_event'].set()
                return
            self._discovery_active[protocol] = record
        self._discovery_pending.pop(protocol, None)
        self._discovery_workers[protocol] = record
        cli, config = self.app.config_data['arduino_cli'], self.app.config_data['cli_config']
        def worker():
            try:
                ports = discover_ports(cli, config, protocol=protocol, cancel_event=cancel_event)
                result = ('ports', ports)
            except DiscoveryCancelled:
                result = ('cancelled', None)
            except Exception as exc:
                result = ('error', str(exc))
            finally:
                with self._discovery_lock:
                    if self._discovery_active.get(protocol) is record:
                        del self._discovery_active[protocol]
            self.queue.put((protocol, generation, result[0], result[1]))
        try:
            thread = threading.Thread(target=worker, name='upload-discovery-' + protocol, daemon=True)
            record['thread'] = thread
            thread.start()
        except Exception as exc:
            with self._discovery_lock:
                if self._discovery_active.get(protocol) is record:
                    del self._discovery_active[protocol]
            if self._discovery_workers.get(protocol) is record:
                self._discovery_workers.pop(protocol, None)
            self.status.configure(text='Не удалось запустить поиск: ' + str(exc))

    def _cancel_protocol(self, protocol):
        self._protocol_generations[protocol] += 1
        self._discovery_pending.pop(protocol, None)
        with self._discovery_lock:
            active = self._discovery_active.get(protocol)
            if active and active['owner'] == id(self):
                active['cancel_event'].set()

    def poll(self):
        if self._closed:
            return
        while True:
            try:
                protocol, generation, event, payload = self.queue.get_nowait()
            except queue.Empty:
                break
            record = self._discovery_workers.get(protocol)
            if record and record['generation'] == generation:
                self._discovery_workers.pop(protocol, None)
            if (self._closed or generation != self._protocol_generations[protocol]
                    or protocol != self.current_protocol):
                continue
            if event == 'ports':
                self._found_by_protocol[protocol] = payload
                self.found_ports = self._found_by_protocol['serial'] + self._found_by_protocol['network']
                self.render_ports()
            elif event == 'error':
                self.status.configure(text=payload)
        for protocol in tuple(self._discovery_pending):
            self._start_pending_discovery(protocol)
        self.poll_job = self.after(100, self.poll)

    def submit(self):
        protocol = self.mode_values[self.mode.get()]
        if protocol == 'uf2':
            if self.architecture != 'rp2040':
                messagebox.showerror('Прошивка контроллера', 'Загрузка UF2 доступна только для семейства RP2040.', parent=self)
                return
            if self.firmware_package:
                messagebox.showerror('Прошивка контроллера',
                    'Для готового пакета выберите его UF2-файл через кнопку сохранения или повторной передачи после сборки.', parent=self)
                return
            profiles = self.app.config_data.setdefault('upload_profiles', {}).setdefault(self.base, {})
            profiles['mode'] = 'uf2'
            self.app.persist()
            self.close()
            self.app.start_build('uf2')
            return
        try:
            if protocol == 'network' and self.architecture not in ('esp32', 'esp8266'):
                raise ValueError('OTA в этой версии поддерживается для ESP32 и ESP8266.')
            target = upload_target({'protocol': protocol, 'verify': self.verify.get() if protocol == 'serial' else False,
                'address': self.address.get() if protocol == 'serial' else self.host.get(),
                'speed': '' if self.speed.get() == BOARD_SPEED else self.speed.get(),
                'ota_port': self.ota_port.get(), 'password': self.password.get()})
        except ValueError as exc:
            messagebox.showerror('Прошивка контроллера', str(exc), parent=self)
            return
        saved = public_target(target)
        settings = self.app.config_data
        had_profiles = 'upload_profiles' in settings
        old_profiles = copy.deepcopy(settings.get('upload_profiles'))
        profiles = settings.setdefault('upload_profiles', {}).setdefault(self.base, {})
        profiles[protocol] = saved
        profiles['mode'] = protocol
        targets = self.app.config_data.setdefault('upload_targets', {})
        had_target = self.base in targets
        old_target = copy.deepcopy(targets.get(self.base))
        targets[self.base] = saved
        if self.app.persist() is False:
            if had_profiles:
                settings['upload_profiles'] = old_profiles
            else:
                settings.pop('upload_profiles', None)
            if had_target:
                targets[self.base] = old_target
            else:
                targets.pop(self.base, None)
            append_output = getattr(self.app, 'append_output', None)
            if callable(append_output):
                append_output('Предупреждение: настройки передачи не сохранены; выбранная загрузка продолжится с текущими параметрами.\n', 'error')
        self.close()
        self.app.start_build('upload', upload=target, firmware_package=self.firmware_package)

    def close(self):
        if self._closed:
            return
        self._closed = True
        for protocol in tuple(self._protocol_generations):
            self._protocol_generations[protocol] += 1
            self._discovery_pending.pop(protocol, None)
            with self._discovery_lock:
                active = self._discovery_active.get(protocol)
                if active and active['owner'] == id(self):
                    active['cancel_event'].set()
        if self.speed_trace is not None:
            try:
                self.speed.trace_remove('write', self.speed_trace)
            except tk.TclError:
                pass
            self.speed_trace = None
        self.password.set('')
        try:
            self.after_cancel(self.poll_job)
        except tk.TclError:
            pass
        try:
            self.grab_release()
        except tk.TclError:
            pass
        self.app.upload_dialog = None
        self.destroy()


class UploadFeatures:
    def start_upload(self, firmware_package=None, auto_discover=True):
        dialog = self.upload_dialog
        if dialog and dialog.winfo_exists():
            if dialog.firmware_package != firmware_package:
                self.set_status('Закройте текущий диалог перед выбором другого пакета прошивки')
                return
            dialog.lift()
            return
        if not self.ensure_idle() or self.service.running:
            return
        if self.hardware_dialog and self.hardware_dialog.winfo_exists():
            self.set_status('Завершите настройку платы перед прошивкой')
            return
        if not self.project and not firmware_package:
            self.set_status('Сначала откройте проект для прошивки')
            return
        self.cancel_auto()
        if split_fqbn(self.config_data['fqbn'])[0].split(':')[1] == 'stm32':
            from stm32_dialog import Stm32UploadDialog
            self.upload_dialog = Stm32UploadDialog(self, firmware_package=firmware_package,
                                                   initial_mode=None)
        else:
            self.upload_dialog = UploadDialog(self, auto_discover=auto_discover,
                                              firmware_package=firmware_package)

    def start_ota_upload(self, firmware_package=None):
        arch = split_fqbn(self.config_data['fqbn'])[0].split(':')[1]
        dialog = self.upload_dialog
        if dialog and dialog.winfo_exists():
            if dialog.firmware_package != firmware_package:
                self.set_status('Закройте текущий диалог перед выбором другого пакета прошивки')
                return
            current_mode = dialog.mode.get()
            if (arch == 'stm32' and current_mode != 'stm32_ota') or (arch != 'stm32' and MODES.get(current_mode) != 'network'):
                self.set_status('Закройте текущий диалог и откройте отдельный режим OTA')
                return
            dialog.lift()
            return
        if not self.ensure_idle() or self.service.running:
            return
        if self.hardware_dialog and self.hardware_dialog.winfo_exists():
            self.set_status('Завершите настройку платы перед прошивкой')
            return
        if arch not in ('esp32', 'esp8266', 'stm32'):
            self.set_status('Для выбранной архитектуры OTA-транспорт не реализован')
            return
        if not self.project and not firmware_package:
            self.set_status('Откройте проект или выберите проверенный экспорт для OTA')
            return
        self.cancel_auto()
        if arch == 'stm32':
            from stm32_dialog import Stm32UploadDialog
            self.upload_dialog = Stm32UploadDialog(self, firmware_package=firmware_package,
                                                   initial_mode='stm32_ota')
        else:
            self.upload_dialog = UploadDialog(self, initial_protocol='network', auto_discover=False,
                                              firmware_package=firmware_package)

    def open_uf2_transfer(self, image, expected_family, allow_absolute_block=False):
        """Open transfer UI for the UF2 emitted by the just-completed build."""
        if not image or not Path(image).is_file() or expected_family is None:
            self.set_status('UF2 из текущей сборки недоступен; повторите сборку')
            return
        try:
            self.upload_dialog = Uf2TransferDialog(self, image, expected_family, allow_absolute_block)
        except (OSError, ValueError) as exc:
            messagebox.showerror('Загрузка UF2', str(exc), parent=self)
            self.set_status('UF2 собран, но не удалось открыть передачу')


class Uf2TransferDialog(tk.Toplevel):
    """Select a BOOTSEL volume, retry discovery, or save this build's UF2."""
    def __init__(self, app, image, expected_family, allow_absolute_block=False):
        super().__init__(app)
        self.app = app
        self.image = Path(image).resolve(strict=True)
        self.expected_family = int(expected_family)
        self.allow_absolute_block = bool(allow_absolute_block)
        self.drives = []
        self.drive_by_label = {}
        self._closed = False
        self._task_generation = 0
        self._busy = False
        self._active_task_kind = None
        self._tasks = queue.Queue()
        self.title('Загрузка прошивки UF2 · FLP2 Studio')
        self.configure(bg=PANEL)
        self.transient(app)
        self.resizable(True, True)
        self.protocol('WM_DELETE_WINDOW', self.close)
        dialog_header(self, 'UF2 для RP2040', 'Образ собран для текущего проекта и платы.')
        body = dialog_body(self)
        self.file_label = app.label(body, 'Файл: ' + self.image.name, font=FONT_STRONG,
                                    wraplength=700, justify='left')
        self.file_label.pack(anchor='w', fill='x')
        self.path_label = app.label(body, str(self.image), font=FONT_SMALL, fg=MUTED,
                                    wraplength=700, justify='left')
        self.path_label.pack(anchor='w', fill='x', pady=(3, 10))
        app.label(body, 'Передача подтверждает запись файла через файловый API, но не запуск программы. Если том не сообщает серийный номер, передача блокируется. BOOTSEL подтверждает семейство, но не уникальный экземпляр платы. Если диск не найден: зажмите BOOTSEL и нажмите «Повторить поиск». COM-порт не требуется.',
                  font=FONT_SMALL, fg=MUTED, wraplength=700, justify='left').pack(anchor='w', fill='x', pady=(0, 12))
        row = tk.Frame(body, bg=PANEL)
        row.pack(fill='x')
        app.label(row, 'BOOTSEL-диск', font=FONT_SMALL, fg=MUTED).pack(side='left', padx=(0, 10))
        self.drive_value = tk.StringVar(value='')
        self.drive_box = ttk.Combobox(row, textvariable=self.drive_value, state='readonly', width=36)
        self.drive_box.pack(side='left', fill='x', expand=True)
        self.drive_box.bind('<<ComboboxSelected>>', self.select_drive)
        self.status = app.label(body, '', font=FONT_SMALL, fg=MUTED, wraplength=620, justify='left')
        self.status.pack(anchor='w', pady=(12, 4))
        footer = dialog_footer(self)
        self.refresh_button = ttk.Button(footer, text='Повторить поиск', command=self.refresh)
        self.refresh_button.pack(side='left')
        ttk.Button(footer, text='Сохранить UF2…', command=self.save_copy).pack(side='left', padx=(8, 0))
        self.copy_button = ttk.Button(footer, text='Скопировать на BOOTSEL', style='Accent.TButton', command=self.copy)
        self.copy_button.pack(side='right')
        ttk.Button(footer, text='Закрыть', command=self.close).pack(side='right', padx=(0, CONTROL_GAP))
        self.bind('<Configure>', self._resize_text)
        self.bind('<Escape>', lambda _event: self.close())
        self.refresh()
        self.minsize(560, 260)
        center_dialog(self, app)
        self.grab_set()
        self.app.upload_dialog = self
        self.poll_job = self.after(100, self.poll)

    def _resize_text(self, _event=None):
        """Let wrapped content follow the window width and the active Tk scale."""
        if self._closed:
            return
        width = max(320, self.winfo_width() - 2 * DIALOG_PAD - 24)
        try:
            self.file_label.configure(wraplength=width)
            self.path_label.configure(wraplength=width)
            self.status.configure(wraplength=width)
        except tk.TclError:
            pass

    def _set_busy(self, busy, operation=None):
        self._busy = bool(busy)
        if not busy:
            self._active_task_kind = None
        self.refresh_button.configure(state='disabled' if busy else 'normal')
        self.drive_box.configure(state='disabled' if busy else 'readonly')
        selected = self.drive_value.get() in self.drive_by_label
        self.copy_button.configure(state='disabled' if busy or not selected else 'normal')
        if operation:
            self.status.configure(text=operation)

    def _start_task(self, kind, operation):
        if self._closed or self._busy:
            return
        self._task_generation += 1
        generation = self._task_generation
        self._active_task_kind = kind
        self._set_busy(True, 'Поиск загрузочных дисков…' if kind == 'discover' else
                       'Передаю UF2 загрузчику…')

        def worker():
            try:
                result = ('ok', operation())
            except Exception as exc:
                result = ('error', exc)
            self._tasks.put((generation, kind, result[0], result[1]))

        try:
            thread = threading.Thread(target=worker, name='uf2-' + kind, daemon=True)
            thread.start()
        except Exception as exc:
            self._set_busy(False)
            self.status.configure(text='Не удалось запустить задачу: %s' % exc)

    def poll(self):
        if self._closed:
            return
        while True:
            try:
                generation, kind, event, payload = self._tasks.get_nowait()
            except queue.Empty:
                break
            if generation != self._task_generation or self._closed:
                continue
            self._set_busy(False)
            if kind == 'discover':
                if event == 'ok':
                    self._render_drives(payload)
                else:
                    self.drives = []
                    self._render_drives([])
                    self.status.configure(text='Не удалось проверить загрузочные диски: ' + str(payload))
            elif kind == 'copy':
                if event == 'ok':
                    self.status.configure(text='Передача UF2 через файловый API подтверждена. Запуск программы не подтверждён.')
                    messagebox.showinfo('Загрузка UF2',
                        'Передача UF2 через файловый API подтверждена. Запуск программы этой операцией не подтверждён.', parent=self)
                else:
                    self.status.configure(text='Результат передачи не подтверждён: %s. Исходный UF2 сохранён; можно повторить поиск.' % payload)
                    messagebox.showerror('Загрузка UF2', str(payload), parent=self)
                    self.refresh()
        self.poll_job = self.after(100, self.poll)

    def refresh(self):
        self._start_task('discover', discover_uf2_drives)

    def _render_drives(self, drives):
        previous = self.drive_by_label.get(self.drive_value.get())
        self.drives = list(drives)
        labels = []
        self.drive_by_label = {}
        for index, drive in enumerate(self.drives, 1):
            label = '%s — %s [%s]' % (drive['root'], drive['label'], drive['board_id'])
            # Drive letters and board IDs are normally unique; keep labels unique if not.
            if label in self.drive_by_label:
                label += ' (%d)' % index
            labels.append(label)
            self.drive_by_label[label] = drive
        self.drive_box.configure(values=labels)
        if previous:
            retained = self.drive_by_label.get(self.drive_value.get())
            if (not retained or not previous.get('volume_serial') or
                    retained.get('volume_serial') != previous.get('volume_serial') or
                    str(retained.get('board_id', '')).casefold() != str(previous.get('board_id', '')).casefold()):
                self.drive_value.set('')
        elif len(labels) == 1:
            self.drive_value.set(labels[0])
        elif self.drive_value.get() not in self.drive_by_label:
            self.drive_value.set('')
        self.copy_button.configure(state='normal' if self.drive_value.get() in self.drive_by_label else 'disabled')
        if self.drives:
            self.status.configure(text='Найдено загрузочных дисков: %d. Выберите целевую плату и нажмите копирование.' % len(self.drives))
        else:
            self.status.configure(text='BOOTSEL-диск не найден. Переведите плату в режим BOOTSEL и повторите поиск. UF2 уже собран и сохранён; повторной компиляции не будет.')

    def select_drive(self, _event=None):
        self.copy_button.configure(state='normal' if self.drive_value.get() in self.drive_by_label else 'disabled')

    def copy(self):
        if self._busy:
            return
        drive = self.drive_by_label.get(self.drive_value.get())
        if not drive:
            self.status.configure(text='Выберите найденный BOOTSEL-диск.')
            return
        self._start_task('copy', lambda: copy_uf2_to_drive(
            self.image, drive, self.expected_family, self.allow_absolute_block))

    def save_copy(self):
        destination = filedialog.asksaveasfilename(parent=self, title='Сохранить UF2',
            initialfile=self.image.name, defaultextension='.uf2', filetypes=[('Прошивка UF2', '*.uf2')])
        if not destination:
            return
        try:
            source_hash = hashlib.sha256(self.image.read_bytes()).digest()
            shutil.copyfile(self.image, destination)
            saved = Path(destination)
            if saved.stat().st_size != self.image.stat().st_size or hashlib.sha256(saved.read_bytes()).digest() != source_hash:
                raise OSError('Контрольная сумма сохранённого UF2 не совпала с исходным файлом.')
        except OSError as exc:
            messagebox.showerror('Сохранение UF2', 'Не удалось сохранить UF2: %s' % exc, parent=self)
            return
        self.status.configure(text='UF2 сохранён для ручной загрузки: ' + destination)

    def close(self):
        if self._closed:
            return
        if self._busy and self._active_task_kind == 'copy':
            self.status.configure(text='Передача уже начата. Безопасная отмена недоступна; дождитесь результата перед закрытием.')
            return
        self._closed = True
        self._task_generation += 1
        try:
            self.after_cancel(self.poll_job)
        except (AttributeError, tk.TclError):
            pass
        if getattr(self.app, 'upload_dialog', None) is self:
            self.app.upload_dialog = None
        try:
            self.grab_release()
        except tk.TclError:
            pass
        self.destroy()
