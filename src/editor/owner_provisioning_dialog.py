"""Local owner provisioning wizard for the Protection tab."""
import copy
import queue
import secrets
import threading
import tkinter as tk
from tkinter import filedialog, messagebox, ttk
from pathlib import Path

from editor_widgets import PANEL, MUTED, FG, BG
from editor_theme import FONT_SMALL, FONT_STRONG
from owner_access import ESP_RECOVERY_LAYOUTS, STM_RECOVERY_LAYOUTS, generate_identity
from owner_provisioning import (validate_provisioning_request, prepare_provisioning_bundle,
                                open_provisioning_bundle)
from owner_provisioning_install import inspect_install_bundle
from tk_localization import translate_ui_text

_INSTALL_STEP_LABELS = {
    'target-preflight': 'Проверка выбранной платы, Flash и аппаратного состояния',
    'erase-complete-flash': 'Полное стирание Flash',
    'flash-encrypted-images': 'Запись загрузчика, таблицы разделов и recovery-приложения',
    'flash-owner-config': 'Запись конфигурации владельца',
    'write-reviewed-image': 'Запись и чтение назад recovery-образа',
    'clear-recovery-state': 'Очистка журнала, приложения и staging-области',
    'protect-last': 'Включение защиты после проверки записи',
    'burn-flash-encryption-key': 'Запись ключа шифрования Flash в eFuse (необратимо)',
    'burn-secure-boot-digest': 'Запись digest Secure Boot v2 в eFuse (необратимо)',
    'enable-secure-boot': 'Включение Secure Boot v2 в eFuse',
    'enable-flash-encryption-release': 'Включение Flash Encryption Release в eFuse',
    'lock-security-fuses': 'Фиксация блокировок eFuse (необратимо)',
    'pending-recovery-validation': 'Ожидается ручная проверка запуска recovery',
    'final-boot-check': 'Перезапуск и проверка запуска recovery',
}
_INSTALL_ROLE_LABELS = {
    'esp_bootloader': 'загрузчик', 'esp_partition_table': 'таблица разделов', 'esp_otadata': 'OTA-метаданные',
    'esp_config': 'конфигурация владельца', 'esp_app': 'recovery-приложение', 'stm_s0': 'сектор загрузчика',
    'stm_config_s1': 'конфигурация владельца', 'stm_s4_s5': 'recovery-секторы',
    'stm_journal_s2_s3': 'журнал recovery', 'stm_application': 'пользовательское приложение', 'stm_staging': 'staging-область',
}


class OwnerProvisioningDialog(tk.Toplevel):
    """A cancellable local preparation flow with explicit, user-initiated install actions."""
    PAGE_NAMES = ('Плата и разметка', 'Владелец', 'Данные и TLS', 'Комплект', 'Проверка и результат', 'План установки')

    def __init__(self, app, manager, on_apply=None, context_guard=None):
        super().__init__(manager)
        self.app, self.manager, self.on_apply = app, manager, on_apply
        self.context_guard = context_guard or (lambda: True)
        self.fqbn = str(manager.fqbn)
        self.profile = copy.deepcopy(manager.profile)
        flash = ((self.profile.get('memory') or {}).get('flash') or {})
        self.flash_size = flash.get('maximum') or flash.get('size')
        self.flash_known = flash.get('known') is True and type(self.flash_size) is int
        self.architecture = str(self.profile.get('architecture') or '').casefold()
        self.mcu = str(self.profile.get('mcu') or '').casefold().replace('-', '').replace('_', '')
        self.page = 0
        self._token = 0
        self._cancelled = False
        self._cancel_requested = False
        self._queue = queue.Queue()
        self._poll = None
        self._validated = None
        self._busy = False
        self._active_request = None
        self._active_bundle_password = None
        self._active_owner_password = None
        self._target_expected = None
        self._profile_device_id = None
        self._target_probe = None
        self._install_in_progress = False
        self._install_cancel_event = None
        self._local_cancel_event = None
        self._install_attempted = False
        self._hardware_traces_installed = False
        self._form_states = {}
        self._values = {name: tk.StringVar(self) for name in (
            'mac', 'device_id', 'owner_password', 'owner_password_confirm', 'ssid', 'wifi_password',
            'bundle_password', 'bundle_password_confirm', 'layout', 'slot', 'destination', 'target',
            'endpoint_address', 'part_marking', 'device_id_confirmation')}
        self.protocol_var = tk.StringVar(self, value='esp_rom' if self.architecture == 'esp32' else 'stm32_swd')
        self.erase_confirm_var = tk.BooleanVar(self, value=False)
        self.protection_confirm_var = tk.BooleanVar(self, value=False)
        self.identity_dir = tk.StringVar()
        self.status = tk.StringVar(self, value=translate_ui_text(
            'Подготовка только на этом компьютере. Устройство не опрашивается.'))
        self.title('Первоначальная подготовка защиты')
        self.configure(bg=PANEL)
        self.transient(manager)
        self.geometry('760x650')
        self.minsize(620, 500)
        self.resizable(True, True)
        self.protocol('WM_DELETE_WINDOW', self.cancel)
        self._build()
        self.app.install_shortcuts(self)
        self._show_page()
        self.grab_set()

    def _set_status(self, template, *args):
        self.status.set(translate_ui_text(template, *args))

    def _build(self):
        self.heading = tk.Label(self, text='', bg=PANEL, fg=FG, font=FONT_STRONG, anchor='w')
        self.heading.pack(fill='x', padx=16, pady=(14, 8))
        self.progress = tk.Label(self, text='', bg=PANEL, fg=MUTED, font=FONT_SMALL, anchor='w')
        self.progress.pack(fill='x', padx=16, pady=(0, 8))
        content = tk.Frame(self, bg=PANEL)
        content.pack(fill='both', expand=True, padx=16, pady=6)
        self.body_canvas = tk.Canvas(content, bg=PANEL, highlightthickness=0, bd=0)
        scrollbar = ttk.Scrollbar(content, orient='vertical', command=self.body_canvas.yview)
        self.body_canvas.configure(yscrollcommand=scrollbar.set)
        self.body_canvas.pack(side='left', fill='both', expand=True)
        scrollbar.pack(side='right', fill='y')
        self.body = tk.Frame(self.body_canvas, bg=PANEL)
        self.body_window = self.body_canvas.create_window((0, 0), window=self.body, anchor='nw')
        self.body.bind('<Configure>', lambda _e: self.body_canvas.configure(scrollregion=self.body_canvas.bbox('all')))
        self.body_canvas.bind('<Configure>', lambda e: self.body_canvas.itemconfigure(self.body_window, width=e.width))
        self.footer = tk.Frame(self, bg=PANEL)
        self.footer.pack(fill='x', padx=16, pady=(6, 14))
        self.status_label = tk.Label(self.footer, textvariable=self.status, bg=PANEL, fg=MUTED,
                                     font=FONT_SMALL, anchor='w', justify='left', wraplength=500)
        self.status_label.pack(side='left', fill='x', expand=True)
        self.back_button = ttk.Button(self.footer, text='Назад', command=self.back)
        self.back_button.pack(side='right', padx=(6, 0))
        self.next_button = ttk.Button(self.footer, text='Далее', command=self.next)
        self.next_button.pack(side='right', padx=(6, 0))
        self.cancel_button = ttk.Button(self.footer, text='Отмена', command=self.cancel)
        self.cancel_button.pack(side='right')

    def _label(self, text):
        tk.Label(self.body, text=text, bg=PANEL, fg=FG, font=FONT_SMALL,
                 anchor='w', justify='left', wraplength=680).pack(fill='x', pady=(4, 6))

    def _entry(self, name, label, show=None):
        self._label(label)
        widget = ttk.Entry(self.body, textvariable=self._values[name], show=show or '')
        widget.pack(fill='x', pady=(0, 5))
        setattr(self, name, widget)
        return widget

    def _supported_layouts(self):
        if not self.flash_known:
            return []
        if self.architecture == 'stm32' and self.mcu in ('stm32f407', 'stm32f407xx'):
            return [key for key, data in STM_RECOVERY_LAYOUTS.items() if data[0] == self.flash_size]
        if self.architecture == 'esp32':
            return [key for key, data in ESP_RECOVERY_LAYOUTS.items()
                    if data[0] == self.mcu and data[1] == self.flash_size]
        return []

    def _show_page(self):
        for child in self.body.winfo_children():
            child.destroy()
        self.heading.configure(text=self.PAGE_NAMES[self.page])
        self.progress.configure(text='Шаг %d из %d · FQBN: %s' % (self.page + 1, len(self.PAGE_NAMES), self.fqbn))
        self.back_button.configure(state='normal' if self.page else 'disabled')
        self.next_button.configure(text='Подготовить комплект' if self.page == 3 else
                                   ('Завершить' if self.page == 5 else 'Далее'))
        if self.page == 0:
            if self._supported_layouts():
                self._label('Выбранная плата: %s / %s; Flash %s байт. ESP32 требует ревизию ≥ 3. Профиль фиксируется на время мастера.' %
                            (self.architecture.upper(), self.mcu, self.flash_size))
                self.layout = ttk.Combobox(self.body, values=self._supported_layouts(), state='readonly', textvariable=self._values['layout'])
                self.layout.pack(fill='x', pady=5)
                if not self._get('layout'):
                    self.layout.current(0)
                if self.architecture == 'esp32':
                    self._entry('mac', 'Заводской MAC (12 hex символов; ввод вручную, ещё не проверен):')
                    self.slot = ttk.Combobox(self.body, values=('0', '1'), state='readonly', width=8, textvariable=self._values['slot'])
                    self._label('Пользовательский OTA slot')
                    self.slot.pack(anchor='w')
                    if not self._get('slot'):
                        self.slot.current(0)
                else:
                    self._entry('device_id', 'ID конфигурации F407 (64 hex символа; не заводской UID):')
                    ttk.Button(self.body, text='Создать ID конфигурации', command=self._new_config_id).pack(anchor='w')
            else:
                self._label('Текущая модель или точный размер Flash не поддерживается. Нужны ESP32 rev ≥ 3 / ESP32-C3 4 МиБ либо STM32F407 512 КиБ / 1 МиБ с известной геометрией.')
        elif self.page == 1:
            self._label('Выберите папку существующей пары владельца или создайте новую. Проверка сертификата выполняется локально.')
            row = tk.Frame(self.body, bg=PANEL); row.pack(fill='x')
            ttk.Entry(row, textvariable=self.identity_dir).pack(side='left', fill='x', expand=True)
            ttk.Button(row, text='Выбрать…', command=self._select_identity).pack(side='left', padx=5)
            ttk.Button(row, text='Создать…', command=self._create_identity).pack(side='left')
            self._entry('owner_password', 'Пароль ключа владельца (не менее 12 символов):', '*')
            self._entry('owner_password_confirm', 'Повторите пароль владельца:', '*')
        elif self.page == 2:
            self._label('Секреты используются только для локальной генерации и шифруются в индивидуальный комплект. Они не сохраняются в настройках.')
            self._entry('ssid', 'SSID Wi-Fi (для ESP; для F407 оставьте пустым):')
            self._entry('wifi_password', 'Пароль Wi-Fi (для ESP; для F407 оставьте пустым):', '*')
            self._label('CA и pin сервиса будут включены только после проверки локального набора assets backend. Установка и соединение не выполняются.')
        elif self.page == 3:
            self._label('Укажите новое имя каталога комплекта. Путь назначения обязан отсутствовать; существующие файлы не перезаписываются.')
            row = tk.Frame(self.body, bg=PANEL); row.pack(fill='x')
            self.destination = ttk.Entry(row, textvariable=self._values['destination']); self.destination.pack(side='left', fill='x', expand=True)
            ttk.Button(row, text='Новое имя…', command=self._choose_destination).pack(side='left', padx=5)
            self._entry('bundle_password', 'Новый пароль комплекта (не менее 12 символов):', '*')
            self._entry('bundle_password_confirm', 'Повторите пароль комплекта:', '*')
            self._label('Перед созданием проверяются профиль, ID, owner certificate/key, assets, TLS CA/pin, разметка и локальные образы.')
        elif self.page == 4:
            self._label('Предварительная проверка и отчёт')
            self.review = tk.Text(self.body, height=14, bg=BG, fg=FG, wrap='word', bd=0)
            self.review.pack(fill='both', expand=True)
            self.review.insert('1.0', 'Готовность установки не подтверждена. Устройство не открывается. Результат подготовки не означает аппаратную приёмку.')
            self.review.configure(state='disabled')
        else:
            self._label('План строится локально. FQBN подтверждается вручную. Физическое назначение выбирается вручную; список портов не читается, пока вы явно не нажмёте «Проверить назначение».')
            self.bundle_path = ttk.Entry(self.body, textvariable=self._values['destination'])
            self.bundle_path.pack(fill='x', pady=4)
            ttk.Button(self.body, text='Выбрать существующий комплект…', command=self._choose_bundle).pack(anchor='w')
            self._entry('bundle_password', 'Пароль комплекта для проверки:', '*')
            self._entry('target', 'Точный FQBN из комплекта (ручная сверка):')
            ttk.Button(self.body, text='Построить локальный план', command=self._build_install_plan).pack(anchor='w', pady=5)
            self.install_review = tk.Text(self.body, height=12, bg=BG, fg=FG, wrap='word', bd=0)
            self.install_review.pack(fill='both', expand=True)
            self.install_review.insert('1.0', 'Для установки нужен локальный план без блокирующих причин и ручная read-only проверка выбранного устройства. Запись выполняется только отдельным подтверждённым действием.')
            self.install_review.configure(state='disabled')
            self.protocol_picker = ttk.Combobox(self.body, textvariable=self.protocol_var,
                values=('esp_rom',) if self.architecture == 'esp32' else ('stm32_swd',), state='readonly')
            self._label('Тип адаптера')
            self.protocol_picker.pack(anchor='w', pady=3)
            self._entry('endpoint_address', 'COM-порт ESP или серийный номер ST-Link (ввод вручную):')
            if self.architecture == 'stm32':
                self._entry('part_marking', 'Маркировка корпуса MCU (F407; Device ID 0x413 также встречается у F405):')
            self.probe_button = ttk.Button(self.body, text='Проверить выбранное назначение',
                                           command=self._probe_target, state='disabled')
            self.probe_button.pack(anchor='w', pady=4)
            self.target_report = tk.StringVar(self, value=translate_ui_text('Назначение не проверено.'))
            tk.Label(self.body, textvariable=self.target_report, bg=PANEL, fg=MUTED,
                     justify='left', anchor='w', wraplength=680).pack(fill='x', pady=4)
            self._entry('device_id_confirmation', 'ID конфигурации из комплекта (введите для подтверждения):')
            ttk.Checkbutton(self.body, text='Подтверждаю просмотр всех диапазонов и стирание существующего содержимого Flash.',
                            variable=self.erase_confirm_var).pack(anchor='w', pady=3)
            ttk.Checkbutton(self.body, text='Отдельно подтверждаю показанные изменения аппаратной защиты.',
                            variable=self.protection_confirm_var).pack(anchor='w', pady=3)
            self._entry('bundle_password_confirm', 'Повторно введите пароль комплекта перед установкой:', '*')
            self.install_button = ttk.Button(self.body, text='Установить на выбранное устройство',
                                             command=self._install, state='disabled')
            self.install_button.pack(anchor='w', pady=6)
            self.apply_to_panel_button = ttk.Button(self.body, text='Применить профиль / CA / pin в существующую панель',
                command=self._apply_to_panel, state='disabled')
            self.apply_to_panel_button.pack(anchor='w', pady=4)

        self.app.install_shortcuts(self)
        if self.page == 5:
            if not self._hardware_traces_installed:
                for name in ('target', 'endpoint_address', 'part_marking', 'device_id_confirmation', 'bundle_password_confirm', 'destination'):
                    self._values[name].trace_add('write', lambda *_args, field=name: self._hardware_input_changed(field))
                self.erase_confirm_var.trace_add('write', lambda *_args: self._update_hardware_buttons())
                self.protection_confirm_var.trace_add('write', lambda *_args: self._update_hardware_buttons())
                self.protocol_var.trace_add('write', lambda *_args: self._hardware_input_changed('protocol'))
                self._hardware_traces_installed = True
            self._update_hardware_buttons()

    def _select_identity(self):
        path = filedialog.askdirectory(parent=self, title='Папка ключа владельца')
        if path: self.identity_dir.set(path)

    def _new_config_id(self):
        self._values['device_id'].set(secrets.token_hex(32))
        self._set_status('Создан новый ID конфигурации. Сохраните его для повторной подготовки; это не аппаратный UID.')

    def _create_identity(self):
        path = filedialog.askdirectory(parent=self, title='Новая папка ключа владельца')
        if not path: return
        password = getattr(self, 'owner_password', None)
        if len(self._get('owner_password')) < 12 or self._get('owner_password') != self._get('owner_password_confirm'):
            self._set_status('Сначала введите совпадающий пароль владельца длиной от 12 символов.')
            return
        secret = [self._get('owner_password')]
        self._active_owner_password = secret
        self._local_cancel_event = threading.Event()
        def work(token):
            try: result = generate_identity(path, secret[0]); self._queue.put((token, ('identity', (path, result)), None))
            except Exception: self._queue.put((token, None, 'Не удалось создать ключ владельца.'))
            finally:
                secret[0] = None
                self._active_owner_password = None
                self._local_cancel_event = None
        self._start_worker('Создание ключа владельца…', work)

    def _choose_destination(self):
        path = filedialog.asksaveasfilename(parent=self, title='Задайте новое имя каталога комплекта',
            initialfile='FLP2-provisioning', filetypes=[('Путь комплекта', '*')])
        if path: self._values['destination'].set(path)

    def back(self):
        if not self._busy and self.page > 0:
            self.page -= 1; self._show_page()

    def next(self):
        if self._busy: return
        if not self._context_ok(): return
        if self.page == 0:
            if not self._supported_layouts(): self._set_status('Для этой модели/геометрии поддерживаемой разметки нет.'); return
            self.page += 1
        elif self.page == 1:
            if not self.identity_dir.get() or len(self._get('owner_password')) < 12 or self._get('owner_password') != self._get('owner_password_confirm'):
                self._set_status('Выберите пару владельца и введите совпадающий пароль длиной от 12 символов.'); return
            self.page += 1
        elif self.page == 2:
            self.page += 1
        elif self.page == 3:
            self._prepare(); return
        elif self.page == 4:
            self.page += 1
        else:
            self.cancel(); return
        self._show_page()

    def _request(self):
        req = {'fqbn': self.fqbn, 'profile': copy.deepcopy(self.profile), 'architecture': self.architecture,
               'mcu': self.mcu, 'layout_id': self._get('layout'), 'owner_identity_dir': self.identity_dir.get(),
               'owner_password': self._get('owner_password'), 'wifi_ssid': self._get('ssid'),
               'wifi_password': self._get('wifi_password')}
        if self.architecture == 'esp32':
            req.update(device_mac=self._get('mac').strip(), user_slot=int(self._get('slot')))
        else: req['device_id'] = self._get('device_id').strip()
        return req

    def _prepare(self):
        destination = self._get('destination').strip()
        if not destination or len(self._get('bundle_password')) < 12 or self._get('bundle_password') != self._get('bundle_password_confirm'):
            self._set_status('Выберите каталог и задайте отдельный пароль комплекта длиной от 12 символов.'); return
        if Path(destination).exists():
            self._set_status('Путь назначения уже существует. Укажите новый каталог, чтобы сохранить предыдущий комплект.'); return
        request = self._request()
        bundle_password = [self._get('bundle_password')]
        self._active_request = request
        self._active_bundle_password = bundle_password
        self._local_cancel_event = threading.Event()
        local_cancel_event = self._local_cancel_event
        self._wipe_secrets()
        def work(token):
            try:
                plan = validate_provisioning_request(request)
                self._queue.put((token, ('validated', plan), None))
                if local_cancel_event.is_set():
                    self._queue.put((token, ('canceled', None), None)); return
                report = prepare_provisioning_bundle(destination, request, bundle_password[0])
                self._queue.put((token, ('prepared', report), None))
            except Exception as exc:
                self._queue.put((token, None, getattr(exc, 'message', 'Комплект отклонён локальной проверкой.')))
            finally:
                request['owner_password'] = None; request['wifi_password'] = None
                bundle_password[0] = None
                self._active_request = None
                self._active_bundle_password = None
                self._local_cancel_event = None
        self._start_worker('Проверка assets и создание зашифрованного комплекта…', work)

    def _start_worker(self, message, worker):
        if self._busy:
            return
        self._busy = True; self._token += 1; self._set_status(message)
        token = self._token
        # Workers capture their generation explicitly, so cancellation ignores late results.
        original = worker
        def guarded():
            try: original(token)
            except Exception: self._queue.put((token, None, 'Локальная операция отклонена.'))
        threading.Thread(target=guarded, name='FLP2 local provisioning', daemon=True).start()
        self._poll = self.after(80, self._poll_worker)

    def _poll_worker(self):
        self._poll = None
        if self._cancelled or not self.winfo_exists(): return
        try: token, value, error = self._queue.get_nowait()
        except queue.Empty:
            self._poll = self.after(80, self._poll_worker); return
        if token != self._token:
            if self._cancel_requested:
                terminal = error is not None or not (isinstance(value, tuple) and value[0] == 'validated')
                if terminal:
                    self._cancel_requested = False; self._busy = False
                    self._set_status('Отменено. Локальная операция завершилась; полностью созданный выходной файл мог сохраниться в указанном каталоге. Проверьте каталог перед повтором.')
                    self.cancel_button.configure(text='Закрыть', state='normal')
                    self.next_button.configure(state='disabled')
                    return
            self._poll = self.after(80, self._poll_worker); return
        if not self._context_ok():
            if self._install_in_progress:
                if self._install_cancel_event is not None: self._install_cancel_event.set()
                self._set_status('Контекст платы изменился. Запрошена остановка после проверки текущего этапа; ожидается ответ адаптера.')
            elif self._busy:
                self._cancel_requested = True; self._token += 1
                if self._local_cancel_event is not None: self._local_cancel_event.set()
                terminal = error is not None or not (isinstance(value, tuple) and value[0] == 'validated')
                if terminal:
                    self._cancel_requested = False; self._busy = False
                    self._set_status('Контекст изменился; локальная операция завершилась. Выходной файл мог сохраниться в выбранном каталоге; проверьте его перед повтором.')
                    self.cancel_button.configure(text='Закрыть', state='normal'); self.next_button.configure(state='disabled')
                else:
                    self._set_status('Контекст платы изменился. Локальная операция отменяется; ожидается завершение worker.')
                    self._poll = self.after(80, self._poll_worker)
                return
            else:
                self._validated = None; self._handoff = None; return
        if error:
            self._busy = False
            was_installing = self._install_in_progress
            if self._install_in_progress:
                self._install_in_progress = False
                self.cancel_button.configure(text='Закрыть')
                self.install_button.configure(state='disabled')
            message = str(error)
            if was_installing and ('неопредел' in message.casefold() or 'unknown' in message.casefold()):
                message = 'Неизвестный результат аппаратного этапа. Повтор запрещён; сначала вручную оцените состояние выбранной платы.'
            self._set_status(message)
            if self.page == 5:
                self._update_hardware_buttons()
            return
        kind, payload = value
        if kind == 'identity':
            self.identity_dir.set(payload[0]); self._set_status('Пара владельца создана в выбранной папке.')
            self._busy = False; return
        if kind == 'validated':
            self._validated = payload; self._set_status('Проверка прошла; комплект ещё создаётся.')
            self._poll = self.after(80, self._poll_worker); return
        if kind == 'install_plan':
            handoff, plan_data = payload
            plan_data = plan_data.to_dict() if hasattr(plan_data, 'to_dict') else plan_data
            lines = ['План: %s' % plan_data.get('schema', 'неизвестен'),
                     'Точное FQBN: %s' % plan_data.get('target', ''),
                     'SHA-256 плана: %s' % plan_data.get('plan_sha256', ''), 'Шаги и затрагиваемые диапазоны:']
            for step in plan_data.get('steps', []):
                lines.append('• %s' % self._step_label(step.get('id')))
                for segment in self._segments(step):
                    address = segment.get('address')
                    size = segment.get('size', segment.get('maximum'))
                    if isinstance(address, int) and isinstance(size, int):
                        role = _INSTALL_ROLE_LABELS.get(segment.get('role'), 'диапазон')
                        lines.append('  %s: 0x%X + 0x%X байт' % (role, address, size))
                effect = step.get('effect')
                if effect: lines.append('  Последствие: ' + self._step_effect_label(step))
                values = step.get('values')
                if isinstance(values, dict): lines.append('  Точные параметры защиты: ' + self._values_label(values))
                verify = step.get('verify')
                if isinstance(verify, list):
                    lines.extend('  Проверка: ' + self._verify_label(item) for item in verify)
            lines.extend(['Текущая прошивка будет удалена. Пользовательское приложение нужно отдельно собрать и подписать под новую разметку.',
                          'Probe и установка доступны только отдельными кнопками, с выбранным вручную endpoint и свежей проверкой адаптера.'])
            blockers = plan_data.get('blockers') or []
            if blockers: lines.extend(['Блокирующие причины:'] + ['• ' + str(item) for item in blockers])
            warnings = plan_data.get('warnings') or []
            if warnings: lines.extend(['Предупреждения:'] + ['• ' + str(item) for item in warnings])
            if self.architecture == 'esp32':
                lines.append('eFuse — одноразовые необратимые биты. Перед их записью подтвердите ROM download/recovery ограничения по этому профилю; при несовпадении остановитесь до записи eFuse.')
            self.install_review.configure(state='normal'); self.install_review.delete('1.0', 'end')
            self.install_review.insert('1.0', '\n'.join(lines)); self.install_review.configure(state='disabled')
            self._handoff = handoff if isinstance(handoff, dict) else None
            self._validated = {'install_plan': plan_data}
            handoff_ready = bool(self._handoff and self._handoff.get('recovery_profile') and
                self._handoff.get('owner_identity_dir') and self._handoff.get('device_ca_path') and
                self._handoff.get('server_cert_sha256') and self._handoff.get('owner_cert_sha256'))
            self.apply_to_panel_button.configure(state='normal' if handoff_ready else 'disabled')
            profile = (handoff or {}).get('recovery_profile') if isinstance(handoff, dict) else {}
            profile = profile if isinstance(profile, dict) else {}
            self._target_expected = (profile.get('mcu'), profile.get('physical_flash_size'))
            self._profile_device_id = profile.get('device_id')
            self._busy = False
            self._update_hardware_buttons()
            self._set_status('План построен локально. Установка и проверка устройства не выполнялись.')
            return
        if kind == 'target_probe':
            self._target_probe = payload
            expected_mcu, expected_flash = self._target_expected or (None, None)
            expected_endpoint = {'protocol': self.protocol_var.get(), 'address': self._get('endpoint_address').strip()}
            if self.architecture == 'stm32': expected_endpoint['part_marking'] = self._get('part_marking').strip()
            exact = (payload.get('mcu') == expected_mcu and payload.get('flash_size') == expected_flash and
                     isinstance(payload.get('hardware_id'), str) and bool(payload.get('hardware_id')) and
                     payload.get('selected_endpoint') == expected_endpoint and
                     payload.get('status') == 'observed_read_only' and payload.get('production_ready') is False)
            unavailable = translate_ui_text('не сообщена')
            summary = [
                translate_ui_text('Hardware ID: %s', payload.get('hardware_id', translate_ui_text('не прочитан'))),
                translate_ui_text('MCU: %s (ожидается %s)', payload.get('mcu'), expected_mcu),
                translate_ui_text('Flash: %s (ожидается %s)', payload.get('flash_size'), expected_flash),
                translate_ui_text('Ревизия: %s', payload.get('revision', unavailable)),
                translate_ui_text('Аппаратная защита: %s', payload.get('protection', unavailable)),
            ]
            outcome = '\nНазначение совпало.' if exact else '\nНесовпадение: установка заблокирована.'
            self.target_report.set('\n'.join(summary) + translate_ui_text(outcome))
            self._busy = False
            self._update_hardware_buttons()
            self._set_status('Read-only проверка завершена; запись не выполнялась.')
            return
        if kind == 'install_progress':
            label = self._step_label(payload.get('step_id')) if isinstance(payload, dict) and payload.get('step_id') else (payload.get('event') or 'этап' if isinstance(payload, dict) else str(payload))
            self._set_status('Установка: %s', translate_ui_text(label))
            self._poll = self.after(80, self._poll_worker); return
        if kind == 'install_result':
            self._install_in_progress = False
            self._busy = False
            result = payload if isinstance(payload, dict) else {}
            status = result.get('status')
            if status == 'pending_recovery_validation' and result.get('terminal_policy') in ('unconfirmed', 'unknown'):
                status_label = 'Финальная защита ROM не подтверждена; установка не считается завершённой. Не повторять. Нужна ручная проверка recovery.'
            else:
                status_label = 'этапы записи выполнены; ожидается отдельная проверка recovery' if status == 'pending_recovery_validation' else (status or 'операция завершилась без подтверждённого статуса')
            self._set_status('Результат: %s. Готовность не выставлена.', translate_ui_text(status_label))
            self.install_button.configure(state='disabled')
            self.cancel_button.configure(text='Закрыть')
            self.next_button.configure(state='disabled')
            return
        self._busy = False; self._validated = self._validated or {}
        self._validated['report'] = payload
        self.page = 4; self._show_page()
        self.review.configure(state='normal'); self.review.delete('1.0', 'end')
        self.review.insert('1.0', self._human_report(payload, self._get('destination')))
        self.review.configure(state='disabled')
        destination = Path(self._get('destination'))
        self._values['destination'].set(str(destination / 'bundle.flpprov'))
        self._set_status('Подготовлено только локально. Подключение к устройству не выполнялось.')

    @staticmethod
    def _human_report(report, destination=None):
        if not isinstance(report, dict):
            return 'Локальный комплект подготовлен. Устройство не опрашивалось.'
        profile = report.get('profile') if isinstance(report.get('profile'), dict) else {}
        lines = ['Локальный комплект подготовлен.', 'Текущая прошивка будет удалена при установке recovery.',
                 'Пользовательское приложение потребуется отдельно собрать и подписать под новую разметку.',
                 'Аппаратная защита не подтверждена; комплект не установлен.']
        bundle_path = str(Path(destination) / 'bundle.flpprov') if destination else ''
        for value, label in ((destination, 'Каталог комплекта'), (bundle_path, 'Зашифрованный комплект'),
            (profile.get('recovery_layout_id', report.get('profile_id')), 'Разметка'),
            (profile.get('fqbn'), 'FQBN'), (profile.get('mcu'), 'Модель'),
            (profile.get('physical_flash_size'), 'Физическая Flash, байт'),
            (profile.get('device_id', report.get('device_id')), 'ID конфигурации'),
            (report.get('service_ca_sha256', report.get('device_ca_sha256')), 'SHA-256 CA сервиса'),
            (report.get('service_certificate_sha256'), 'Pin TLS-сертификата сервиса'),
            (report.get('owner_certificate_sha256', report.get('owner_cert_sha256')), 'Pin сертификата владельца')):
            if isinstance(value, (str, int)) and value: lines.append('%s: %s' % (label, value))
        blockers = report.get('blocking_reasons', report.get('blockers'))
        if isinstance(blockers, list) and blockers:
            lines.append('Блокирующие причины:'); lines.extend('• ' + str(item) for item in blockers)
        return '\n'.join(lines)

    @staticmethod
    def _segments(step):
        found = []
        for name in ('range', 'segment'):
            value = step.get(name)
            if isinstance(value, dict): found.append(value)
        for name in ('segments',):
            value = step.get(name)
            if isinstance(value, list): found.extend(item for item in value if isinstance(item, dict))
        return found

    def _step_label(self, step_id):
        if step_id == 'terminal-rom-download-policy':
            if self.mcu == 'esp32':
                return 'Финальное отключение UART ROM download (UART_DOWNLOAD_DIS=1, eFuse; необратимо)'
            if self.mcu == 'esp32c3':
                return 'Финальное включение Secure Download для ROM UART (ENABLE_SECURITY_DOWNLOAD=1, eFuse; необратимо)'
            return 'Финальная политика ROM download/eFuse (необратимо)'
        return _INSTALL_STEP_LABELS.get(step_id, 'Этап проверки/установки')

    def _step_effect_label(self, step):
        if step.get('id') == 'terminal-rom-download-policy':
            if self.mcu == 'esp32':
                return 'Необратимо отключает UART ROM download на ESP32; дальнейшее восстановление возможно только проверенным заводским путём.'
            if self.mcu == 'esp32c3':
                return 'Необратимо переводит ESP32-C3 ROM UART в защищённый режим Secure Download с ограниченным набором команд; аутентификацию владельца выполняет только trusted recovery.'
        return str(step.get('effect'))

    @staticmethod
    def _values_label(values):
        if 'efuse' in values:
            return 'eFuse %s=%s' % (values.get('efuse'), values.get('value'))
        return ', '.join('%s=%s' % item for item in values.items())

    @staticmethod
    def _verify_label(item):
        mapping = {
            'STM32F407 device id 0x413': 'STM32F407: Device ID 0x413 и маркировка корпуса',
            'exact 512KiB or 1MiB flash density': 'Точный физический объём Flash: 512 КиБ или 1 МиБ',
            'RDP0 before initial provisioning': 'RDP0 до начальной подготовки',
            'WRP0 sectors 0/1/4/5 currently not blocking the planned writes': 'WRP0: сектора 0/1/4/5 допускают показанную запись',
            'all 4MiB read as 0xFF': 'Весь диапазон 4 МиБ читается как 0xFF',
            'entire physical Flash reads 0xFF': 'Вся физическая Flash читается как 0xFF',
            'readback each segment': 'Чтение назад каждого записанного диапазона',
            'S1 FLPCFG1 CRC and target ID': 'FLPCFG1: CRC и ID платы',
            'RDP level 1': 'RDP level 1',
            'WRP0 protects exactly sectors 0,1,4,5': 'WRP0 защищает только сектора 0, 1, 4 и 5',
            'no other option byte changed': 'Другие option bytes не меняются',
            'key slot programmed and read-protected': 'Ключ записан в eFuse и закрыт от чтения',
            'counter remains at reviewed initial value': 'Счётчик Flash Encryption совпадает с проверенным начальным значением',
            'digest matches bundle RSA3072 key': 'Digest совпадает с RSA-3072 ключом комплекта',
            'unused key slots revoked and required digest readable': 'Неиспользуемые слоты закрыты; нужный digest доступен для проверки',
            'SBv2 enabled': 'Secure Boot v2 включён',
            'ROM recovery mode remains available per reviewed profile': 'ROM recovery остаётся доступен согласно проверенному профилю',
            'release-mode counter and crypt config exact': 'Счётчик и параметры шифрования соответствуют режиму Release',
            'required write protection enabled': 'Требуемая защита записи включена',
            'approved read/write protection bits only': 'Включены только проверенные биты защиты чтения/записи',
            'recovery path retained': 'Путь recovery сохранён',
            'chip-specific ROM download policy readback when supported; otherwise explicit unconfirmed status': 'Проверка model-specific ROM download policy; если readback недоступен, результат явно остаётся неподтверждённым',
        }
        return mapping.get(item, str(item))

    def _choose_bundle(self):
        path = filedialog.askopenfilename(parent=self, title='Открыть зашифрованный комплект',
            filetypes=[('Комплект FLP2', '*.flpprov'), ('Все файлы', '*.*')])
        if path: self._values['destination'].set(path)

    def _build_install_plan(self):
        if self._busy or not self._context_ok(): return
        bundle_path = Path(self._get('destination').strip())
        target = self._get('target').strip()
        password = [self._get('bundle_password')]
        selected_identity_dir = self.identity_dir.get()
        if not bundle_path.is_file() or not target or len(password[0]) < 12:
            self._set_status('Выберите существующий комплект, введите точное назначение и пароль.'); return
        self._active_bundle_password = password
        self._values['bundle_password'].set('')
        def work(token):
            try:
                bundle = open_provisioning_bundle(str(bundle_path), password[0])
                plan = inspect_install_bundle(bundle, target, str(bundle_path.parent / 'firmware-assets'))
                verified = bundle.get('verified_identity') if isinstance(bundle, dict) else {}
                verified = verified if isinstance(verified, dict) else {}
                profile = verified.get('profile')
                bundle_root = bundle_path.parent.resolve(strict=True)
                ca_path = bundle_root / 'device-ca.pem'
                handoff = {'recovery_profile': profile,
                           'owner_identity_dir': selected_identity_dir,
                           'device_ca_path': str(ca_path), 'bundle_root': str(bundle_root),
                           'server_cert_sha256': verified.get('service_certificate_sha256'),
                           'owner_cert_sha256': verified.get('owner_certificate_sha256'),
                           'fqbn': profile.get('fqbn') if isinstance(profile, dict) else None}
                bundle.clear()
                self._queue.put((token, ('install_plan', (handoff, plan)), None))
            except Exception as exc:
                self._queue.put((token, None, getattr(exc, 'message', 'Комплект или план отклонён проверкой.')))
            finally:
                password[0] = None
                self._active_bundle_password = None
        self._start_worker('Аутентификация комплекта и построение локального плана…', work)

    def _supported_transports(self):
        try:
            import owner_provisioning_install as installer
            return tuple(installer.get_supported_transports())
        except Exception:
            return ()

    def _update_hardware_buttons(self):
        transports = self._supported_transports()
        protocol = self.protocol_var.get()
        supported = protocol in transports
        address_ok = bool(self._get('endpoint_address').strip())
        plan = (self._validated or {}).get('install_plan') or {}
        can_probe = bool(self._target_expected and supported and address_ok and not self._install_attempted and
                         (self.architecture != 'stm32' or bool(self._get('part_marking').strip())))
        self.probe_button.configure(state='normal' if can_probe and not self._busy else 'disabled')
        probe = self._target_probe or {}
        current_endpoint = {'protocol': protocol, 'address': self._get('endpoint_address').strip()}
        if self.architecture == 'stm32': current_endpoint['part_marking'] = self._get('part_marking').strip()
        matches = (probe.get('mcu'), probe.get('flash_size')) == self._target_expected and bool(probe.get('hardware_id')) and probe.get('selected_endpoint') == current_endpoint
        can_install = bool(matches and not plan.get('blockers') and supported and not self._install_attempted and
                            self._get('target').strip() == self.fqbn and
                            (self.architecture != 'stm32' or bool(self._get('part_marking').strip())) and
                            self._get('device_id_confirmation').strip() == self._profile_device_id and
                            len(self._get('bundle_password_confirm')) >= 12 and self.erase_confirm_var.get() and
                            self.protection_confirm_var.get())
        self.install_button.configure(state='normal' if can_install and not self._busy else 'disabled')
        if self._target_expected and not supported:
            self.target_report.set(translate_ui_text(
                'Установка заблокирована: адаптер %s не поддерживается в этой сборке.', protocol))

    def _hardware_input_changed(self, name):
        if name in ('endpoint_address', 'part_marking', 'protocol', 'destination'):
            self._target_probe = None
            if name == 'destination':
                self._validated = None
                self._handoff = None
                self._target_expected = None
                self._profile_device_id = None
            self.target_report.set(translate_ui_text(
                'Назначение или комплект изменён; постройте план/проведите read-only проверку заново.'))
        self._update_hardware_buttons()

    def _probe_target(self):
        if self._busy or not self._context_ok(): return
        protocol = self.protocol_var.get()
        endpoint = {'protocol': protocol, 'address': self._get('endpoint_address').strip()}
        if self.architecture == 'stm32': endpoint['part_marking'] = self._get('part_marking').strip()
        expected_mcu, expected_flash = self._target_expected or (None, None)
        if protocol not in self._supported_transports():
            self._set_status('Для выбранного транспорта нет поддерживаемого адаптера.'); return
        if not endpoint['address'] or not expected_mcu or type(expected_flash) is not int:
            self._set_status('Укажите точный порт/серийный номер и сначала проверьте комплект.'); return
        self._target_probe = None
        self._update_hardware_buttons()
        def work(token):
            try:
                from owner_provisioning_install import probe_provisioning_target
                report = probe_provisioning_target(endpoint, expected_mcu, expected_flash)
                self._queue.put((token, ('target_probe', report), None))
            except Exception as exc:
                self._queue.put((token, None, getattr(exc, 'message', 'Проверка назначения отклонена адаптером.')))
        self._start_worker('Read-only проверка явно выбранного назначения…', work)

    def _install(self):
        if self._busy or not self._context_ok(): return
        plan = (self._validated or {}).get('install_plan') or {}
        endpoint = {'protocol': self.protocol_var.get(), 'address': self._get('endpoint_address').strip()}
        if self.architecture == 'stm32': endpoint['part_marking'] = self._get('part_marking').strip()
        if self.install_button.instate(['disabled']) or not self._target_probe:
            self._set_status('Сначала выберите и read-only проверьте точное назначение.'); return
        if self._get('target').strip() != self.fqbn or self._get('device_id_confirmation').strip() != self._profile_device_id:
            self._set_status('Для установки введите точный FQBN и ID конфигурации из комплекта.'); return
        if not self.erase_confirm_var.get() or not self.protection_confirm_var.get():
            self._set_status('Требуется отдельное подтверждение стирания и каждого изменения аппаратной защиты.'); return
        if len(self._get('bundle_password_confirm')) < 12:
            self._set_status('Повторно введите пароль комплекта перед установкой.'); return
        plan = (self._validated or {}).get('install_plan') or {}
        reviewed = 'FQBN: %s\nEndpoint: %s / %s\nHardware ID: %s\nID конфигурации: %s\n\n' % (
            self.fqbn, endpoint['protocol'], endpoint['address'], self._target_probe.get('hardware_id'), self._profile_device_id)
        reviewed += 'Просмотренные диапазоны и защитные параметры:\n'
        for step in plan.get('steps', []):
            reviewed += '• %s\n' % self._step_label(step.get('id'))
            for segment in self._segments(step):
                address = segment.get('address')
                size = segment.get('size', segment.get('maximum'))
                if isinstance(address, int) and isinstance(size, int):
                    role = _INSTALL_ROLE_LABELS.get(segment.get('role'), 'диапазон')
                    reviewed += '  %s: 0x%X + 0x%X байт\n' % (role, address, size)
            if isinstance(step.get('values'), dict):
                reviewed += '  Точные параметры защиты: %s\n' % self._values_label(step['values'])
            if step.get('effect'):
                reviewed += '  Последствие: %s\n' % self._step_effect_label(step)
            if isinstance(step.get('verify'), list):
                reviewed += ''.join('  Проверка: %s\n' % self._verify_label(item) for item in step['verify'])
        reviewed += '\nБудет удалено всё содержимое Flash. Текущая прошивка будет удалена; пользовательское приложение потребуется отдельно собрать и подписать. Продолжить?'
        if not messagebox.askyesno('Подтверждение установки', reviewed, parent=self, icon='warning'):
            return
        self._install_attempted = True
        self._install_cancel_event = threading.Event()
        bundle_path = Path(self._get('destination').strip())
        password = [self._get('bundle_password_confirm')]
        device_id_confirmation = self._get('device_id_confirmation').strip()
        erase_confirmation = bool(self.erase_confirm_var.get())
        protection_confirmation = bool(self.protection_confirm_var.get())
        self._values['bundle_password_confirm'].set('')
        expected_hardware_id = self._target_probe.get('hardware_id')
        self._install_in_progress = True
        self.cancel_button.configure(text='Запросить остановку после текущего этапа')
        self.next_button.configure(state='disabled')
        def work(token):
            try:
                from owner_provisioning_install import install_provisioning_bundle
                def emit(event): self._queue.put((token, ('install_progress', event), None))
                result = install_provisioning_bundle(
                    str(bundle_path), password[0], self.fqbn, endpoint, expected_hardware_id,
                    device_id_confirmation=device_id_confirmation,
                    erase_confirmation=erase_confirmation,
                    protection_confirmation=protection_confirmation,
                    cancel_event=self._install_cancel_event, emit=emit)
                self._queue.put((token, ('install_result', result), None))
            except Exception as exc:
                self._queue.put((token, None, getattr(exc, 'message', 'Установка завершилась с ошибкой; не повторяйте её без повторной оценки состояния.')))
            finally: password[0] = None
        self._start_worker('Установка началась; отмена остановит процесс только после проверки текущего этапа.', work)

    def _context_ok(self):
        if (not self.context_guard() or self.manager.fqbn != self.fqbn or self.app.config_data.get('fqbn') != self.fqbn or
                self.manager.profile != self.profile):
            self._set_status('Контекст платы или необязательный режим защиты изменился. Мастер сброшен; откройте его заново.')
            self._wipe_secrets(); self._validated = None
            return False
        return True

    def _apply_to_panel(self):
        if self._handoff and self.on_apply: self.on_apply(self._handoff)

    def _wipe_secrets(self):
        for name in ('owner_password', 'owner_password_confirm', 'wifi_password', 'bundle_password', 'bundle_password_confirm'):
            self._values[name].set('')

    def _get(self, name):
        return self._values[name].get()

    def cancel(self):
        if self._install_in_progress:
            if self._install_cancel_event is not None: self._install_cancel_event.set()
            self._set_status('Запрошена остановка после проверки текущего этапа. Окно останется открытым до безопасного ответа адаптера; неопределённый результат не будет повторён.')
            self.cancel_button.configure(state='disabled')
            return
        if self._busy:
            self._cancel_requested = True; self._token += 1; self._wipe_secrets(); self._validated = None
            if self._active_request is not None:
                for field in ('owner_password', 'wifi_password'): self._active_request[field] = None
            if self._active_bundle_password is not None: self._active_bundle_password[0] = None
            if self._active_owner_password is not None: self._active_owner_password[0] = None
            self._set_status('Отмена запрошена. Ожидание локального worker; окно останется открытым до завершения или отказа операции.')
            self.cancel_button.configure(text='Ожидание…', state='disabled')
            self.back_button.configure(state='disabled'); self.next_button.configure(state='disabled')
            return
        self._cancelled = True; self._token += 1; self._wipe_secrets(); self._validated = None
        if self._active_request is not None:
            for field in ('owner_password', 'wifi_password'):
                self._active_request[field] = None
        if self._active_bundle_password is not None:
            self._active_bundle_password[0] = None
        if self._active_owner_password is not None:
            self._active_owner_password[0] = None
        if self._poll:
            try: self.after_cancel(self._poll)
            except tk.TclError: pass
        try: self.grab_release()
        except tk.TclError: pass
        self.destroy()
