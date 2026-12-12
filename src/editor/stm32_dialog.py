"""STM32 upload UI. Opening the window never probes a controller."""
import queue
import re
import threading
import tkinter as tk
from pathlib import Path
from tkinter import messagebox, ttk

from editor_widgets import PANEL, MUTED
from editor_theme import FONT_SMALL, FONT_STRONG, CONTROL_GAP, center_dialog, dialog_header, dialog_footer, dialog_body
from port_service import network_address, upload_speed
from stm32_service import (LABELS, board_profile, cube_cli, discover_cube,
                           discover_uart, selected_device, ota_info, stm32_target)


def remembered_preferences(preferences, mode, values):
    """Persist only independently valid, non-secret preferences for one mode."""
    saved = dict(preferences.get(mode, {}))
    saved.pop('password', None)
    address = str(values.get('address', '')).strip()
    if mode in ('stm32_swd', 'stm32_dfu'):
        valid_address = not address or bool(re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_-]{1,127}', address))
        normalized_address = address.upper()
    elif mode == 'stm32_uart':
        valid_address = not address or bool(re.fullmatch(r'COM[1-9][0-9]*', address, re.I))
        normalized_address = address.upper()
    else:
        valid_address, normalized_address = not address, ''
        if address:
            try:
                normalized_address = network_address(address)
                valid_address = True
            except ValueError:
                pass
    if valid_address:
        saved['address'] = normalized_address

    if mode == 'stm32_uart':
        try:
            saved['speed'] = upload_speed(values.get('speed')) or 115200
        except ValueError:
            pass
    elif mode == 'stm32_swd':
        frequency = str(values.get('frequency', '')).strip()
        if frequency.isascii() and frequency.isdecimal() and 5 <= int(frequency) <= 50000:
            saved['frequency'] = int(frequency)
        if values.get('connect_mode') in ('UR', 'NORMAL', 'HOTPLUG'):
            saved['connect_mode'] = values['connect_mode']
    elif mode == 'stm32_ota':
        port = str(values.get('ota_port', '')).strip()
        if port.isascii() and port.isdecimal() and 1 <= int(port) <= 65535:
            saved['ota_port'] = int(port)
    return saved


class Stm32UploadDialog(tk.Toplevel):
    def __init__(self, app, firmware_package=None, initial_mode=None):
        super().__init__(app)
        self.withdraw()
        self.app = app
        self.title('Прошивка STM32 · Среда прошивки для FLProg')
        self.configure(bg=PANEL)
        self.transient(app)
        self.resizable(False, False)
        self.key = app.config_data['fqbn']
        self.preferences = dict(app.config_data.get('stm32_upload_profiles', {}).get(self.key, {}))
        self.firmware_package = firmware_package
        self.mode = tk.StringVar(value=initial_mode or self.preferences.get('mode', 'stm32_swd'))
        if self.mode.get() not in LABELS:
            self.mode.set('stm32_swd')
        self.mode_label = tk.StringVar(value=LABELS[self.mode.get()])
        self.address = tk.StringVar()
        self.speed = tk.StringVar()
        self.frequency = tk.StringVar()
        self.connect_mode = tk.StringVar()
        self.ota_port = tk.StringVar()
        self.password = tk.StringVar()
        self.events = queue.Queue()
        self.working = False
        self.closed = False
        self.restoring = False
        self.displayed = {}
        self.devices = {}
        self.traces = []
        subtitle = 'Проверенный пакет без перекомпиляции · ST-Link, системный UART, USB DFU и FLProg OTA' if firmware_package else 'Сборка текущего проекта · ST-Link, системный UART, USB DFU и FLProg OTA'
        dialog_header(self, 'Прошивка STM32', subtitle, compact=True)
        footer = dialog_footer(self)
        body = dialog_body(self)
        title = 'Пакет: ' + Path(firmware_package).name if firmware_package else 'Проект: ' + app.project.name
        app.label(body, title, font=FONT_STRONG).pack(anchor='w')
        app.label(body, 'Плата: ' + app.board_name(), font=FONT_SMALL, fg=MUTED, wraplength=660).pack(anchor='w', pady=(4, 8))
        try:
            profile = board_profile(app.config_data['arduino_cli'], app.config_data['cli_config'], self.key)
            description = '%s · приложение 0x%08X · максимум %d КиБ' % (profile['product'], profile['address'], profile['maximum']//1024)
            if profile['address'] == 0x08000000:
                description += '\nОбычный профиль: запись начинается с начала Flash, включая область прежнего загрузчика.'
            else:
                description += '\nСмещённое приложение: нужен уже установленный совместимый загрузчик.'
        except (ValueError, OSError) as exc:
            description = str(exc)
        app.label(body, description, font=FONT_SMALL, fg=MUTED, wraplength=660, justify='left').pack(anchor='w', pady=(0, 12))
        row = tk.Frame(body, bg=PANEL)
        row.pack(fill='x')
        self.mode_box = ttk.Combobox(row, textvariable=self.mode_label, values=list(LABELS.values()), state='readonly', width=34)
        self.mode_box.pack(side='left')
        self.mode_box.bind('<<ComboboxSelected>>', self.change_mode)
        self.refresh_btn = ttk.Button(row, text='Обновить список', command=self.refresh)
        self.refresh_btn.pack(side='right')
        table = tk.Frame(body, bg=PANEL)
        table.pack(fill='x', pady=10)
        self.ports = ttk.Treeview(table, columns=('address', 'device', 'detail'), show='headings', height=2, selectmode='browse')
        for key, title, width in (('address', 'Серийный номер / адрес', 235), ('device', 'Устройство', 245), ('detail', 'Подключение', 170)):
            self.ports.heading(key, text=title)
            self.ports.column(key, width=width, stretch=False)
        self.ports.pack(side='left', fill='x', expand=True)
        scrollbar = ttk.Scrollbar(table, orient='vertical', command=self.ports.yview)
        scrollbar.pack(side='right', fill='y')
        self.ports.configure(yscrollcommand=scrollbar.set)
        self.ports.bind('<<TreeviewSelect>>', self.select_device)
        app.label(body, 'Выбранное устройство: серийный номер, COM-порт или IP для OTA', font=FONT_SMALL, fg=MUTED).pack(anchor='w')
        ttk.Entry(body, textvariable=self.address).pack(fill='x', pady=(4, 10))
        self.options = tk.Frame(body, bg=PANEL)
        self.options.pack(fill='x')
        self.swd_frame = tk.Frame(self.options, bg=PANEL)
        self.uart_frame = tk.Frame(self.options, bg=PANEL)
        self.ota_frame = tk.Frame(self.options, bg=PANEL)
        app.label(self.swd_frame, 'Частота SWD, кГц', font=FONT_SMALL, fg=MUTED).grid(row=0, column=0, sticky='w')
        ttk.Combobox(self.swd_frame, textvariable=self.frequency, values=('50', '100', '400', '950', '1800', '4000', '8000'), width=18).grid(row=1, column=0, sticky='w', pady=4)
        app.label(self.swd_frame, 'Режим подключения', font=FONT_SMALL, fg=MUTED).grid(row=0, column=1, padx=20, sticky='w')
        ttk.Combobox(self.swd_frame, textvariable=self.connect_mode, values=('UR', 'NORMAL', 'HOTPLUG'), state='readonly', width=18).grid(row=1, column=1, padx=20, sticky='w')
        app.label(self.uart_frame, 'Скорость UART, бод · 8E1', font=FONT_SMALL, fg=MUTED).pack(anchor='w')
        ttk.Combobox(self.uart_frame, textvariable=self.speed, values=('9600', '19200', '38400', '57600', '115200', '230400', '460800', '921600'), width=22).pack(anchor='w', pady=4)
        app.label(self.ota_frame, 'Порт OTA', font=FONT_SMALL, fg=MUTED).grid(row=0, column=0, sticky='w')
        ttk.Entry(self.ota_frame, textvariable=self.ota_port, width=10).grid(row=1, column=0, sticky='w', pady=4)
        app.label(self.ota_frame, 'Пароль OTA — не сохраняется', font=FONT_SMALL, fg=MUTED).grid(row=0, column=1, sticky='w', padx=(20, 0))
        ttk.Entry(self.ota_frame, textvariable=self.password, show='*', width=38).grid(row=1, column=1, sticky='w', padx=(20, 0))
        self.hint = app.label(body, '', font=FONT_SMALL, fg=MUTED, wraplength=660, justify='left')
        self.hint.pack(anchor='w', pady=(10, 4))
        initial_status = ('Поиск устройств не выполнялся. Подключение и передача начнутся только после явного подтверждения.'
                          if initial_mode == 'stm32_ota' else
                          'Нажмите «Обновить список». Подключение к ядру и запись выполняются только по кнопке прошивки.')
        self.status = app.label(body, initial_status, font=FONT_SMALL, fg=MUTED, wraplength=660, justify='left')
        self.status.pack(anchor='w', pady=(8, 0))
        self.submit_btn = ttk.Button(footer, text='Прошить готовый пакет' if firmware_package else 'Собрать и прошить',
                                     style='Accent.TButton', command=self.submit)
        self.submit_btn.pack(side='right')
        ttk.Button(footer, text='Отмена', command=self.close).pack(side='right', padx=(0, CONTROL_GAP))
        self.restore()
        for variable in (self.address, self.speed, self.frequency, self.connect_mode, self.ota_port):
            self.traces.append((variable, variable.trace_add('write', self.remember)))
        self.protocol('WM_DELETE_WINDOW', self.close)
        self.bind('<Escape>', lambda event: self.close())
        app.install_shortcuts(self)
        self.poll_job = self.after(100, self.poll)
        self.deiconify()
        center_dialog(self, app)
        self.grab_set()

    def values(self):
        return dict(protocol=self.mode.get(), address=self.address.get(), speed=self.speed.get(),
                    frequency=self.frequency.get(), connect_mode=self.connect_mode.get(),
                    ota_port=self.ota_port.get(), password=self.password.get())

    def remember(self, *_args):
        if self.restoring:
            return
        mode = self.mode.get()
        values = self.values()
        # Each preference is validated separately; secrets are never returned.
        self.preferences[mode] = remembered_preferences(self.preferences, mode, values)
        self.preferences['mode'] = mode
        self.app.config_data.setdefault('stm32_upload_profiles', {})[self.key] = self.preferences
        self.app.persist()

    def restore(self):
        self.restoring = True
        mode = self.mode.get()
        saved = self.preferences.get(mode, {})
        self.address.set(saved.get('address', ''))
        self.speed.set(str(saved.get('speed', 115200)))
        self.frequency.set(str(saved.get('frequency', 1800)))
        self.connect_mode.set(saved.get('connect_mode', 'UR'))
        self.ota_port.set(str(saved.get('ota_port', 3233)))
        self.password.set('')
        self.restoring = False
        for frame in (self.swd_frame, self.uart_frame, self.ota_frame):
            frame.pack_forget()
        frame = {'stm32_swd': self.swd_frame, 'stm32_uart': self.uart_frame, 'stm32_ota': self.ota_frame}.get(mode)
        if frame:
            frame.pack(fill='x')
        self.refresh_btn.configure(text='Проверить адрес OTA' if mode == 'stm32_ota' else 'Обновить список')
        hints = {
            'stm32_swd': 'Выбор по серийному номеру ST-Link. UR — подключение под сбросом, нужен NRST. Проверка записи обязательна.',
            'stm32_uart': 'Переведите STM32 в системный загрузчик. Для F407 используются USART1/USART3, не UART6 PC6/PC7. COM-порт определяет адаптер, но не уникальный экземпляр STM32; Cube повторно проверит адрес и Device ID непосредственно перед записью. Проверьте UART-пины и BOOT по модели MCU. После записи верните BOOT и нажмите RESET.',
            'stm32_dfu': 'Переведите плату в USB DFU. Выбор по серийному номеру, а не по порядку USB1/USB2. Нужен драйвер DFU. После записи выйдите из загрузчика и нажмите RESET.',
            'stm32_ota': 'Наша FLProg STM32 OTA через W5500, обычно TCP 3233. Нужны установленный загрузчик и OTA-профиль. Транспорт использует обычный TCP без шифрования: не передавайте конфиденциальный образ через ненадёжную сеть. Проверка адреса читает FLPINFO?; прошивку не передаёт. Пароль не сохраняется.'}
        self.hint.configure(text=hints[mode] + '\nПараметры сохраняются сразу. Время сборки и прошивки будет в журнале.')
        self.render()
        center_dialog(self, self.app)

    def change_mode(self, _event=None):
        self.remember()
        self.mode.set(next(key for key, label in LABELS.items() if label == self.mode_label.get()))
        self.restore()
        self.remember()

    def render(self):
        self.ports.delete(*self.ports.get_children())
        self.displayed = {}
        for i, device in enumerate(self.devices.get(self.mode.get(), [])):
            key = str(i)
            self.displayed[key] = device
            self.ports.insert('', 'end', iid=key, values=(device['address'], device['device'], device.get('detail', '')))

    def select_device(self, _event=None):
        selected = self.ports.selection()
        if selected and selected[0] in self.displayed:
            device = self.displayed[selected[0]]
            self.address.set(device['address'])
            if 'ota_port' in device:
                self.ota_port.set(str(device['ota_port']))

    def refresh(self):
        if self.working or self.closed:
            return
        mode = self.mode.get()
        try:
            target = stm32_target(dict(self.values(), password='')) if mode == 'stm32_ota' else None
            programmer = cube_cli() if target is None else None
        except ValueError as exc:
            self.status.configure(text=str(exc))
            return
        self.working = True
        existing_devices = tuple(self.devices.get(mode, ()))
        self.refresh_btn.configure(state='disabled')
        self.submit_btn.configure(state='disabled')
        self.mode_box.configure(state='disabled')
        self.status.configure(text='Читаю список устройств…' if target is None else 'Читаю сведения OTA по указанному адресу…')
        def worker():
            try:
                if target:
                    info = ota_info(target['address'], target['ota_port'])
                    device = dict(protocol=mode, address=target['address'], ota_port=target['ota_port'],
                                  device=info['model'] or 'FLProg STM32 OTA',
                                  detail='%s · layout %d' % (info['version'], info['layout']))
                    found = [d for d in existing_devices if (d['address'], d['ota_port']) != (device['address'], device['ota_port'])] + [device]
                else:
                    found = discover_cube(programmer, mode)
                self.events.put(('devices', mode, found))
            except Exception as exc:
                self.events.put(('error', mode, str(exc)))
        threading.Thread(target=worker, daemon=True).start()

    def poll(self):
        if self.closed:
            return
        try:
            event = self.events.get_nowait()
        except queue.Empty:
            pass
        else:
            kind, mode, payload = event
            self.working = False
            self.refresh_btn.configure(state='normal')
            self.submit_btn.configure(state='normal')
            self.mode_box.configure(state='readonly')
            if kind == 'devices':
                self.devices[mode] = payload
                self.render()
                self.status.configure(text='Найдено: %d. Выберите нужное устройство. Запись не выполнялась.' % len(payload))
            else:
                self.status.configure(text=payload)
        self.poll_job = self.after(100, self.poll)

    def submit(self):
        if self.working:
            return
        try:
            target = stm32_target(self.values())
            profile = board_profile(self.app.config_data['arduino_cli'], self.app.config_data['cli_config'], self.key)
            if target['protocol'] == 'stm32_ota' and not profile['layout']:
                raise ValueError('Сначала выберите OTA-профиль STM32 в параметрах платы.')
            if target['protocol'] != 'stm32_ota':
                cube_cli()
                if target['protocol'] == 'stm32_uart':
                    selected_device(discover_uart(), target)
        except (ValueError, OSError) as exc:
            messagebox.showerror('Прошивка STM32', str(exc), parent=self)
            return
        self.remember()
        self.close()
        self.app.start_build('upload', upload=target, firmware_package=self.firmware_package)

    def close(self):
        if self.closed:
            return
        self.closed = True
        self.remember()
        for variable, trace in self.traces:
            variable.trace_remove('write', trace)
        self.password.set('')
        self.after_cancel(self.poll_job)
        self.grab_release()
        self.app.upload_dialog = None
        self.destroy()
