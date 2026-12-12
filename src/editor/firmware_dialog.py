"""Local firmware package, memory policy, OTA, and protection information UI."""
import json
import copy
import queue
import threading
import webbrowser
import tkinter as tk
from tkinter import filedialog, messagebox, ttk
from pathlib import Path

from firmware_manager import (resolve_profile, memory_plan, inspect_package_pair,
                              protection_summary)
from owner_access_dialog import OwnerAccessPanel
from editor_widgets import PANEL, MUTED, ACCENT, FG, BG
from editor_theme import (FONT_SMALL, FONT_STRONG, FONT_HEADING, CONTROL_GAP,
                          center_dialog, dialog_header, dialog_footer, dialog_body)
from localization import translate_text


def policy_for(settings, fqbn):
    """Return the selected board's independently stored memory policy."""
    policies = settings.get('firmware_memory_policies', {})
    if not isinstance(policies, dict):
        return {'maximum_size': policies}
    value = policies.get(fqbn, {})
    return dict(value) if isinstance(value, dict) else {'maximum_size': value}


def set_memory_policy(settings, fqbn, value, package_maximum=None):
    """Persist a positive byte limit for one complete FQBN, or remove its override."""
    policies = settings.get('firmware_memory_policies', {})
    if not isinstance(policies, dict):
        policies = {}
    settings['firmware_memory_policies'] = policies
    text = str(value).strip()
    if not text:
        policies.pop(fqbn, None)
        return None
    if not text.isascii() or not text.isdecimal() or int(text) <= 0:
        raise ValueError('Введите положительный предел размера приложения в байтах.')
    maximum = int(text)
    if package_maximum is not None and maximum > int(package_maximum):
        raise ValueError('Предел редактора не может превышать максимум пакета платы (%d байт).' % int(package_maximum))
    policies[fqbn] = {'maximum_size': maximum}
    return maximum


def memory_policy_snapshot(settings):
    return ('firmware_memory_policies' in settings,
            copy.deepcopy(settings.get('firmware_memory_policies')))


def restore_memory_policy(settings, snapshot):
    present, value = snapshot
    if present:
        settings['firmware_memory_policies'] = copy.deepcopy(value)
    else:
        settings.pop('firmware_memory_policies', None)


def protection_rows(summary):
    """Normalize the backend's data-driven protection notes into display rows."""
    if isinstance(summary, dict):
        rows = summary.get('features', summary.get('items'))
        if isinstance(rows, list):
            return [row for row in rows if isinstance(row, dict)]
        return [summary]
    if isinstance(summary, list):
        return [row for row in summary if isinstance(row, dict)]
    return []


def profile_label(profile):
    return '%s\nFQBN: %s' % (profile.get('name') or profile.get('board') or 'Плата', profile.get('fqbn', 'неизвестно'))


class ScrollTab(tk.Frame):
    """A dark scrollable tab that also grows horizontally with the dialog."""
    def __init__(self, parent):
        super().__init__(parent, bg=PANEL)
        self.canvas = tk.Canvas(self, bg=PANEL, highlightthickness=0, bd=0)
        self.scroll = ttk.Scrollbar(self, orient='vertical', command=self.canvas.yview)
        self.body = tk.Frame(self.canvas, bg=PANEL, padx=18, pady=16)
        self.window = self.canvas.create_window((0, 0), window=self.body, anchor='nw')
        self.canvas.configure(yscrollcommand=self.scroll.set)
        self.canvas.pack(side='left', fill='both', expand=True)
        self.scroll.pack(side='right', fill='y')
        self.body.bind('<Configure>', lambda _event: self.canvas.configure(scrollregion=self.canvas.bbox('all')))
        self.canvas.bind('<Configure>', lambda event: self.canvas.itemconfigure(self.window, width=event.width))


class FirmwareManagerDialog(tk.Toplevel):
    def __init__(self, app):
        super().__init__(app)
        self.app = app
        self.withdraw()
        try:
            self._initialize(app)
        except Exception:
            self.destroy()
            raise

    def _initialize(self, app):
        self.title('Прошивки, OTA и память · Среда прошивки для FLProg')
        self.configure(bg=PANEL)
        self.transient(app)
        self.resizable(True, True)
        self.geometry('1020x720')
        self.minsize(820, 560)
        self.fqbn = app.config_data['fqbn']
        self.project_snapshot = str(Path(app.project).resolve()) if app.project else None
        self.selected_package = None
        self.package_folder_candidate = None
        self.package_result = None
        self.ota_result = None
        self._package_revalidate_job = None
        self._package_validation_generation = 0
        self._package_events = queue.Queue()
        self._package_poll_job = self.after(100, self._poll_package_validation)
        self.policy = policy_for(app.config_data, self.fqbn)
        self.profile = resolve_profile(app.config_data['arduino_cli'], app.config_data['cli_config'],
                                       self.fqbn, app.project)
        self.policy_error = None
        try:
            self.plan = memory_plan(self.profile, self.policy)
        except ValueError as exc:
            self.policy_error = str(exc)
            self.plan = memory_plan(self.profile, {})
        dialog_header(self, 'Прошивки, OTA и память', 'Профиль платы и локальные настройки. Устройство не опрашивается; сетевые и аппаратные операции запускаются только отдельно.')
        footer = dialog_footer(self)
        ttk.Button(footer, text='Закрыть', command=self.close).pack(side='right')
        self.status = app.label(footer, '', font=FONT_SMALL, fg=MUTED)
        self.status.pack(side='left', fill='x', expand=True)
        body = dialog_body(self)
        self.book = ttk.Notebook(body)
        self.book.pack(fill='both', expand=True)
        self.tabs = {}
        for title in ('Файлы', 'OTA', 'Память', 'Защита'):
            tab = ScrollTab(self.book)
            self.book.add(tab, text=title)
            self.tabs[title] = tab.body
        self._build_files()
        self._build_ota()
        self._build_memory()
        self._build_protection()
        if self.policy_error:
            self.status.configure(text='Сохранённый предел недопустим: %s. Исправьте его или очистите поле.' % self.policy_error)
        self.protocol('WM_DELETE_WINDOW', self.close)
        self.bind('<Escape>', lambda _event: self.close())
        app.install_shortcuts(self)
        center_dialog(self, app, size=(1020, 720))
        self.deiconify()
        self.grab_set()

    def _section(self, parent, title, text=''):
        tk.Label(parent, text=title, bg=PANEL, fg=FG, font=FONT_HEADING).pack(anchor='w', pady=(0, 6))
        if text:
            tk.Label(parent, text=text, bg=PANEL, fg=MUTED, font=FONT_SMALL,
                     justify='left', anchor='w', wraplength=900).pack(fill='x', anchor='w', pady=(0, 10))

    def _text(self, parent, height=14):
        box = tk.Text(parent, height=height, bg=BG, fg=FG, insertbackground=FG,
                      font=FONT_SMALL, wrap='word', bd=0, padx=12, pady=10)
        box.pack(fill='both', expand=True, pady=(4, 10))
        return box

    def _set_text(self, box, text):
        box.configure(state='normal')
        box.delete('1.0', 'end')
        box.insert('1.0', self._translate_display_text(text))
        box.configure(state='disabled')

    def _translate_display_text(self, text):
        """Translate display prose while preserving embedded board data and paths."""
        locale = getattr(self.app, 'language', 'ru')
        if locale == 'ru' or not isinstance(text, str):
            return text
        if '\n' in text:
            return ''.join(
                self._translate_display_line(line[:-1] if line.endswith('\n') else line, locale)
                + ('\n' if line.endswith('\n') else '')
                for line in text.splitlines(keepends=True)
            )
        return self._translate_display_line(text, locale)

    @staticmethod
    def _translate_display_line(text, locale):
        # Translate key/value display rows before trying whole-message patterns.
        # A full printf-template translation can leave its formatted value in
        # Russian (for example, "1310720 байт" or "не задан").
        indent = text[:len(text) - len(text.lstrip())]
        content = text[len(indent):]
        if ': ' in content:
            label, value = content.split(': ', 1)
            return indent + translate_text(label, locale) + ': ' + translate_text(value, locale)
        if content.endswith(':'):
            label = content[:-1]
            translated_label = translate_text(label, locale)
            if translated_label != label:
                return indent + translated_label + ':'
        # Static prose and non-key/value messages still use the whole catalog
        # entry (including printf templates) as a fallback.
        return translate_text(text, locale)

    def _build_files(self):
        page = self.tabs['Файлы']
        self._section(page, 'Проверенный экспорт',
                      'Выберите каталог экспорта FLP2. Перед передачей файлы повторно проверяются по manifest, FQBN, размерам и SHA-256, затем копируются в отдельную временную папку.')
        row = tk.Frame(page, bg=PANEL)
        row.pack(fill='x', pady=(0, 8))
        ttk.Button(row, text='Открыть экспорт…', command=self.choose_package).pack(side='left')
        self.package_label = self.app.label(row, 'Экспорт не выбран', font=FONT_SMALL, fg=MUTED)
        self.package_label.pack(side='left', padx=12, fill='x', expand=True)
        self.file_summary = self._text(page, 18)
        actions = tk.Frame(page, bg=PANEL)
        actions.pack(fill='x')
        self.wired_button = ttk.Button(actions, text='Передать выбранный пакет…', style='Accent.TButton',
                                       command=self.flash_package)
        self.wired_button.pack(side='left')
        self.wired_button.configure(state='disabled')
        self.app.label(page, 'SHA-256 подтверждает целостность относительно manifest, но сам по себе не подтверждает автора образа.',
                       font=FONT_SMALL, fg=MUTED, wraplength=900, justify='left').pack(anchor='w', pady=(10, 0))

    def _build_ota(self):
        page = self.tabs['OTA']
        self._section(page, 'Передача по OTA',
                      'Открытие диалога не ищет устройства и не подключается к сети. Адрес вводится вручную; передача начинается только после явного подтверждения.')
        self.ota_summary = self._text(page, 15)
        self.ota_button = ttk.Button(page, text='Открыть диалог OTA…', style='Accent.TButton',
                                     command=self.open_ota_dialog)
        self.ota_button.pack(anchor='w')
        self._refresh_ota_text()

    def _build_memory(self):
        page = self.tabs['Память']
        self._section(page, 'Память выбранной платы',
                      'Ограничивает размер экспортируемой и записываемой прошивки; не меняет разметку платы и не резервирует сохраняемые данные.')
        self.app.label(page, 'Абсолютные адреса показаны в HEX. Адреса ESP в таблице разделов — смещения из выбранной partitions.csv.',
                       font=FONT_SMALL, fg=MUTED, wraplength=900, justify='left').pack(anchor='w', pady=(0, 6))
        self.partitions = ttk.Treeview(page, columns=('name', 'start', 'end', 'size', 'purpose'), show='headings', height=7)
        for column, title, width in (('name', 'Область', 150), ('start', 'Начало', 150), ('end', 'Конец (не включён)', 160),
                                     ('size', 'Размер', 110), ('purpose', 'Назначение', 290)):
            self.partitions.heading(column, text=title)
            self.partitions.column(column, width=width, minwidth=85, stretch=column == 'purpose')
        self.partitions.pack(fill='x', pady=(0, 10))
        self.memory_summary = self._text(page, 13)
        row = tk.Frame(page, bg=PANEL)
        row.pack(fill='x', pady=(4, 8))
        self.app.label(row, 'Максимальный размер приложения, байт', font=FONT_SMALL, fg=MUTED).pack(side='left')
        current = self.policy.get('maximum_size', '')
        self.maximum_var = tk.StringVar(value=str(current) if current else '')
        self.maximum_entry = ttk.Entry(row, textvariable=self.maximum_var, width=18)
        self.maximum_entry.pack(side='left', padx=12)
        self.maximum_entry.bind('<FocusOut>', lambda _event: self._revalidate_selected_package())
        ttk.Button(row, text='Сохранить для этой платы', command=self.save_memory_policy).pack(side='left')
        ttk.Button(row, text='Плата и параметры…', command=self.open_board_settings).pack(side='left', padx=(8, 0))
        self.maximum_var.trace_add('write', lambda *_args: self._try_save_memory_policy())
        self.bind('<Return>', lambda _event: self.save_memory_policy())
        self._refresh_memory_text()

    def _build_protection(self):
        page = self.tabs['Защита']
        self._section(page, 'Сведения о защите',
                      'Это справка и сохранённый отчёт. Состояние подключённой платы не читается; операции option bytes, eFuse, lock bits и снятия защиты отсутствуют.')
        self.owner_access_panel = OwnerAccessPanel(page, self)
        self.owner_access_panel.pack(fill='x', pady=(0, 8))
        self.protection_box = self._text(page, 18)
        ttk.Button(page, text='Сохранить отчёт…', command=self.save_protection_report).pack(anchor='w')
        self._render_protection()

    def _refresh_memory_text(self):
        plan = self.plan
        package_limit_known = bool((self.profile.get('upload') or {}).get('package_maximum_known'))
        policy_maximum = plan.get('policy_maximum')
        lines = [profile_label(self.profile), '', 'Предел пакета: %s' % _display_memory_value('package_maximum', plan.get('package_maximum')),
                 'Предел редактора: %s' % _display_memory_value('policy_maximum', policy_maximum),
                 'Предел к применению: %s' % _display_memory_value('effective_maximum', plan.get('effective_maximum')),
                 'Предел платы подтверждён пакетом: %s' % ('да' if package_limit_known else 'нет; пользовательский предел не подтверждает ёмкость MCU')]
        if self.policy_error:
            lines.extend(('', 'Сохранённый предел недопустим: ' + self.policy_error,
                          'Исправьте значение или очистите поле. Недопустимый предел не применяется.'))
        for title, key in (('Flash', 'flash'), ('Приложение', 'application'), ('OTA', 'ota')):
            item = plan.get(key) or {}
            if item:
                lines.append('')
                lines.append(title + ':')
                for name, value in item.items():
                    shown = _display_memory_value(name, value)
                    lines.append('  %s: %s' % (_human_key(name), shown))
        for warning in plan.get('warnings', []):
            lines.extend(('', 'Примечание: ' + str(warning)))
        self._set_text(self.memory_summary, '\n'.join(lines))
        self.partitions.delete(*self.partitions.get_children())
        partitions = plan.get('partitions') or (self.profile.get('memory') or {}).get('partitions') or {}
        entries = list(partitions.get('entries', [])) if isinstance(partitions, dict) else []
        if not entries:
            flash = plan.get('flash') or {}
            base, flash_size = flash.get('base'), flash.get('size')
            if flash.get('known') and isinstance(base, int) and isinstance(flash_size, int):
                entries.append({'name': 'Flash', 'start': base, 'end': base + flash_size,
                                'size': flash_size, 'purpose': 'Подтверждённая область Flash'})
            application = plan.get('application') or {}
            maximum = application.get('maximum')
            if isinstance(maximum, int):
                address = application.get('address')
                entries.append({'name': 'Предел приложения', 'start': address,
                                'end': address + maximum if isinstance(address, int) else None,
                                'size': maximum,
                                'purpose': 'Предел сборки из пакета; физическая разметка не подтверждена'
                                if not application.get('geometry_known') else 'Предел приложения по установленному пакету'})
            if not entries:
                entries.append({'name': 'Геометрия неизвестна', 'start': None, 'end': None,
                                'size': None, 'purpose': 'Пакет не предоставляет подтверждённые адреса или разделы'})
        for region in entries:
            start = region.get('start')
            end = region.get('end')
            size = region.get('size')
            self.partitions.insert('', 'end', values=(
                self._translate_display_text(region.get('name') or 'Не указано'), _address(start), _address(end),
                self._translate_display_text(_size(size)),
                self._translate_display_text(region.get('purpose') or 'Назначение не указано')))

    def _refresh_ota_text(self):
        architecture = self.profile.get('architecture', 'unknown')
        ota = (self.profile.get('memory') or {}).get('ota') or {}
        if architecture in ('esp32', 'esp8266') and ota.get('supported'):
            desc = 'Реализованный OTA-транспорт доступен для выбранной разметки ESP. Приложение и полный merged/bootloader образ различаются; отправка полного образа запрещена.'
        elif architecture in ('esp32', 'esp8266'):
            desc = 'Для выбранной платы/разметки OTA не подтверждён. Проверьте partition scheme и пересоберите экспорт.'
        elif architecture == 'stm32' and ota.get('supported'):
            desc = 'Доступен FLProg STM32 OTA только для подтверждённого профиля загрузчика; требуются BIN+ELF и сверка профиля перед передачей.'
        else:
            desc = 'Для выбранной архитектуры реализованный OTA-транспорт не подтверждён.'
        supported = (architecture in ('esp32', 'esp8266') and ota.get('supported')) or (architecture == 'stm32' and ota.get('supported'))
        self.ota_button.configure(state='normal' if supported else 'disabled')
        lines = [profile_label(self.profile), '', desc, '', 'Сведения OTA:']
        lines.extend('%s: %s' % (_human_key(key), _display_memory_value(key, value)) for key, value in ota.items())
        if self.ota_result:
            lines.extend(('', 'Проверка выбранного пакета для OTA: ' +
                          ('успешна' if self.ota_result.get('ok') and (self.ota_result.get('transport') or {}).get('supported') else 'не пройдена')))
            for item in self.ota_result.get('files', []):
                lines.append('%s · %s · %s · %s' % (_role(item.get('role', 'unknown')), item.get('extension', ''),
                    _size(item.get('size')), item.get('path', '')))
            lines.extend(_validation_lines(self.ota_result))
        self._set_text(self.ota_summary, '\n'.join(lines))

    def _render_protection(self):
        summary = protection_summary(self.profile)
        self.protection = summary
        rows = protection_rows(summary)
        segments = [profile_label(self.profile), '',
                    'Сведения о возможностях; состояние подключённой платы не прочитано.', '']
        for index, row in enumerate(rows, 1):
            title = row.get('feature') or row.get('name') or row.get('mechanism') or ('Сведения %d' % index)
            segments.append(str(title))
            for key in ('status', 'description', 'limitations', 'effect', 'provisioning'):
                if row.get(key):
                    value = _status(row[key]) if key == 'status' and isinstance(row[key], str) else _value(row[key])
                    segments.append('  %s: %s' % (_human_key(key), value))
            sources = row.get('source') or row.get('sources') or []
            if isinstance(sources, str):
                sources = [sources]
            for source in sources:
                if isinstance(source, dict):
                    label, url = source.get('title') or source.get('label') or source.get('url'), source.get('url')
                    segments.append(('  Источник: ' + (label or url or ''), url))
                else:
                    source = str(source)
                    segments.append(('  Источник: ' + source, source if source.startswith(('http://', 'https://')) else None))
            segments.append('')
        self.protection_box.configure(state='normal')
        self.protection_box.delete('1.0', 'end')
        for segment in segments:
            if isinstance(segment, tuple):
                text, url = segment
                start = self.protection_box.index('end-1c')
                self.protection_box.insert('end', self._translate_display_text(text) + '\n')
                end = self.protection_box.index('end-1c')
                if url:
                    tag = 'source_' + str(abs(hash(url)))
                    self.protection_box.tag_add(tag, start, end)
                    self.protection_box.tag_configure(tag, foreground=ACCENT, underline=True)
                    self.protection_box.tag_bind(tag, '<Button-1>', lambda _event, link=url: webbrowser.open(link))
                    self.protection_box.tag_bind(tag, '<Enter>', lambda event: event.widget.configure(cursor='hand2'))
                    self.protection_box.tag_bind(tag, '<Leave>', lambda event: event.widget.configure(cursor=''))
            else:
                self.protection_box.insert('end', self._translate_display_text(str(segment)) + '\n')
        self.protection_box.configure(state='disabled')

    def choose_package(self):
        if not self._context_matches():
            self.status.configure(text='Изменились проект или плата. Закройте окно и откройте его снова.')
            return
        folder = filedialog.askdirectory(parent=self, title='Выберите папку экспорта FLP2')
        if not folder:
            return
        self._start_package_validation(folder, revalidation=False)

    def _start_package_validation(self, folder, revalidation=True):
        if not self._context_matches():
            self.status.configure(text='Изменились проект или плата. Закройте окно и откройте его снова.')
            return
        self._package_validation_generation += 1
        generation = self._package_validation_generation
        folder = str(Path(folder).absolute())
        self.package_folder_candidate = folder
        self.selected_package = None
        self.package_result = None
        self.ota_result = None
        self.wired_button.configure(state='disabled')
        self.package_label.configure(text='Проверяю экспорт…')
        self.status.configure(text='Сверяю файлы экспорта…')
        profile, policy = copy.deepcopy(self.profile), copy.deepcopy(self.policy)
        fqbn, project = self.fqbn, self.project_snapshot
        def worker():
            try:
                payload = ('ok', inspect_package_pair(folder, profile, policy))
            except Exception as exc:
                payload = ('error', str(exc))
            self._package_events.put((generation, folder, fqbn, project, payload))
        try:
            threading.Thread(target=worker, name='firmware-package-check', daemon=True).start()
        except Exception as exc:
            self._finish_package_validation(('error', str(exc)), folder)

    def _poll_package_validation(self):
        if not self.winfo_exists():
            return
        while True:
            try:
                generation, folder, fqbn, project, payload = self._package_events.get_nowait()
            except queue.Empty:
                break
            if (generation != self._package_validation_generation or
                    folder != self.package_folder_candidate or fqbn != self.fqbn or
                    project != self.project_snapshot or not self._context_matches()):
                continue
            self._finish_package_validation(payload, folder)
        self._package_poll_job = self.after(100, self._poll_package_validation)

    def _finish_package_validation(self, payload, folder):
        if payload[0] != 'ok':
            self.package_result = None
            self.ota_result = None
            self.selected_package = None
            self.package_folder_candidate = None
            self.package_label.configure(text='Экспорт не принят')
            self.wired_button.configure(state='disabled')
            self._set_text(self.file_summary, str(payload[1]))
            self.status.configure(text='Экспорт отклонён')
            self._refresh_ota_text()
            return
        result, network_result = payload[1]
        self.package_result = result
        self.ota_result = network_result
        self.package_folder_candidate = result.get('package_dir') if result.get('ok') else None
        transport_supported = bool((result.get('transport') or {}).get('supported'))
        self.selected_package = result.get('package_dir') if result.get('ok') and transport_supported else None
        self.package_label.configure(text=str(self.selected_package or folder))
        self.wired_button.configure(state='normal' if self.selected_package else 'disabled')
        lines = [profile_label(self.profile), 'Результат: ' + ('проверен' if result.get('ok') else 'отклонён'),
                 'FQBN пакета: ' + str(result.get('fqbn') or 'неизвестно'), 'Каталог: ' + str(result.get('package_dir') or folder), '']
        for item in result.get('files', []):
            lines.append('%s · %s · %s · %s' % (_role(item.get('role', 'unknown')), item.get('extension', ''),
                _value(item.get('size')), item.get('path', '')))
            if item.get('sha256'):
                lines.append('  SHA-256: ' + item['sha256'])
        lines.extend(_validation_lines(result))
        self._set_text(self.file_summary, '\n'.join(lines))
        self.status.configure(text='Экспорт проверен' if self.selected_package else
                              'Для этого экспорта не подтверждён способ передачи' if result.get('ok') else
                              'Экспорт не прошёл проверку')
        self._refresh_ota_text()

    def flash_package(self):
        if not self._context_matches():
            self.status.configure(text='Изменились проект или плата. Пакет не передан.')
            return
        if not self.selected_package or not self.package_result or not self.package_result.get('ok') or not (self.package_result.get('transport') or {}).get('supported'):
            self.status.configure(text='Сначала выберите и проверьте корректный экспорт')
            return
        if self.package_result.get('fqbn') != self.fqbn:
            self.status.configure(text='FQBN экспорта не совпадает с текущей платой')
            return
        # The operation worker repeats full manifest/hash checks immediately
        # before programming; keep the UI responsive on large exports.
        self.app.start_upload(firmware_package=self.selected_package, auto_discover=False)

    def open_ota_dialog(self):
        if not self._context_matches():
            self.status.configure(text='Изменились проект или плата. OTA не запущен.')
            return
        if self.package_folder_candidate and (not self.package_result or not self.package_result.get('ok')):
            self.status.configure(text='Выбранный экспорт не прошёл проверку; выберите корректный пакет или снимите выбор')
            return
        package = self.package_folder_candidate if self.package_result and self.package_result.get('ok') else None
        if package:
            network_result = self.ota_result
            if (not network_result or not network_result.get('ok') or
                    not (network_result.get('transport') or {}).get('supported')):
                self.status.configure(text='Пакет не прошёл проверку OTA или для него нет совместимого транспорта')
                self.book.select(self.tabs['OTA'].master)
                return
        self.app.start_ota_upload(firmware_package=package)

    def save_memory_policy(self):
        if not self._context_matches():
            self.status.configure(text='Изменились проект или плата. Закройте окно и откройте его снова.')
            return
        self._cancel_package_revalidation()
        snapshot = memory_policy_snapshot(self.app.config_data)
        try:
            maximum = set_memory_policy(self.app.config_data, self.fqbn, self.maximum_var.get(),
                                        self.plan.get('package_maximum') if self.plan.get('limit_known') else None)
        except ValueError as exc:
            messagebox.showerror('Память приложения', str(exc), parent=self)
            return
        if self.app.persist() is False:
            restore_memory_policy(self.app.config_data, snapshot)
            self.status.configure(text='Предел не сохранён; используется последнее сохранённое значение.')
            self._schedule_package_revalidation()
            return
        self.policy = policy_for(self.app.config_data, self.fqbn)
        self.plan = memory_plan(self.profile, self.policy)
        self.policy_error = None
        self._revalidate_selected_package()
        self._refresh_memory_text()
        self.status.configure(text='Предел сохранён для полного FQBN: ' + self.fqbn if maximum else 'Предел пакета используется для полного FQBN: ' + self.fqbn)

    def _try_save_memory_policy(self):
        if not self._context_matches():
            return
        self._invalidate_selected_package()
        snapshot = memory_policy_snapshot(self.app.config_data)
        old_policy, old_plan, old_error = self.policy, self.plan, self.policy_error
        text = self.maximum_var.get().strip()
        if not text:
            # Clearing the override restores the package limit immediately.
            try:
                set_memory_policy(self.app.config_data, self.fqbn, '', None)
                self.policy = {}
                self.plan = memory_plan(self.profile, self.policy)
                self.policy_error = None
                if self.app.persist() is False:
                    restore_memory_policy(self.app.config_data, snapshot)
                    self.policy, self.plan, self.policy_error = old_policy, old_plan, old_error
                    self.status.configure(text='Предел не сохранён; используется последнее сохранённое значение.')
                    self._refresh_memory_text()
                    self._schedule_package_revalidation()
                    return
                self._refresh_memory_text()
                self._schedule_package_revalidation()
            except ValueError:
                pass
            return
        try:
            maximum = set_memory_policy(self.app.config_data, self.fqbn, text,
                                        self.plan.get('package_maximum') if self.plan.get('limit_known') else None)
        except ValueError:
            return
        self.policy = policy_for(self.app.config_data, self.fqbn)
        self.plan = memory_plan(self.profile, self.policy)
        self.policy_error = None
        if self.app.persist() is False:
            restore_memory_policy(self.app.config_data, snapshot)
            self.policy, self.plan, self.policy_error = old_policy, old_plan, old_error
            self.status.configure(text='Предел не сохранён; используется последнее сохранённое значение.')
            self._refresh_memory_text()
            self._schedule_package_revalidation()
            return
        self._refresh_memory_text()
        self.status.configure(text='Предел сохранён для полного FQBN: ' + self.fqbn)
        self._schedule_package_revalidation()

    def _invalidate_selected_package(self):
        self._package_validation_generation += 1
        if not self.package_folder_candidate:
            return
        self.selected_package = None
        self.package_result = None
        self.ota_result = None
        self.wired_button.configure(state='disabled')
        self.package_label.configure(text='Параметры изменены; пакет ожидает повторной проверки')
        self._refresh_ota_text()

    def _cancel_package_revalidation(self):
        job = self._package_revalidate_job
        self._package_revalidate_job = None
        if job is not None:
            try:
                self.after_cancel(job)
            except tk.TclError:
                pass

    def _schedule_package_revalidation(self):
        if not self.package_folder_candidate:
            return
        self._cancel_package_revalidation()
        self._package_revalidate_job = self.after(350, self._run_scheduled_package_revalidation)

    def _run_scheduled_package_revalidation(self):
        self._package_revalidate_job = None
        if not self.winfo_exists() or not self._context_matches():
            return
        self._revalidate_selected_package()

    def _revalidate_selected_package(self):
        self._cancel_package_revalidation()
        if not self.package_folder_candidate:
            return
        self._start_package_validation(self.package_folder_candidate, revalidation=True)

    def open_board_settings(self):
        self.close()
        self.app.boards_dialog()

    def _context_matches(self):
        current_project = str(Path(self.app.project).resolve()) if self.app.project else None
        return (self.app.config_data.get('fqbn') == self.fqbn and current_project == self.project_snapshot)

    def save_protection_report(self):
        if not self._context_matches():
            self.status.configure(text='Изменились проект или плата. Закройте окно и откройте его снова.')
            return
        path = filedialog.asksaveasfilename(parent=self, title='Сохранить справку о защите',
            defaultextension='.json', initialfile='FLP2-protection-report.json',
            filetypes=[('JSON', '*.json'), ('Все файлы', '*.*')])
        if not path:
            return
        report = {'fqbn': self.fqbn, 'profile': self.profile, 'protection': self.protection,
                  'state': 'Сведения о возможностях; состояние подключённой платы не прочитано.',
                  'hardware_actions_performed': False}
        try:
            Path(path).write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding='utf-8')
        except OSError as exc:
            messagebox.showerror('Отчёт о защите', str(exc), parent=self)
            return
        self.status.configure(text='Справка сохранена: ' + path)

    def close(self):
        self._cancel_package_revalidation()
        self._package_validation_generation += 1
        if self._package_poll_job:
            try:
                self.after_cancel(self._package_poll_job)
            except tk.TclError:
                pass
            self._package_poll_job = None
        if getattr(self.app, 'firmware_manager', None) is self:
            self.app.firmware_manager = None
        self.grab_release()
        self.destroy()


def _human_key(value):
    return {'base': 'Базовый адрес', 'size': 'Объём', 'maximum': 'Максимальный размер',
            'address': 'Адрес', 'capacity': 'Ёмкость', 'layout': 'Разметка', 'source': 'Источник',
            'application': 'Приложение', 'flash': 'Flash', 'ota': 'OTA', 'scheme': 'Схема',
            'csv': 'Файл разделов', 'staging_address': 'Адрес staging', 'status': 'Статус',
            'supported': 'Поддержка',
            'description': 'Описание', 'limitations': 'Ограничения', 'effect': 'Действие',
            'provisioning': 'Первичная настройка', 'known': 'Подтверждено', 'feature': 'Функция'}.get(value, str(value).replace('_', ' ').capitalize())


def _value(value):
    if value is None:
        return 'неизвестно'
    if isinstance(value, bool):
        return 'да' if value else 'нет'
    if isinstance(value, int):
        return '%s байт' % value
    if isinstance(value, (dict, list, tuple)):
        if isinstance(value, dict):
            return '; '.join('%s: %s' % (_human_key(key), _value(item)) for key, item in value.items())
        return '; '.join(_value(item) for item in value)
    return str(value)


def _display_memory_value(key, value):
    """Render profile fields according to meaning, not just Python type."""
    if key == 'policy_maximum' and value is None:
        return 'не задан'
    if key in ('base', 'address', 'start', 'end', 'staging_address'):
        return _address(value)
    if key in ('size', 'maximum', 'capacity', 'package_maximum', 'policy_maximum', 'effective_maximum'):
        return _size(value)
    if key == 'layout':
        return 'неизвестно' if value is None else str(value)
    if key in ('known', 'supported', 'geometry_known'):
        return _value(value)
    return _value(value)


def _address(value):
    if value is None:
        return 'не определён'
    if not isinstance(value, int):
        return str(value)
    return '0x%08X' % value if value > 0xFFFF else '0x%X' % value


def _size(value):
    if value is None:
        return 'не определён'
    return '%s байт' % value if isinstance(value, int) else str(value)


def _validation_lines(result):
    validation = result.get('validation') or {}
    lines = []
    for error in validation.get('errors', []):
        lines.append('ОШИБКА: ' + str(error))
    for warning in validation.get('warnings', []):
        lines.append('Примечание: ' + str(warning))
    return lines


def _role(role):
    return {'application': 'Приложение', 'merged_image': 'Полный образ',
            'partition_table': 'Таблица разделов', 'bootloader': 'Загрузчик',
            'elf': 'ELF с отладочными данными', 'auxiliary': 'Вспомогательный файл',
            'unknown': 'Неизвестный тип файла'}.get(role, 'Неизвестный тип файла')


def _status(value):
    return {'manual_review': 'нужна ручная проверка', 'unknown': 'неизвестно',
            'supported': 'поддерживается', 'unsupported': 'не поддерживается',
            'not_observed': 'состояние не считывалось',
            'documented_manual_only': 'описано в документации; настройка выполняется отдельно вручную'}.get(value, value)
