"""Board profile viewer and explicit hardware identity probe."""
import tkinter as tk
from tkinter import messagebox, ttk
import queue

from editor_theme import (SURFACE, BORDER, BG, FG, ERROR, SUCCESS, FONT_UI, FONT_SMALL, FONT_HEADING,
                          dialog_header, dialog_footer, dialog_body, center_dialog)
from localization import translate_text
from board_comparison import compare_board


def _tr(text, language):
    return translate_text(text, language)


def board_info_rows(fqbn, details, language='ru'):
    """Build readable rows from the active FQBN and optional installed metadata."""
    parts = fqbn.strip().split(':', 3) if isinstance(fqbn, str) else []
    base = ':'.join(parts[:3]) if len(parts) >= 3 else (fqbn or '')
    active = {}
    if len(parts) == 4:
        for item in parts[3].split(','):
            key, sep, value = item.partition('=')
            if sep and key:
                active[key] = value
    options = {item.get('option'): item for item in (details or {}).get('config_options', [])
               if isinstance(item, dict) and item.get('option')}
    rows = [(_tr('Название', language), (details or {}).get('name') or _tr('Недоступно', language)),
            (_tr('Платформа', language), (details or {}).get('platform') or ':'.join(parts[:2]) or _tr('Недоступно', language)),
            ('FQBN', fqbn or _tr('Не выбрана', language)),
            (_tr('Версия пакета', language), (details or {}).get('version') or _tr('Недоступно', language))]
    if (details or {}).get('id'):
        rows.append((_tr('ID', language), details['id']))
    seen = set()
    for key, item in options.items():
        choice = next((v for v in item.get('values', []) if v.get('value') == active.get(key)), None)
        if choice is None:
            choice = next((v for v in item.get('values', []) if v.get('selected')),
                          (item.get('values') or [{}])[0])
        value = active.get(key, choice.get('value', ''))
        rows.append((item.get('option_label') or key,
                     choice.get('value_label') or value))
        seen.add(key)
    for key, value in active.items():
        if key not in seen:
            rows.append((key, value))
    for key, title in (('mcu', 'MCU'), ('flash_size', 'Flash'), ('ram_size', 'RAM')):
        value = (details or {}).get(key)
        if value:
            rows.append((_tr(title, language), str(value)))
    return rows


class BoardInfoDialog(tk.Toplevel):
    def __init__(self, parent, fqbn, language='ru', profile=None,
                 devices=None, on_probe=None, device_loader=None):
        super().__init__(parent)
        self.parent, self.language, self.fqbn = parent, language, fqbn or ''
        self.devices = list(devices or [])
        self.on_probe = on_probe
        self.device_loader = device_loader
        self._closed = False
        self._probe_active = False
        self._results = queue.Queue()
        self._poll_job = None
        self.title(_tr('Сведения о плате', language))
        self.configure(bg=SURFACE)
        self.transient(parent)
        self.resizable(False, False)
        dialog_header(self, _tr('Сведения о плате', language),
                      _tr('Считать идентификатор подключённого контроллера.', language))
        body = dialog_body(self)
        ttk.Label(body, text=_tr('Тип контроллера для опроса', language),
                  font=FONT_HEADING).pack(anchor='w', pady=(0, 5))
        self.mode_var = tk.StringVar(value=self._mode_label(self._mode_from_fqbn(self.fqbn)))
        self.mode_box = ttk.Combobox(body, textvariable=self.mode_var,
                                     values=('ESP', 'AVR', 'STM32',
                                             self._mode_label('SAM'),
                                             self._mode_label('RP2040'), self._mode_label('RP2350'),
                                             self._mode_label('usb')),
                                     state='readonly', width=22)
        self.mode_box.pack(anchor='w', pady=(0, 6))
        self.mode_box.bind('<<ComboboxSelected>>', lambda _event: self._mode_changed())
        ttk.Label(body, text=_tr('Устройство', language), font=FONT_SMALL).pack(anchor='w')
        values = [self._device_label(item) for item in self.devices if item.get('address')]
        self.device_labels = values
        self.device_by_label = {self._device_label(item): item for item in self.devices
                                if item.get('address')}
        self.device_var = tk.StringVar(value=values[0] if len(values) == 1 else '')
        self.device_box = ttk.Combobox(body, textvariable=self.device_var, values=values,
                                       state='readonly' if values else 'disabled', width=68)
        self.device_box.pack(fill='x', pady=(0, 6))
        self.device_box.bind('<<ComboboxSelected>>', lambda _event: self._selection_changed())
        self.status = tk.StringVar(value=_tr('Выберите устройство и нажмите «Считать с платы».', language))
        tk.Label(body, textvariable=self.status, bg=BG, fg=FG, font=FONT_SMALL,
                 justify='left', anchor='w', wraplength=690).pack(fill='x', pady=(0, 6))
        ttk.Label(body, text=_tr('Результат опроса', language),
                  font=FONT_HEADING).pack(anchor='w', pady=(0, 5))
        self.comparison_status = tk.StringVar(value=_tr('Сравнение не выполнено.', language))
        self.comparison_label = tk.Label(body, textvariable=self.comparison_status,
                 bg=BG, fg=FG, font=FONT_HEADING, justify='left', anchor='w',
                 wraplength=690, padx=9, pady=7)
        self.comparison_label.pack(fill='x', pady=(0, 5))
        output_frame = tk.Frame(body, bg=BG)
        output_frame.pack(fill='both', expand=True)
        self.mcu_text = tk.Text(output_frame, width=72, height=9, wrap='word', relief='flat',
                                bg=BG, fg=FG, insertbackground=FG,
                                highlightthickness=1, highlightbackground=BORDER,
                                padx=10, pady=8, font=FONT_UI, state='disabled')
        scrollbar = ttk.Scrollbar(output_frame, orient='vertical', command=self.mcu_text.yview)
        self.mcu_text.configure(yscrollcommand=scrollbar.set)
        self.mcu_text.pack(side='left', fill='both', expand=True)
        scrollbar.pack(side='right', fill='y')
        self.profile_open = tk.BooleanVar(value=False)
        ttk.Checkbutton(body, text=_tr('Показать профиль проекта для сравнения', language),
                        variable=self.profile_open, command=self._toggle_profile).pack(anchor='w', pady=(10, 4))
        self.profile_frame = tk.Frame(body, bg=BG)
        self.profile_text = tk.Text(self.profile_frame, width=72, height=7, wrap='word', relief='flat',
                                    highlightthickness=1, highlightbackground=BORDER,
                                    bg=BG, fg=FG, insertbackground=FG,
                                    padx=10, pady=8, font=FONT_UI, state='disabled')
        profile_scrollbar = ttk.Scrollbar(self.profile_frame, orient='vertical',
                                          command=self.profile_text.yview)
        self.profile_text.configure(yscrollcommand=profile_scrollbar.set)
        self.profile_text.pack(side='left', fill='both', expand=True)
        profile_scrollbar.pack(side='right', fill='y')
        self._mcu_base_height = 9
        self._profile_base_height = 7
        footer = dialog_footer(self)
        ttk.Button(footer, text=_tr('Копировать', language), command=self.copy).pack(side='left')
        self.refresh_button = ttk.Button(footer, text=_tr('Обновить', language),
                   command=lambda: self.load_devices(self.device_loader) if self.device_loader else None,
                   state='normal' if self.device_loader else 'disabled')
        self.refresh_button.pack(side='left', padx=(8, 0))
        self.read_button = ttk.Button(footer, text=_tr('Считать с платы', language),
                                      command=self.read_selected,
                                      state='normal' if len(self.devices) == 1 and on_probe
                                      and self._mode_code() != 'usb' else 'disabled')
        self.read_button.pack(side='left', padx=(8, 0))
        ttk.Button(footer, text=_tr('Закрыть', language), command=self.destroy).pack(side='right')
        self.protocol('WM_DELETE_WINDOW', self.destroy)
        self._serial = 0
        self._device_generation = 0
        self._profile_generation = 0
        self._profile = profile or {}
        self._last_probe_details = None
        self._mode_user_changed = False
        self._render_profile()
        self._set_mcu(_tr('Плата не опрашивалась.', language))
        self._toggle_profile()
        self._poll_job = self.after(80, self._poll_results)
        self.deiconify()
        self._fit_to_screen()
        self.grab_set()
        if self.device_loader and self._mode_code() not in ('RP2040', 'RP2350'):
            self.load_devices(self.device_loader)

    def _device_label(self, item):
        protocol = item.get('protocol', '')
        if protocol == 'rp_bootsel':
            return ' · '.join(value for value in
                ('BOOTSEL', item.get('bootsel_family', ''), item.get('address', '')) if value)
        if protocol == 'stm32_swd':
            return ' · '.join(value for value in
                ('ST-Link', 'SN ' + str(item.get('address', '')),
                 str(item.get('device', ''))) if value.strip())
        if protocol == 'stm32_dfu':
            return ' · '.join(value for value in
                ('DFU', 'SN ' + str(item.get('address', '')),
                 ('USB ' + str(item.get('port')) if item.get('port') else ''),
                 str(item.get('device', ''))) if value.strip())
        if protocol == 'stm32_uart':
            return ' · '.join(value for value in
                ('STM32 UART', str(item.get('address', '')),
                 str(item.get('description') or item.get('device', ''))) if value.strip())
        fields = [item.get('address', ''), item.get('description') or item.get('device') or item.get('device_type', '')]
        if item.get('vid') and item.get('pid'):
            fields.append('VID:PID %s:%s' % (item['vid'], item['pid']))
        if item.get('serial'):
            fields.append('SN ' + str(item['serial']))
        return ' · '.join(str(value) for value in fields if value)

    @staticmethod
    def _mode_from_fqbn(fqbn):
        parts = fqbn.split(':')
        architecture = parts[1].casefold() if len(parts) > 1 else ''
        return 'STM32' if architecture == 'stm32' else 'AVR' if architecture in (
            'avr', 'megaavr') else 'ESP' if architecture in ('esp32', 'esp8266') else \
            'SAM' if architecture == 'sam' else \
            'RP2040' if architecture == 'rp2040' else 'usb'

    def _mode_label(self, code):
        labels = {'usb': 'Только USB', 'SAM': 'SAM-BA / Arduino Due',
                  'RP2040': 'RP2040 BOOTSEL', 'RP2350': 'RP2350 BOOTSEL'}
        return _tr(labels.get(code, code), self.language)

    def _mode_code(self):
        for code in ('usb', 'SAM', 'RP2040', 'RP2350'):
            if self.mode_var.get() == self._mode_label(code):
                return code
        return self.mode_var.get()

    def _toggle_profile(self):
        if self.profile_open.get():
            self.profile_frame.pack(fill='x', expand=False, pady=(0, 4))
        else:
            self.profile_frame.pack_forget()
        self._fit_to_screen()

    def _fit_to_screen(self):
        """Keep the footer visible on short displays by shrinking text panes."""
        if self._closed or not self.winfo_exists():
            return
        limit = max(360, self.winfo_screenheight() - 100)
        profile_heights = (range(self._profile_base_height, 2, -1)
                           if self.profile_open.get() else (self._profile_base_height,))
        for profile_height in profile_heights:
            self.profile_text.configure(height=profile_height)
            for output_height in range(self._mcu_base_height, 3, -1):
                self.mcu_text.configure(height=output_height)
                self.update_idletasks()
                required = self.winfo_reqheight()
                width = self.winfo_reqwidth()
                if required <= limit:
                    center_dialog(self, self.parent, size=(width, required))
                    return
        self.update_idletasks()
        center_dialog(self, self.parent,
                      size=(self.winfo_reqwidth(), limit))

    def _mode_changed(self):
        self._mode_user_changed = True
        self._serial += 1
        self._last_probe_details = None
        self.comparison_status.set(_tr('Сравнение не выполнено.', self.language))
        self.device_var.set('')
        self._replace_devices([])
        if self.device_loader:
            self.load_devices(self.device_loader)

    def _render_profile(self):
        rows = board_info_rows(self.fqbn, self._profile, self.language)
        content = '\n'.join('%s: %s' % row for row in rows)
        self.profile_text.configure(state='normal')
        self.profile_text.delete('1.0', 'end')
        self.profile_text.insert('1.0', content)
        self.profile_text.configure(state='disabled')

    def _set_mcu(self, text):
        self.mcu_text.configure(state='normal')
        self.mcu_text.delete('1.0', 'end')
        self.mcu_text.insert('1.0', text)
        self.mcu_text.configure(state='disabled')

    def _selection_changed(self):
        self._serial += 1
        self._last_probe_details = None
        self.comparison_status.set(_tr('Сравнение не выполнено.', self.language))
        item = self.device_by_label.get(self.device_var.get())
        if item:
            self._set_mcu(self._adapter_lines(item) + '\n' +
                          _tr('Плата не опрашивалась.', self.language))
            self.status.set(_tr('Сведения об адаптере доступны; контроллер ещё не опрашивался.', self.language))
        else:
            self._set_mcu(_tr('Плата не опрашивалась.', self.language))
            self.status.set(_tr('Выберите устройство и нажмите «Считать с платы».', self.language))
        self.read_button.configure(state='normal' if item and self.on_probe
                                   and self._mode_code() != 'usb' else 'disabled')

    def load_devices(self, loader):
        if self._probe_active:
            self.status.set(_tr('Дождитесь завершения текущего чтения контроллера.', self.language))
            return
        self._serial += 1
        self._last_probe_details = None
        self.comparison_status.set(_tr('Сравнение не выполнено.', self.language))
        self._set_mcu(_tr('Плата не опрашивалась.', self.language))
        self.status.set(_tr('Обновляю список устройств…', self.language))
        self.read_button.configure(state='disabled')
        self.refresh_button.configure(state='disabled')
        self.device_box.configure(state='disabled')
        self.mode_box.configure(state='disabled')
        mode = self._mode_code()
        self._device_generation += 1
        generation = self._device_generation
        def worker():
            try:
                result, error = loader(mode), None
            except Exception as exc:
                result, error = None, str(exc)
            self._results.put(('devices', generation, result, error))
        import threading
        threading.Thread(target=worker, name='board-device-list', daemon=True).start()

    def load_profile(self, loader):
        self._profile_generation += 1
        generation = self._profile_generation
        def worker():
            try:
                result, error = loader(), None
            except Exception as exc:
                result, error = None, str(exc)
            self._results.put(('profile', generation, result, error))
        import threading
        threading.Thread(target=worker, name='board-profile', daemon=True).start()

    def _replace_devices(self, devices):
        self.devices = list(devices or [])
        errors = [str(item.get('error')) for item in self.devices if item.get('error')]
        self.device_by_label = {}
        labels = []
        for item in self.devices:
            if not item.get('address'):
                continue
            label = self._device_label(item)
            if label in self.device_by_label:
                label += ' · ' + str(len(labels) + 1)
            self.device_by_label[label] = item
            labels.append(label)
        self.device_labels = labels
        self.device_box.configure(values=labels, state='readonly' if labels else 'disabled')
        self.device_var.set(labels[0] if len(labels) == 1 else '')
        self.read_button.configure(state='normal' if len(labels) == 1 and self.on_probe
                                   and self._mode_code() != 'usb' else 'disabled')
        self.refresh_button.configure(state='normal' if self.device_loader else 'disabled')
        self.mode_box.configure(state='readonly')
        status = (_tr('Выберите устройство и нажмите «Считать с платы».', self.language)
                  if labels else _tr('Устройства не найдены. Нажмите «Обновить».', self.language))
        if errors:
            status += '\n' + '\n'.join(error[:240] for error in errors[:2])
        self.status.set(status)
        if len(labels) == 1:
            self._selection_changed()
        self._fit_to_screen()

    def _replace_profile(self, profile, error):
        if profile:
            self._profile = profile
            self._render_profile()
            self._fit_to_screen()
            if not self._mode_user_changed:
                props = profile.get('board_properties') or {}
                chip = str(props.get('build.chip') or profile.get('mcu') or '').casefold()
                target = 'RP2350' if chip.startswith('rp2350') else \
                         'RP2040' if chip == 'rp2040' else None
                if target and self._mode_code() in ('RP2040', 'RP2350') and self._mode_code() != target:
                    self.mode_var.set(self._mode_label(target))
                    self._replace_devices([])
        if error:
            self.status.set(_tr('Профиль недоступен:', self.language) + ' ' + str(error))
        if self._last_probe_details:
            self._update_comparison()

    def read_selected(self):
        selected = self.device_var.get()
        selected_mode = self._mode_code()
        item = self.device_by_label.get(selected)
        if not item or not self.on_probe or selected_mode == 'usb':
            return
        confirmation = ('BOSSA выполнит только --port=COMx --info для уже доступного SAM-BA. '
                        'Команда не использует 1200 бод, сброс, запись или стирание. '
                        'Само открытие COM может перезапустить некоторые платы; продолжать только если '
                        'Arduino Due уже находится в SAM-BA.') if selected_mode == 'SAM' else \
                       'Для чтения может потребоваться подключение, которое перезапустит контроллер. Продолжить?'
        if not messagebox.askyesno(_tr('Считать данные с платы', self.language),
                                   _tr(confirmation, self.language), parent=self):
            return
        key = tuple(item.get('_key', ()))
        if not key:
            from board_probe import device_key
            key = device_key(item)
        self._serial += 1
        serial = self._serial
        self._probe_active = True
        self._last_probe_details = None
        self.comparison_status.set(_tr('Сравнение не выполнено.', self.language))
        self.read_button.configure(state='disabled')
        self.refresh_button.configure(state='disabled')
        self.mode_box.configure(state='disabled')
        self.device_box.configure(state='disabled')
        self.status.set(_tr('Подключаюсь к выбранному устройству…', self.language))
        self._set_mcu('')
        def worker():
            try:
                details, error = self.on_probe(key, selected_mode), None
            except Exception as exc:
                details, error = None, str(exc)
            self._results.put(('probe', serial, details, error))
        import threading
        threading.Thread(target=worker, name='board-info', daemon=True).start()

    def _poll_results(self):
        if self._closed:
            return
        try:
            while True:
                item = self._results.get_nowait()
                if item[0] == 'probe':
                    self._finish_probe(item[1], item[2], item[3])
                elif item[0] == 'devices':
                    _kind, generation, devices, error = item
                    if not self._closed and generation == self._device_generation:
                        if error:
                            self._replace_devices([{'error': str(error)}])
                            self.status.set(_tr('Не удалось обновить список устройств:', self.language) + ' ' + str(error)[:300])
                        else:
                            self._replace_devices(devices)
                elif item[0] == 'profile':
                    _kind, generation, profile, error = item
                    if not self._closed and generation == self._profile_generation:
                        self._replace_profile(profile, error)
        except queue.Empty:
            pass
        self._poll_job = self.after(80, self._poll_results)

    def _finish_probe(self, serial, details, error):
        if self._closed or serial != self._serial or not self.winfo_exists():
            return
        self._probe_active = False
        self.refresh_button.configure(state='normal' if self.device_loader else 'disabled')
        self.mode_box.configure(state='readonly')
        self.device_box.configure(state='readonly' if self.device_labels else 'disabled')
        self.read_button.configure(state='normal' if self.device_var.get() in self.device_by_label
                                   and self.on_probe else 'disabled')
        if error:
            self._last_probe_details = None
            self.comparison_status.set(_tr('Сравнение не выполнено.', self.language))
            self.status.set(_tr('Не удалось прочитать контроллер.', self.language))
            item = self.device_by_label.get(self.device_var.get(), {})
            self._set_mcu(self._adapter_lines(item) + '\n' +
                          _tr('Показаний нет.', self.language) + '\n' +
                          _tr('Причина', self.language) + ': ' + _tr(str(error), self.language))
            return
        self.status.set(_tr('Считывание завершено.', self.language))
        self._last_probe_details = details
        adapter = details.get('adapter') or self.device_by_label.get(self.device_var.get(), {})
        def render_record(record, indent=''):
            if not isinstance(record, dict):
                return []
            labels = {'chip': 'Микроконтроллер', 'mcu': 'Микроконтроллер',
                      'device': 'Микроконтроллер', 'chip_id': 'Chip ID',
                      'physical_flash_bytes': 'Физическая Flash, байт',
                      'model': 'Модель загрузчика', 'board_id': 'Идентификатор платы',
                      'revision': 'Ревизия', 'features': 'Функции',
                      'mac': 'MAC', 'flash': 'Flash', 'flash_marking': 'Маркировка Flash',
                      'flash_manufacturer': 'Производитель микросхемы Flash',
                      'flash_device': 'Идентификатор микросхемы Flash',
                      'crystal': 'Кварц', 'device_id': 'Device ID', 'name': 'Модель',
                      'uid': 'UID', 'signature': 'Сигнатура', 'address': 'Порт',
                      'bootsel_family': 'Семейство BOOTSEL', 'source': 'Источник сведений',
                      'lock_regions': 'Области блокировки', 'locked': 'Заблокированные области',
                      'security': 'Флаг защиты BOSSA', 'boot_flash': 'Загрузка из Flash',
                      'bod': 'Brownout detection', 'bor': 'Brownout reset',
                      'capabilities': 'Возможности BOSSA',
                      'vid': 'USB VID', 'pid': 'USB PID', 'serial': 'Серийный номер',
                      'manufacturer': 'Производитель', 'description': 'Описание'}
            return [indent + _tr(labels.get(key, key), self.language) + ': ' + str(value)
                    for key, value in record.items() if value and key in labels]
        lines = [self._adapter_lines(adapter)] if adapter else []
        controller_data = {key: value for key, value in details.items() if key != 'adapter'}
        if controller_data:
            lines.append(_tr('Контроллер', self.language))
            lines += render_record(controller_data)
        self._set_mcu('\n'.join(line for line in lines if line) or
                      _tr('Устройство не вернуло данные.', self.language))
        self._update_comparison()

    def _update_comparison(self):
        if not self._last_probe_details:
            self.comparison_status.set(_tr('Сравнение не выполнено.', self.language))
            self.comparison_label.configure(fg=FG)
            return
        result = compare_board(self._profile, self._last_probe_details, self.language)
        self.comparison_status.set(result['text'])
        color = {'match': SUCCESS, 'mismatch': ERROR, 'unknown': FG}.get(result['status'], FG)
        self.comparison_label.configure(fg=color)
        self._fit_to_screen()

    def _adapter_lines(self, record):
        protocol = record.get('protocol', '')
        if protocol == 'rp_bootsel':
            result = [('Режим', 'BOOTSEL'), ('Загрузочный том', record.get('address'))]
        elif protocol == 'stm32_swd':
            result = [('Режим', 'ST-Link'), ('Серийный номер', record.get('address'))]
        elif protocol == 'stm32_dfu':
            result = [('Режим', 'USB DFU'), ('Серийный номер', record.get('address')),
                      ('USB порт', record.get('port'))]
        elif protocol == 'stm32_uart':
            result = [('Режим', 'STM32 UART'), ('Порт', record.get('address'))]
        else:
            result = [('Порт', record.get('address'))]
            if record.get('device_type'):
                result.append(('Режим', record.get('device_type')))
        result.extend([('Устройство', record.get('device') or record.get('description')),
                       ('USB VID', record.get('vid')), ('USB PID', record.get('pid')),
                       ('Серийный номер', record.get('serial')),
                       ('Производитель', record.get('manufacturer'))])
        return _tr('Адаптер и транспорт', self.language) + '\n' + '\n'.join(
            _tr(label, self.language) + ': ' + str(value)
            for label, value in result if value)

    def destroy(self):
        self._closed = True
        self._serial += 1
        if self._poll_job:
            try:
                self.after_cancel(self._poll_job)
            except tk.TclError:
                pass
        super().destroy()

    def copy(self):
        content = (_tr('Профиль платы', self.language) + '\n' +
                   self.profile_text.get('1.0', 'end-1c') + '\n\n' +
                   _tr('Сравнение с профилем', self.language) + '\n' +
                   self.comparison_status.get() + '\n\n' +
                   _tr('Подключённый контроллер', self.language) + '\n' +
                   self.mcu_text.get('1.0', 'end-1c'))
        self.clipboard_clear()
        self.clipboard_append(content)
