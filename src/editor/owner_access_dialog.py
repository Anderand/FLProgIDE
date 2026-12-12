"""Optional owner-key tools and explicit secure-recovery client panel."""
import json
import queue
import re
import threading
import tkinter as tk
from tkinter import filedialog, messagebox, simpledialog, ttk
from pathlib import Path

from editor_widgets import PANEL, MUTED, FG
from editor_theme import (FONT_SMALL, FONT_STRONG, CONTROL_GAP, center_dialog,
                          dialog_header, dialog_body, dialog_footer)
from firmware_manager import inspect_package
from owner_access import (get_settings, set_enabled, prepare_profile, generate_identity,
                          inspect_identity, sign_image, verify_signed_image, OwnerAccessClient,
                          prepare_recovery_profile, STM_RECOVERY_LAYOUTS, ESP_RECOVERY_LAYOUTS)
from owner_provisioning_dialog import OwnerProvisioningDialog
from tk_localization import translate_ui_text


def persist_owner_access_enabled(app, enabled):
    """Immediately save only the optional boolean, rolling back on disk error."""
    previous_present = 'owner_access_enabled' in app.config_data
    previous = app.config_data.get('owner_access_enabled')
    sanitized = set_enabled(bool(enabled))
    app.config_data.update(sanitized)
    try:
        persisted = app.persist()
        if persisted is False:
            raise OSError('Настройка защиты не была сохранена на диск.')
    except Exception:
        if previous_present:
            app.config_data['owner_access_enabled'] = previous
        else:
            app.config_data.pop('owner_access_enabled', None)
        raise


def _persist_owner_recovery_connection(app, settings):
    """Save recovery connection settings and restore them if persistence fails."""
    previous_present = 'owner_recovery_connection' in app.config_data
    previous = app.config_data.get('owner_recovery_connection')
    app.config_data['owner_recovery_connection'] = settings
    try:
        if app.persist() is False:
            raise OSError('Настройки owner recovery не были сохранены.')
    except Exception:
        if previous_present:
            app.config_data['owner_recovery_connection'] = previous
        else:
            app.config_data.pop('owner_recovery_connection', None)
        raise
    return get_settings(app.config_data)


_OWNER_PROFILE_FIELDS = {'schema_version', 'fqbn', 'mcu', 'mcu_code', 'device_id', 'app_start', 'app_size'}


def owner_profile_artifact(plan):
    """Serialize only nonsecret owner profile identity and application bounds."""
    if not isinstance(plan, dict) or plan.get('status') != 'adapter_unavailable':
        raise ValueError('No validated owner profile is available.')
    return {key: plan[key] for key in ('schema_version', 'fqbn', 'mcu', 'mcu_code',
                                       'device_id', 'app_start', 'app_size')}


def revalidate_owner_profile_artifact(data, fqbn, profile):
    """Strictly load and re-resolve an owner profile against current board facts."""
    if not isinstance(data, dict) or set(data) != _OWNER_PROFILE_FIELDS:
        raise ValueError('Profile file fields are invalid.')
    if type(data.get('schema_version')) is not int or data.get('schema_version') != 1 or data.get('fqbn') != fqbn:
        raise ValueError('Profile file does not match the selected board.')
    if not isinstance(data.get('device_id'), str) or len(data['device_id']) != 64:
        raise ValueError('Owner configuration ID is invalid.')
    try:
        raw_id = bytes.fromhex(data['device_id'])
    except ValueError:
        raise ValueError('Owner configuration ID is invalid.')
    if len(raw_id) != 32 or not any(raw_id):
        raise ValueError('Owner configuration ID is invalid.')
    for field in ('mcu_code', 'app_start', 'app_size'):
        if type(data.get(field)) is not int or data[field] < 0:
            raise ValueError('Profile file bounds or MCU code are invalid.')
    if not isinstance(data.get('mcu'), str) or not data['mcu']:
        raise ValueError('Profile file MCU code is invalid.')
    plan = prepare_profile(fqbn, profile, data['device_id'])
    for field in ('fqbn', 'mcu', 'mcu_code', 'app_start', 'app_size'):
        if plan.get(field) != data.get(field):
            raise ValueError('Profile file no longer matches the selected board memory layout.')
    # Persisted readiness is never accepted: this API always returns unavailable.
    if plan.get('adapter_ready') is not False or plan.get('production_ready') is not False:
        raise ValueError('Owner access adapter is not production-ready.')
    return plan


_OWNER_RECOVERY_PROFILE_FIELDS = {
    'schema_version', 'recovery_layout_id', 'fqbn', 'mcu', 'mcu_code', 'device_id',
    'physical_flash_size', 'physical_flash_known', 'user_slot', 'app_start', 'app_size',
}


def owner_recovery_profile_artifact(plan):
    """Serialize the exact nonsecret v2 recovery layout, never readiness state."""
    if not isinstance(plan, dict) or plan.get('schema_version') != 2 or plan.get('status') != 'adapter_unavailable':
        raise ValueError('No validated v2 recovery profile is available.')
    return {key: plan[key] for key in _OWNER_RECOVERY_PROFILE_FIELDS}


def revalidate_owner_recovery_profile_artifact(data, fqbn, profile):
    """Re-resolve imported v2 layout against the current FQBN and known flash size."""
    if not isinstance(data, dict) or set(data) != _OWNER_RECOVERY_PROFILE_FIELDS:
        raise ValueError('Recovery profile fields are invalid.')
    if type(data.get('schema_version')) is not int or data['schema_version'] != 2 or data.get('fqbn') != fqbn:
        raise ValueError('Recovery profile does not match the selected board.')
    if not isinstance(data.get('device_id'), str) or len(data['device_id']) != 64:
        raise ValueError('Owner configuration ID is invalid.')
    try:
        raw_id = bytes.fromhex(data['device_id'])
    except ValueError:
        raise ValueError('Owner configuration ID is invalid.')
    if len(raw_id) != 32 or not any(raw_id):
        raise ValueError('Owner configuration ID is invalid.')
    if data.get('physical_flash_known') is not True:
        raise ValueError('Recovery profile must bind a known physical flash size.')
    if data.get('user_slot') is not None and type(data.get('user_slot')) is not int:
        raise ValueError('Recovery slot must be an integer or null.')
    plan = prepare_recovery_profile(fqbn, profile, data['device_id'],
                                    data['recovery_layout_id'], data['user_slot'])
    for field in _OWNER_RECOVERY_PROFILE_FIELDS:
        if plan.get(field) != data.get(field):
            raise ValueError('Recovery profile no longer matches the current secure layout.')
    if plan.get('adapter_ready') is not False or plan.get('production_ready') is not False:
        raise ValueError('Imported recovery readiness state is never accepted.')
    return plan


def recovery_erase_ranges(plan, fqbn, profile):
    """Return exact affected ranges after rebuilding the canonical v2 plan."""
    if not isinstance(plan, dict) or plan.get('schema_version') != 2:
        raise ValueError('Для подтверждения нужен профиль secure recovery версии 2.')
    canonical = prepare_recovery_profile(fqbn, profile, plan.get('device_id'),
        plan.get('recovery_layout_id'), plan.get('user_slot'))
    fields = ('fqbn', 'architecture', 'mcu', 'mcu_code', 'device_id', 'recovery_layout_id',
              'physical_flash_size', 'physical_flash_known', 'user_slot', 'app_start', 'app_size')
    if any(plan.get(field) != canonical.get(field) for field in fields):
        raise ValueError('Профиль стирания не совпадает с канонической разметкой текущей платы.')
    if canonical['architecture'] == 'stm32':
        app_start = canonical['app_start']
        app_size = canonical['app_size']
        return ('Приложение', 'Staging'), ((app_start, app_size), (app_start + app_size, app_size)), \
            'Recovery и конфигурация владельца сохраняются.'
    _model, _flash_size, slot0_start, slot_size = ESP_RECOVERY_LAYOUTS[canonical['recovery_layout_id']]
    return ('OTA slot 0', 'OTA slot 1'), ((slot0_start, slot_size),
        (slot0_start + slot_size, slot_size)), 'Factory recovery и конфигурация владельца сохраняются.'


def build_owner_string_prompt_body(app, parent, prompt, show=None):
    """Build prompt widgets, then add the editor's RU-layout shortcut bindtags."""
    tk.Label(parent, text=prompt, bg=PANEL, fg=FG, anchor='w', justify='left',
             wraplength=520).pack(fill='x', padx=14, pady=(12, 8))
    entry = ttk.Entry(parent, show=show or '')
    entry.pack(fill='x', padx=14, pady=(0, 12))
    return entry


class _OwnerPrompt(simpledialog.Dialog):
    """Shared editor themed shell for small owner/recovery prompts."""
    prompt_title = ''
    prompt_description = ''
    accept_text = 'Принять'

    def body(self, master):
        self.configure(bg=PANEL)
        self._body_frame = master
        master.configure(bg=PANEL)
        dialog_header(master, self.prompt_title or self.title(), self.prompt_description, compact=True)
        self.form = dialog_body(master)
        initial_focus = self.build_form(self.form)
        self.app.install_shortcuts(self)
        self.app.after_idle(center_dialog, self, self.parent)
        return initial_focus

    def build_form(self, master):
        raise NotImplementedError

    def buttonbox(self):
        self._body_frame.pack_configure(fill='both', expand=True, padx=0, pady=0)
        footer = dialog_footer(self)
        row = tk.Frame(footer, bg=PANEL)
        row.pack(side='right')
        ttk.Button(row, text='Отмена', command=self.cancel, style='Quiet.TButton').pack(
            side='right', padx=(CONTROL_GAP, 0))
        ttk.Button(row, text=self.accept_text, command=self.ok, style='Accent.TButton').pack(side='right')
        # The form gets shortcuts synchronously in body(); apply them again now
        # so the buttons created by this method are included as well.
        self.app.install_shortcuts(self)
        self.bind('<Return>', self.ok)
        self.bind('<Escape>', self.cancel)
        self.protocol('WM_DELETE_WINDOW', self.cancel)


class OwnerStringPrompt(_OwnerPrompt):
    """A masked optional prompt that inherits editor copy/paste shortcuts."""
    prompt_title = 'Ввод значения'
    accept_text = 'Готово'

    def __init__(self, app, parent, title, prompt, show=None):
        self.app = app
        self.prompt_title = title
        self.prompt = prompt
        self.mask = show
        self.result = None
        super().__init__(parent, title)

    def build_form(self, master):
        self.entry = build_owner_string_prompt_body(self.app, master, self.prompt, self.mask)
        return self.entry

    def apply(self):
        self.result = self.entry.get()


def ask_owner_string(app, parent, title, prompt, show=None):
    return OwnerStringPrompt(app, parent, title, prompt, show=show).result


class RecoveryProfilePrompt(_OwnerPrompt):
    """Readonly layout and slot choices bound to the current MCU/known flash size."""
    prompt_title = 'Профиль secure recovery'
    prompt_description = 'Разметка, доступная для текущей платы и известного объёма памяти.'
    accept_text = 'Создать профиль'
    def __init__(self, app, parent, fqbn, profile):
        self.app = app
        self.fqbn = fqbn
        self.profile = profile
        self.result = None
        super().__init__(parent, 'Профиль secure recovery')

    def _available_layouts(self):
        architecture = str(self.profile.get('architecture') or '').casefold()
        model = str(self.profile.get('mcu') or '').casefold().replace('-', '').replace('_', '')
        flash = (self.profile.get('memory') or {}).get('flash') or {}
        size = flash.get('maximum') or flash.get('size')
        if flash.get('known') is not True or type(size) is not int:
            return []
        if architecture == 'stm32' and model in ('stm32f407', 'stm32f407xx'):
            table = STM_RECOVERY_LAYOUTS
        elif architecture == 'esp32':
            table = ESP_RECOVERY_LAYOUTS
        else:
            return []
        options = []
        for layout_id, layout in table.items():
            if architecture == 'stm32':
                physical_size, _start, _capacity = layout
                mcu_match = True
            else:
                layout_model, physical_size, _start, _capacity = layout
                mcu_match = layout_model == model
            if mcu_match and physical_size == size:
                options.append(layout_id)
        return options

    def build_form(self, master):
        options = self._available_layouts()
        tk.Label(master, text='Разметка, доступная для текущей платы:', bg=PANEL, fg=FG,
                 anchor='w').grid(row=0, column=0, sticky='w', padx=(0, 8), pady=5)
        self.layout = ttk.Combobox(master, values=options, state='readonly', width=34)
        self.layout.grid(row=0, column=1, sticky='ew', pady=5)
        if options:
            self.layout.current(0)
        tk.Label(master, text='Пользовательский OTA slot (ESP):', bg=PANEL, fg=FG,
                 anchor='w').grid(row=1, column=0, sticky='w', padx=(0, 8), pady=5)
        self.slot = ttk.Combobox(master, values=('0', '1'), state='readonly', width=8)
        self.slot.grid(row=1, column=1, sticky='w', pady=5)
        self.slot.current(0)
        tk.Label(master, text='ID конфигурации владельца (32 байта, hex):', bg=PANEL, fg=FG,
                 anchor='w').grid(row=2, column=0, sticky='w', padx=(0, 8), pady=5)
        self.device_id = ttk.Entry(master, width=66)
        self.device_id.grid(row=2, column=1, sticky='ew', pady=5)
        master.grid_columnconfigure(1, weight=1)
        self.slot.bind('<<ComboboxSelected>>', lambda _event: self._refresh_slot_state())
        self._refresh_slot_state()
        return self.layout

    def _refresh_slot_state(self):
        layout_id = self.layout.get()
        is_esp = layout_id.startswith(('esp32-recovery-', 'esp32c3-recovery-'))
        self.slot.configure(state='readonly' if is_esp else 'disabled')

    def validate(self):
        layout_id = self.layout.get()
        device_id = self.device_id.get().strip()
        try:
            raw = bytes.fromhex(device_id)
        except ValueError:
            raw = b''
        if not layout_id or len(raw) != 32 or not any(raw):
            messagebox.showerror('Профиль secure recovery',
                'Выберите доступную разметку и введите 32-байтовый ID владельца.', parent=self)
            return False
        is_esp = layout_id.startswith(('esp32-recovery-', 'esp32c3-recovery-'))
        self.result = (layout_id, device_id, int(self.slot.get()) if is_esp else None)
        return True


class RecoverySettingsPrompt(_OwnerPrompt):
    """Prefilled nonsecret mTLS endpoint settings; it never collects passwords."""
    prompt_title = 'Настройки recovery-сервиса'
    prompt_description = 'Локальные параметры защищённого соединения recovery-сервиса.'
    accept_text = 'Сохранить'
    def __init__(self, app, parent, current):
        self.app = app
        self.current = dict(current)
        self.result = None
        super().__init__(parent, 'Настройки recovery-сервиса')

    def build_form(self, master):
        rows = [('transport', 'Транспорт:'), ('host', 'Адрес (IP или DNS):'), ('port', 'Порт TLS:'),
                ('serial_port', 'COM-порт (UART):'), ('serial_baud', 'Скорость UART:'),
                ('device_ca_path', 'Файл CA сертификата:'),
                ('server_cert_sha256', 'Закреплённый SHA-256 сертификата сервера:')]
        self.entries = {}
        for index, (key, label_text) in enumerate(rows):
            tk.Label(master, text=label_text, bg=PANEL, fg=FG, anchor='w').grid(
                row=index, column=0, sticky='w', padx=(0, 8), pady=5)
            if key == 'transport':
                entry = ttk.Combobox(master, width=18, state='readonly', values=('tcp', 'uart'))
            elif key == 'serial_baud':
                entry = ttk.Combobox(master, width=18, state='readonly',
                                     values=('9600', '19200', '38400', '57600', '115200',
                                             '230400', '460800', '921600'))
            else:
                entry = ttk.Entry(master, width=58)
            if key in ('transport', 'serial_baud'):
                entry.set(str(self.current.get(key, 'tcp' if key == 'transport' else 115200)))
            else:
                entry.insert(0, str(self.current.get(key, '')))
            entry.grid(row=index, column=1, sticky='ew', pady=5)
            self.entries[key] = entry
        self.entries['port'].configure(width=12)
        browse = ttk.Button(master, text='Выбрать…', command=self._browse_ca)
        browse.grid(row=5, column=2, padx=(CONTROL_GAP, 0), pady=5)
        self.entries['transport'].bind('<<ComboboxSelected>>', self._transport_changed)
        self._transport_changed()
        master.grid_columnconfigure(1, weight=1)
        return self.entries['host']

    def _transport_changed(self, _event=None):
        tcp = self.entries['transport'].get() == 'tcp'
        state = 'normal' if tcp else 'disabled'
        self.entries['host'].configure(state=state)
        self.entries['port'].configure(state=state)

    def _browse_ca(self):
        filename = filedialog.askopenfilename(parent=self, title='Выберите CA сертификат recovery-сервиса',
            filetypes=[('Сертификаты PEM', '*.pem *.crt *.cer'), ('Все файлы', '*.*')])
        if filename:
            self.entries['device_ca_path'].delete(0, 'end')
            self.entries['device_ca_path'].insert(0, filename)

    def validate(self):
        values = {key: entry.get().strip() for key, entry in self.entries.items()}
        try:
            values['serial_baud'] = int(values['serial_baud'])
            bytes.fromhex(values['server_cert_sha256'])
            if values['transport'] == 'tcp':
                values['port'] = int(values['port'])
            else:
                values['port'] = int(values['port']) if values['port'].isdigit() else 4433
        except (ValueError, TypeError):
            messagebox.showerror('Настройки recovery', 'Порт должен быть числом, отпечаток — hex SHA-256.', parent=self)
            return False
        transport_ok = (values['transport'] == 'tcp' and values['host'] and 1 <= values['port'] <= 65535)
        if values['transport'] == 'uart':
            transport_ok = (re.fullmatch(r'COM(?:[1-9][0-9]{0,2})', values['serial_port'].upper()) is not None and
                            values['serial_baud'] in (9600, 19200, 38400, 57600, 115200,
                                                     230400, 460800, 921600))
            values['serial_port'] = values['serial_port'].upper()
        if (not transport_ok or values['transport'] not in ('tcp', 'uart') or
                not values['device_ca_path'] or len(values['server_cert_sha256']) != 64):
            messagebox.showerror('Настройки recovery', 'Проверьте транспорт, адрес/COM, порт/скорость, CA и SHA-256 pin.', parent=self)
            return False
        self.result = values
        return True


class OwnerAccessPanel(tk.Frame):
    """Protection-tab controls for an explicitly optional software module."""

    def __init__(self, parent, manager):
        super().__init__(parent, bg=PANEL)
        self.manager = manager
        self.app = manager.app
        self.profile = manager.profile
        self.fqbn = manager.fqbn
        self.prepared_profile = None
        self.recovery_profile = None
        self._recovery_ready_ui = False
        self._recovery_rights_ui = 0
        self.identity_dir = None
        self.owner_certificate_path = None
        self.recovery_settings = self._load_recovery_settings()
        self._action_queue = queue.Queue()
        self._action_pending = False
        self._action_token = 0
        self._poll_job = None
        self.status_var = tk.StringVar(self, value=translate_ui_text('Аппаратная защита неизвестна и не включалась.'))
        self.enabled_var = tk.BooleanVar(value=get_settings(self.app.config_data).get('enabled', False))

        self.title_label = self.app.label(self, 'Доступ владельца (дополнительная опция)',
                                          font=FONT_STRONG, fg=FG)
        self.title_label.pack(anchor='w', pady=(10, 3))
        self.app.label(
            self,
            'Экспериментальные средства recovery для отдельных совместимых плат. Чтение и стирание требуют отдельно подготовленного и проверенного сервиса; аппаратная защита остаётся неизвестной. '
            'Поддерживаются только точные MCU ESP32, ESP32-C3 и STM32F407. Обычная загрузка прошивок остаётся отдельной функцией.',
            font=FONT_SMALL, fg=MUTED, wraplength=900, justify='left'
        ).pack(fill='x', anchor='w', pady=(0, 6))

        self.enable_check = ttk.Checkbutton(
            self, text='Включить локальные инструменты дополнительной защиты',
            variable=self.enabled_var, command=self._toggle_enabled)
        self.enable_check.pack(anchor='w', pady=(0, 6))

        self.actions = tk.Frame(self, bg=PANEL)
        self.actions.pack(fill='x', pady=(0, 6))
        self.provision_action_row = tk.Frame(self.actions, bg=PANEL)
        self.provision_action_row.pack(fill='x')
        self.action_row_one = tk.Frame(self.actions, bg=PANEL)
        self.action_row_one.pack(fill='x')
        self.action_row_two = tk.Frame(self.actions, bg=PANEL)
        self.action_row_two.pack(fill='x')
        self.action_row_three = tk.Frame(self.actions, bg=PANEL)
        self.action_row_three.pack(fill='x')
        self.prepare_button = ttk.Button(self.action_row_one, text='Подготовить профиль устройства…',
                                         command=self.prepare_device_profile)
        self.prepare_button.pack(side='left', padx=(0, 6))
        self.provision_button = ttk.Button(self.provision_action_row, text='Мастер первоначальной подготовки…',
                                           command=self.open_provisioning_wizard)
        self.provision_button.pack(side='left', padx=(0, 6))
        self.prepare_recovery_button = ttk.Button(self.action_row_one, text='Профиль secure recovery…',
                                                  command=self.prepare_recovery_device_profile)
        self.prepare_recovery_button.pack(side='left', padx=(0, 6))
        self.save_profile_button = ttk.Button(self.action_row_one, text='Сохранить профиль…',
                                              command=self.save_owner_profile)
        self.save_profile_button.pack(side='left', padx=(0, 6))
        self.load_profile_button = ttk.Button(self.action_row_one, text='Открыть профиль…',
                                              command=self.load_owner_profile)
        self.load_profile_button.pack(side='left', padx=(0, 6))
        self.identity_button = ttk.Button(self.action_row_two, text='Создать ключ владельца…',
                                          command=self.create_owner_identity)
        self.identity_button.pack(side='left', padx=(0, 6))
        self.select_identity_button = ttk.Button(self.action_row_two, text='Выбрать существующий ключ…',
                                                 command=self.select_owner_identity)
        self.select_identity_button.pack(side='left', padx=(0, 6))
        self.sign_button = ttk.Button(self.action_row_two, text='Подписать экспортированный BIN…',
                                      command=self.sign_exported_image)
        self.sign_button.pack(side='left')
        self.save_recovery_profile_button = ttk.Button(self.action_row_three,
            text='Сохранить профиль secure recovery…', command=self.save_recovery_profile)
        self.save_recovery_profile_button.pack(side='left', padx=(0, 6))
        self.load_recovery_profile_button = ttk.Button(self.action_row_three,
            text='Открыть профиль secure recovery…', command=self.load_recovery_profile)
        self.load_recovery_profile_button.pack(side='left')

        self.device_actions = tk.Frame(self, bg=PANEL)
        self.device_actions.pack(fill='x', pady=(0, 6))
        self.device_action_row_one = tk.Frame(self.device_actions, bg=PANEL)
        self.device_action_row_one.pack(fill='x')
        self.device_action_row_two = tk.Frame(self.device_actions, bg=PANEL)
        self.device_action_row_two.pack(fill='x')
        self.recovery_settings_button = ttk.Button(self.device_action_row_one, text='Настройки recovery…',
                                                   command=self.configure_recovery)
        self.recovery_settings_button.pack(side='left', padx=(0, 6))
        self.read_button = ttk.Button(self.device_action_row_one, text='Прочитать приложение', state='disabled',
                                      command=self.read_recovery_application)
        self.read_button.pack(side='left', padx=(0, 6))
        self.recovery_status_button = ttk.Button(self.device_action_row_one, text='Статус recovery',
                                                 state='disabled', command=self.check_recovery_status)
        self.recovery_status_button.pack(side='left', padx=(0, 6))
        self.erase_button = ttk.Button(self.device_action_row_two, text='Стереть приложение', state='disabled',
                                       command=self.erase_recovery_application)
        self.erase_button.pack(side='left', padx=(0, 6))
        self.upload_button = ttk.Button(self.device_action_row_two, text='Отправить на устройство', state='disabled')
        self.upload_button.pack(side='left')

        self.status_label = self.app.label(self, '', textvariable=self.status_var,
                                           font=FONT_SMALL, fg=MUTED, wraplength=900, justify='left')
        self.status_label.pack(anchor='w', fill='x')
        self._refresh_state()

    def _load_recovery_settings(self):
        stored = self.app.config_data.get('owner_recovery_connection')
        defaults = {'transport': 'tcp', 'host': '', 'port': 4433, 'serial_port': '',
                    'serial_baud': 115200, 'device_ca_path': '', 'server_cert_sha256': ''}
        allowed = set(defaults)
        if not isinstance(stored, dict) or not set(stored).issubset(allowed) or not {
                'host', 'port', 'device_ca_path', 'server_cert_sha256'}.issubset(stored):
            return defaults
        if (not isinstance(stored.get('host'), str) or type(stored.get('port')) is not int or
                stored.get('transport', 'tcp') not in ('tcp', 'uart') or
                not isinstance(stored.get('serial_port', ''), str) or
                type(stored.get('serial_baud', 115200)) is not int or
                not isinstance(stored.get('device_ca_path'), str) or
                not isinstance(stored.get('server_cert_sha256'), str)):
            return defaults
        return dict(defaults, **stored)

    def configure_recovery(self):
        if not self.enabled_var.get():
            return
        values = RecoverySettingsPrompt(self.app, self, self.recovery_settings).result
        if values is None:
            return
        try:
            _persist_owner_recovery_connection(self.app, values)
        except Exception as exc:
            self._set_error_status('Не удалось сохранить настройки: ', self._safe_error(exc))
            return
        self.recovery_settings = values
        self._recovery_ready_ui = False
        self._refresh_state()
        self._set_status('Настройки сервиса сохранены без пароля. Подключение не выполнялось.')

    def _recovery_credentials(self):
        if not self.enabled_var.get() or not self._context_matches() or not self.recovery_profile:
            return None
        if not self.identity_dir:
            self._set_status('Сначала выберите ключ владельца.')
            return None
        settings = self.recovery_settings
        endpoint_ok = settings.get('host') if settings.get('transport') == 'tcp' else settings.get('serial_port')
        if not endpoint_ok or not settings.get('device_ca_path') or not settings.get('server_cert_sha256'):
            self._set_status('Сначала задайте транспорт/endpoint, CA и закреплённый сертификат.')
            return None
        password = ask_owner_string(self.app, self, 'Пароль ключа владельца',
                                    'Введите пароль закрытого ключа для mTLS:', show='*')
        if password is None:
            return None
        return password

    def read_recovery_application(self):
        if self._recovery_ready_ui and not self._recovery_rights_ui & 1:
            self._set_status('Текущий статус recovery не разрешает чтение приложения.')
            return
        if not self._recovery_ready_ui:
            self._set_status('Сначала вручную проверьте готовность recovery; статус будет перепроверен перед чтением.')
            return
        password = self._recovery_credentials()
        if password is None:
            return
        self._recovery_ready_ui = False
        self._refresh_state()
        output = filedialog.asksaveasfilename(parent=self, title='Сохранить дамп приложения',
                    defaultextension='.bin', filetypes=[('BIN', '*.bin'), ('Все файлы', '*.*')])
        if not output:
            return
        client = OwnerAccessClient(self.identity_dir, self.recovery_settings['device_ca_path'],
                                   self.recovery_settings['server_cert_sha256'])
        secret = [password]
        self._run_local_worker('Подключение и чтение recovery…',
            lambda: self._read_operation(client, secret, output),
            lambda result: self._set_status('Дамп прочитан с подтверждённого сервиса: %s (%s байт).',
                                             result['path'], result['size']), device_io=True)

    def _read_operation(self, client, secret, output):
        try:
            return client.read_application(self.recovery_profile, secret[0],
                self.recovery_settings['host'], self.recovery_settings['port'], output,
                self.recovery_settings['transport'], self.recovery_settings['serial_port'],
                self.recovery_settings['serial_baud'])
        finally:
            secret[0] = None

    def check_recovery_status(self):
        password = self._recovery_credentials()
        if password is None:
            return
        self._recovery_ready_ui = False
        client = OwnerAccessClient(self.identity_dir, self.recovery_settings['device_ca_path'],
                                   self.recovery_settings['server_cert_sha256'])
        secret = [password]
        self._run_local_worker('Проверка recovery по mTLS…',
            lambda: self._status_operation(client, secret), self._show_recovery_status, device_io=True)

    def _status_operation(self, client, secret):
        try:
            return client.recovery_status(self.recovery_profile, secret[0],
                self.recovery_settings['host'], self.recovery_settings['port'],
                self.recovery_settings['transport'], self.recovery_settings['serial_port'],
                self.recovery_settings['serial_baud'])
        finally:
            secret[0] = None

    def _show_recovery_status(self, result):
        self._recovery_ready_ui = bool(result.get('ready_for_service'))
        self._recovery_rights_ui = result.get('supported_rights', 0) if self._recovery_ready_ui else 0
        self._refresh_state()
        rights_text = ('режим ремонта: разрешено только стирание' if self._recovery_ready_ui and
                       self._recovery_rights_ui == 2 else '')
        readiness = translate_ui_text('подтверждена' if result['ready_for_service'] else 'не подтверждена')
        self._set_status('Recovery readiness: %s; boot_state=%s; MCU=%s; ID=%s; область %s + %s. '
            'Флаги аппаратной защиты: read protection=%s, external mass-erase blocked=%s. %s '
            'Статус сервиса не является независимым доказательством аппаратной защиты.',
            readiness, result['boot_state'], result['mcu_code'], result['device_id'],
            _hex(result['app_start']), result['app_size'], result['hardware_read_protection_observed'],
            result['external_erase_blocked_observed'], translate_ui_text(rights_text))

    def erase_recovery_application(self):
        if self._recovery_ready_ui and not self._recovery_rights_ui & 2:
            self._set_status('Текущий статус recovery не разрешает стирание приложения.')
            return
        if not self._recovery_ready_ui:
            self._set_status('Сначала вручную проверьте готовность recovery; статус будет перепроверен перед стиранием.')
            return
        plan = self.recovery_profile
        try:
            labels, ranges, retained = recovery_erase_ranges(plan, self.fqbn, self.profile)
        except Exception as exc:
            self._set_status('Нельзя подтвердить стирание: профиль разметки не подтверждён (%s).',
                             translate_ui_text(self._safe_error(exc)))
            return
        password = self._recovery_credentials()
        if password is None:
            return
        self._recovery_ready_ui = False
        self._refresh_state()
        affected = '\n'.join('%s: %s + %s байт' % (label, _hex(start), size)
                             for label, (start, size) in zip(labels, ranges))
        target = 'оба пользовательских OTA слота' if plan['architecture'] == 'esp32' else 'приложение и staging'
        confirm = messagebox.askyesno('Подтвердите стирание',
            'Стереть %s устройства %s, MCU %s?\n%s\n%s\n\n' %
            (target, plan.get('device_id'), plan.get('mcu'), affected, retained) +
            'Стирание необратимо и будет отправлено только один раз.', parent=self, icon='warning')
        if not confirm:
            self._refresh_state()
            return
        client = OwnerAccessClient(self.identity_dir, self.recovery_settings['device_ca_path'],
                                   self.recovery_settings['server_cert_sha256'])
        secret = [password]
        self._run_local_worker('Стирание приложения recovery…',
            lambda: self._erase_operation(client, secret),
            lambda result: self._set_status('Стирание и readback FF подтверждены сервисом для устройства %s.',
                                             result['device_id']), device_io=True)

    def _erase_operation(self, client, secret):
        try:
            return client.erase_application(self.recovery_profile, secret[0],
                self.recovery_settings['host'], self.recovery_settings['port'],
                self.recovery_settings['transport'], self.recovery_settings['serial_port'],
                self.recovery_settings['serial_baud'])
        finally:
            secret[0] = None

    def _toggle_enabled(self):
        enabled = bool(self.enabled_var.get())
        previous_present = 'owner_access_enabled' in self.app.config_data
        previous = self.app.config_data.get('owner_access_enabled', False)
        try:
            persist_owner_access_enabled(self.app, enabled)
        except Exception as exc:
            if previous_present:
                self.app.config_data['owner_access_enabled'] = previous
            else:
                self.app.config_data.pop('owner_access_enabled', None)
            self.enabled_var.set(bool(previous))
            self._refresh_state()
            self._set_error_status('Не удалось сохранить настройку: ', self._safe_error(exc))
            return
        # The backend returns only the one allowed nonsecret setting.
        if not enabled:
            self.prepared_profile = None
            self.recovery_profile = None
            self._recovery_ready_ui = False
            self.identity_dir = None
            self.owner_certificate_path = None
        self._refresh_state()
        self._set_status('Локальные инструменты включены; защита устройства не включена.' if enabled else
                         'Локальные инструменты выключены; аппаратная защита не менялась.')

    def _refresh_state(self):
        state = 'normal' if self.enabled_var.get() and not self._action_pending else 'disabled'
        self.enable_check.configure(state='disabled' if self._action_pending else 'normal')
        for widget in (self.prepare_button, self.save_profile_button, self.load_profile_button,
                       self.prepare_recovery_button, self.identity_button, self.select_identity_button, self.sign_button):
            widget.configure(state=state)
        self.provision_button.configure(state=state)
        self.save_recovery_profile_button.configure(state=state if self.recovery_profile else 'disabled')
        self.load_recovery_profile_button.configure(state=state)
        device_state = 'normal' if self.enabled_var.get() and not self._action_pending else 'disabled'
        self.recovery_settings_button.configure(state=device_state)
        self.read_button.configure(state=device_state if self.recovery_profile and self.identity_dir and
                                   self._recovery_ready_ui and self._recovery_rights_ui & 1 else 'disabled')
        self.recovery_status_button.configure(state=device_state if self.recovery_profile and self.identity_dir else 'disabled')
        self.erase_button.configure(state=device_state if self.recovery_profile and self.identity_dir and
                                    self._recovery_ready_ui and self._recovery_rights_ui & 2 else 'disabled')
        self.upload_button.configure(state='disabled')

    def _context_matches(self):
        if not self.manager._context_matches():
            self._set_status('Изменились проект или плата. Закройте окно и откройте его снова.')
            return False
        return True

    def open_provisioning_wizard(self):
        """Open the local prepare-only wizard for the exact current board snapshot."""
        if not self.enabled_var.get() or self._action_pending or not self._context_matches():
            return
        if getattr(self, '_provisioning_dialog', None) is not None:
            try:
                if self._provisioning_dialog.winfo_exists():
                    self._provisioning_dialog.lift()
                    return
            except Exception:
                pass
        self._provisioning_dialog = OwnerProvisioningDialog(
            self.app, self.manager, on_apply=self._apply_provisioning_result,
            context_guard=lambda: bool(self.enabled_var.get() and not self._action_pending))

    def _apply_provisioning_result(self, result):
        """Import authenticated, public recovery metadata without connecting."""
        if not self._context_matches() or not isinstance(result, dict):
            return
        try:
            profile = revalidate_owner_recovery_profile_artifact(
                result.get('recovery_profile'), self.fqbn, self.profile)
            identity_dir = str(Path(result.get('owner_identity_dir') or '').resolve(strict=True))
            identity = inspect_identity(identity_dir)
            owner_pin = result.get('owner_cert_sha256')
            service_pin = result.get('server_cert_sha256')
            ca_candidate = Path(result.get('device_ca_path') or '')
            bundle_root = Path(result.get('bundle_root') or '').resolve(strict=True)
            if ca_candidate.is_symlink():
                raise ValueError('CA-файл комплекта не должен быть символической ссылкой.')
            ca_path = ca_candidate.resolve(strict=True)
            if (ca_path.parent != bundle_root or not ca_path.is_file() or
                    identity.get('owner_certificate_sha256') != owner_pin or
                    not isinstance(service_pin, str) or re.fullmatch(r'[0-9a-fA-F]{64}', service_pin) is None):
                raise ValueError('Сертификаты комплекта не совпадают с выбранной парой владельца.')
        except Exception as exc:
            self._set_status('Параметры комплекта не переданы в панель: %s', translate_ui_text(self._safe_error(exc)))
            return
        settings = {'transport': 'uart' if profile.get('mcu', '').casefold().startswith('stm32') else 'tcp',
                    'host': '', 'port': 4433, 'serial_port': '', 'serial_baud': 115200,
                    'device_ca_path': '', 'server_cert_sha256': ''}
        settings['device_ca_path'] = str(ca_path)
        settings['server_cert_sha256'] = service_pin.lower()
        try:
            _persist_owner_recovery_connection(self.app, settings)
        except Exception:
            self._set_status('Параметры CA/pin не сохранены; прежние настройки восстановлены.')
            return
        self.recovery_settings = settings
        self.identity_dir = identity_dir
        self.owner_certificate_path = identity.get('owner_certificate_path')
        self.recovery_profile = profile
        self._recovery_ready_ui = False
        self._recovery_rights_ui = 0
        self._refresh_state()
        self._set_status('Аутентифицированный профиль, owner certificate, CA и pin переданы в панель. Устройство не подключалось; готовность не установлена.')

    def prepare_recovery_device_profile(self):
        if not self.enabled_var.get() or not self._context_matches():
            return
        selected = RecoveryProfilePrompt(self.app, self, self.fqbn, self.profile).result
        if selected is None:
            return
        layout_id, device_id, slot = selected
        try:
            self.recovery_profile = prepare_recovery_profile(self.fqbn, self.profile, device_id, layout_id, slot)
        except Exception as exc:
            self.recovery_profile = None
            self._recovery_ready_ui = False
            self._refresh_state()
            self._set_error_status('Профиль secure recovery не подготовлен: ', self._safe_error(exc))
            return
        self._recovery_ready_ui = False
        self._refresh_state()
        self._set_status('Подготовлена отдельная разметка %s, ID %s, приложение %s + %s байт. '
                         'Готовность будет проверяться заново при каждой ручной операции.',
                         layout_id, self.recovery_profile['device_id'], _hex(self.recovery_profile['app_start']),
                         self.recovery_profile['app_size'])

    def save_recovery_profile(self):
        if not self.enabled_var.get() or not self.recovery_profile:
            self._set_status('Сначала подготовьте отдельный профиль secure recovery.')
            return
        filename = filedialog.asksaveasfilename(parent=self, title='Сохранить профиль secure recovery',
            defaultextension='.flprecovery.json', filetypes=[('Профиль recovery', '*.flprecovery.json'),
                                                               ('JSON', '*.json')])
        if not filename:
            return
        try:
            artifact = owner_recovery_profile_artifact(self.recovery_profile)
            Path(filename).write_text(json.dumps(artifact, ensure_ascii=False, indent=2), encoding='utf-8')
        except Exception as exc:
            self._set_error_status('Профиль secure recovery не сохранён: ', self._safe_error(exc))
            return
        self._set_status('Сохранён непарольный профиль разметки. Он не содержит ключ, readiness или статус устройства.')

    def load_recovery_profile(self):
        if not self.enabled_var.get() or not self._context_matches():
            return
        filename = filedialog.askopenfilename(parent=self, title='Открыть профиль secure recovery',
            filetypes=[('Профиль recovery', '*.flprecovery.json'), ('JSON', '*.json')])
        if not filename:
            return
        try:
            artifact = json.loads(Path(filename).read_text(encoding='utf-8'))
            plan = revalidate_owner_recovery_profile_artifact(artifact, self.fqbn, self.profile)
        except Exception as exc:
            self.recovery_profile = None
            self._recovery_ready_ui = False
            self._refresh_state()
            self._set_error_status('Профиль secure recovery не принят: ', self._safe_error(exc))
            return
        self.recovery_profile = plan
        self._recovery_ready_ui = False
        self._refresh_state()
        self._set_status('Профиль secure recovery заново сопоставлен с текущими MCU и Flash. '
                         'Готовность сервиса и устройства не импортируется.')

    def _set_status(self, template, *args):
        self.status_var.set(translate_ui_text(str(template), *args))

    def _set_error_status(self, prefix, details):
        self.status_var.set(translate_ui_text(prefix) + translate_ui_text(details))

    @staticmethod
    def _safe_error(error, secret=None):
        # Backend worker exceptions have a deliberate, sanitized `.message`;
        # never expose subprocess stderr or reprs that could contain secrets.
        text = getattr(error, 'message', None) or 'операция отклонена проверкой безопасности'
        if secret:
            text = text.replace(secret, '[скрыто]')
        return text

    def _run_local_worker(self, label, operation, on_success, device_io=False):
        self._action_pending = True
        self._action_token += 1
        token = self._action_token
        self._pending_success = on_success
        self._refresh_state()
        detail = (' Явный сетевой запрос к настроенному recovery-сервису.' if device_io else
                  ' Локальная операция; подключения к устройству нет.')
        self.status_var.set(translate_ui_text(label) + translate_ui_text(detail))

        def worker():
            try:
                value = operation()
                self._action_queue.put((token, value, None))
            except Exception as exc:
                self._action_queue.put((token, None, self._safe_error(exc)))

        threading.Thread(target=worker, name='FLP2 owner-access local operation', daemon=True).start()
        self._poll_job = self.after(75, self._poll_local_worker)

    def _poll_local_worker(self):
        self._poll_job = None
        if not self.winfo_exists():
            return
        try:
            token, value, error = self._action_queue.get_nowait()
        except queue.Empty:
            self._poll_job = self.after(75, self._poll_local_worker)
            return
        if token != self._action_token:
            return
        self._action_pending = False
        self._refresh_state()
        if error:
            self._set_error_status('Локальная операция не выполнена: ', error)
            return
        self._local_worker_success(value)

    def destroy(self):
        """Cancel Tk polling if the parent dialog closes during a local task."""
        job = self._poll_job
        self._poll_job = None
        if job is not None:
            try:
                self.after_cancel(job)
            except tk.TclError:
                pass
        super().destroy()

    def _local_worker_success(self, value):
        """Overridden by the caller's pending completion callback."""
        callback = getattr(self, '_pending_success', None)
        self._pending_success = None
        if callback:
            callback(value)

    def prepare_device_profile(self):
        if not self.enabled_var.get():
            return
        if not self._context_matches():
            return
        device_id = ask_owner_string(
            self.app, self, 'Идентификатор устройства',
            'Введите 32-байтовый ID конфигурации владельца в hex. Он должен совпасть с ID в прошивке; это не заводской UID, не COM-порт и не автоматически считанный ID.')
        if device_id is None:
            return
        try:
            result = prepare_profile(self.fqbn, self.profile, device_id)
        except Exception as exc:
            self.prepared_profile = None
            if type(exc).__name__ == 'UnsupportedProfile':
                self._set_status('Для выбранного точного FQBN адаптер дополнительного доступа владельца не поддерживается.')
            else:
                self._set_error_status('Профиль не подготовлен: ', self._safe_error(exc))
            return
        self.prepared_profile = result
        adapter = 'доступен' if result.get('adapter_ready') else 'не готов'
        production = 'готов' if result.get('production_ready') else 'не готов'
        reasons = '; '.join(translate_ui_text(str(item)) for item in result.get('reasons', []))
        self._set_status(
            'Профиль подготовлен локально для %s, MCU %s, диапазон %s + %s байт. '
            'Адаптер: %s; производственная готовность: %s. Аппаратная защита неизвестна и не включалась. %s',
            result.get('fqbn'), result.get('mcu_code'), _hex(result.get('app_start')),
            result.get('app_size'), translate_ui_text(adapter), translate_ui_text(production), reasons)


    def save_owner_profile(self):
        if not self.enabled_var.get() or not self._context_matches():
            return
        if not self.prepared_profile:
            self._set_status('Сначала подготовьте профиль точного устройства.')
            return
        filename = filedialog.asksaveasfilename(
            parent=self, title='Сохранить профиль владельца', defaultextension='.flpowner.json',
            filetypes=[('Профиль FLP2', '*.flpowner.json'), ('JSON', '*.json')])
        if not filename:
            return
        try:
            data = owner_profile_artifact(dict(self.prepared_profile, schema_version=1))
            Path(filename).write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding='utf-8')
        except Exception as exc:
            self._set_error_status('Профиль не сохранён: ', self._safe_error(exc))
            return
        self._set_status('Локальный профиль сохранён. Он не содержит пароль, ключ или состояние защиты устройства.')

    def load_owner_profile(self):
        if not self.enabled_var.get() or not self._context_matches():
            return
        filename = filedialog.askopenfilename(
            parent=self, title='Открыть профиль владельца',
            filetypes=[('Профиль FLP2', '*.flpowner.json'), ('JSON', '*.json')])
        if not filename:
            return
        try:
            data = json.loads(Path(filename).read_text(encoding='utf-8'))
            plan = revalidate_owner_profile_artifact(data, self.fqbn, self.profile)
        except Exception as exc:
            self.prepared_profile = None
            self._set_error_status('Профиль не загружен: ', self._safe_error(exc))
            return
        self.prepared_profile = plan
        self._set_status('Профиль повторно проверен для текущего FQBN и разметки. '
                         'Адаптер не готов; аппаратная защита неизвестна и не включалась.')

    def create_owner_identity(self):
        if not self.enabled_var.get() or not self._context_matches():
            return
        identity_dir = filedialog.askdirectory(parent=self, title='Выберите локальную папку для ключа владельца')
        if not identity_dir:
            return
        password = ask_owner_string(self.app, self, 'Пароль ключа владельца',
                                    'Задайте пароль для закрытого ключа (не менее 12 символов):', show='*')
        if password is None:
            return
        confirmation = ask_owner_string(self.app, self, 'Подтверждение пароля',
                                        'Введите пароль ещё раз:', show='*')
        if confirmation is None:
            return
        if len(password) < 12:
            self._set_status('Пароль ключа должен содержать не менее 12 символов; ключ не создан.')
            return
        if password != confirmation:
            self._set_status('Пароли не совпадают; ключ не создан.')
            return
        secret = [password]
        password = None
        confirmation = None

        def create():
            try:
                return generate_identity(identity_dir, secret[0])
            finally:
                secret[0] = None

        self._run_local_worker('Создание ключа владельца…', create,
                               lambda result: self._identity_created(identity_dir, result))

    def _identity_created(self, identity_dir, result):
        self.identity_dir = str(Path(identity_dir).resolve())
        self.owner_certificate_path = result.get('owner_certificate_path')
        self._recovery_ready_ui = False
        self._refresh_state()
        fingerprint = result.get('owner_certificate_sha256') or translate_ui_text('не указан')
        self._set_status('Ключ владельца создан в выбранной папке и защищён паролем. '
                         'Отпечаток сертификата: %s. Аппаратная защита неизвестна и не включалась.', fingerprint)

    def select_owner_identity(self):
        if not self.enabled_var.get() or not self._context_matches():
            return
        identity_dir = filedialog.askdirectory(parent=self, title='Выберите папку существующего ключа владельца')
        if not identity_dir:
            return
        self._run_local_worker(
            'Проверка публичного сертификата…', lambda: inspect_identity(identity_dir),
            lambda identity: self._identity_selected(identity_dir, identity))

    def _identity_selected(self, identity_dir, identity):
        self.identity_dir = str(Path(identity_dir).resolve())
        self.owner_certificate_path = identity.get('owner_certificate_path')
        self._recovery_ready_ui = False
        self._refresh_state()
        self._set_status('Открыт существующий публичный сертификат владельца (%s). '
                         'Перед подписью соответствие ключа проверяется по введённому паролю.',
                         identity.get('owner_certificate_sha256') or translate_ui_text('отпечаток не указан'))

    def sign_exported_image(self):
        if not self.enabled_var.get() or not self._context_matches():
            return
        if not self.prepared_profile:
            self._set_status('Сначала подготовьте профиль точного устройства.')
            return
        if not self.identity_dir:
            self._set_status('Сначала создайте ключ владельца или выберите существующий.')
            return
        folder = filedialog.askdirectory(parent=self, title='Выберите папку экспорта FLP2')
        if not folder:
            return
        try:
            package = inspect_package(folder, self.profile, self.manager.policy, mode='wired')
        except Exception as exc:
            self._set_error_status('Экспорт не принят: ', self._safe_error(exc))
            return
        if not package.get('ok') or package.get('fqbn') != self.fqbn:
            self._set_status('Экспорт не прошёл проверку или не совпадает с точным FQBN.')
            return
        bin_records = [item for item in package.get('files', [])
                       if item.get('role') == 'application' and item.get('extension', '').casefold() == '.bin']
        if len(bin_records) != 1 or not bin_records[0].get('sha256') or not isinstance(bin_records[0].get('size'), int):
            self._set_status('В экспорте должен быть ровно один проверенный BIN приложения.')
            return
        selected_record = bin_records[0]
        image_path = selected_record.get('path')
        default_output = str(Path(image_path).with_suffix('.flpimg'))
        output_path = filedialog.asksaveasfilename(
            parent=self, title='Сохранить подписанный образ', initialfile=Path(default_output).name,
            initialdir=str(Path(default_output).parent), defaultextension='.flpimg',
            filetypes=[('Подписанный образ FLP2', '*.flpimg'), ('Все файлы', '*.*')])
        if not output_path:
            return
        if Path(output_path).resolve() == Path(image_path).resolve():
            self._set_status('Файл результата должен отличаться от исходного BIN.')
            return
        firmware_version = simpledialog.askinteger(
            'Версия прошивки', 'Введите целое неотрицательное значение версии прошивки. Поле пока не защищает от отката:',
            minvalue=0, maxvalue=0xffffffff, parent=self)
        if firmware_version is None:
            return
        password = ask_owner_string(self.app, self, 'Пароль ключа владельца',
                                    'Введите пароль закрытого ключа:', show='*')
        if password is None:
            return
        if len(password) < 12:
            self._set_status('Пароль ключа должен содержать не менее 12 символов.')
            return
        profile = self.prepared_profile
        secret = [password]
        password = None

        def sign():
            try:
                result = sign_image(
                    self.identity_dir, image_path, profile_plan=profile,
                    firmware_version=firmware_version, password=secret[0], output_path=output_path,
                    expected_image_sha256=selected_record['sha256'],
                    expected_image_size=selected_record['size'])
                verification = verify_signed_image(
                    result['path'], self.owner_certificate_path, profile_plan=profile)
                return result, verification
            finally:
                secret[0] = None

        self._run_local_worker('Подписание выбранного BIN…', sign, self._signed_image_created)

    def _signed_image_created(self, outcome):
        result, verification = outcome
        if not verification.get('valid'):
            self._set_status('Созданный файл не прошёл локальную проверку подписи; не используйте его.')
            return
        self._set_status('Создан подписанный файл %s (%s байт, SHA-256 %s). '
                          'Подпись подтверждает подлинность; содержимое файла не зашифровано. '
                         'Пароль защищает закрытый ключ владельца, не образ. '
                         'Аппаратная защита остаётся неизвестной; recovery требует отдельного профиля и сервиса.',
                         result.get('path'), result.get('size'), result.get('sha256'))


def _hex(value):
    return '0x%08X' % value if isinstance(value, int) else 'не определён'
