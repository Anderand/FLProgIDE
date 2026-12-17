"""Universal board options and platform manager; all CLI work runs off the Tk thread."""
import queue
import threading
import time
from collections import OrderedDict
from pathlib import Path
import tkinter as tk
from tkinter import messagebox, ttk

from project_core_settings import load_project_core
from esp32_core import DEFAULT_ESP32_CORE_VERSION, esp32_core_status
from board_service import BoardService, is_flprog_board, make_fqbn, option_defaults, parse_urls, split_fqbn, validate_options, version_key
from classic_boards import classic_options, resolve_classic_root
from editor_widgets import ACCENT, BG, FG, MUTED, PANEL
from editor_theme import (BORDER, SURFACE, ERROR, FONT_UI, FONT_SMALL, FONT_HEADING, FONT_LOG,
                          DIALOG_PAD, SECTION_PAD, dialog_header, dialog_footer)


OPTION_LABELS = {
    'CPUFreq': 'Частота процессора', 'FlashFreq': 'Частота Flash', 'FlashMode': 'Режим Flash',
    'FlashSize': 'Объём Flash', 'PartitionScheme': 'Разделы памяти', 'PSRAM': 'PSRAM',
    'UploadSpeed': 'Скорость загрузки', 'DebugLevel': 'Уровень отладки ядра',
    'LoopCore': 'Ядро выполнения Arduino', 'EventsCore': 'Ядро обработки событий',
    'EraseFlash': 'Стирать Flash перед загрузкой', 'cpu': 'Процессор',
    'USBMode': 'Режим USB', 'CDCOnBoot': 'USB CDC при запуске',
}


def board_vendor_label(vendor):
    labels = {'esp32': 'Espressif', 'esp8266': 'Espressif', 'espressif': 'Espressif',
              'stmicroelectronics': 'STMicroelectronics', 'stm32': 'STMicroelectronics',
              'st': 'STMicroelectronics', 'arduino': 'Arduino', 'rp2040': 'Raspberry Pi',
              'raspberrypi': 'Raspberry Pi'}
    return labels.get(vendor.casefold(), vendor)


def board_family_label(family):
    labels = {'esp32': 'ESP32', 'esp8266': 'ESP8266', 'stm32': 'STM32', 'avr': 'AVR',
              'sam': 'SAM', 'rp2040': 'RP2040'}
    return labels.get(family.casefold(), family)


def grouped_board_rows(boards, flprog_only=True, query=''):
    """Return nonempty manufacturer/family groups containing matching board leaves."""
    query = query.strip().casefold()
    groups = {}
    for board in boards:
        if flprog_only and not is_flprog_board(board):
            continue
        vendor, family, _name = board['fqbn'].split(':', 2)
        maker = board_vendor_label(vendor)
        if query not in (board['name'] + ' ' + board['fqbn'] + ' ' + maker + ' ' + family).casefold():
            continue
        groups.setdefault((maker, family), []).append(board)
    return [(maker, family, sorted(members, key=lambda value: (not is_flprog_board(value),
                                                                  value['name'].casefold(), value['fqbn'])))
            for (maker, family), members in sorted(groups.items(),
                key=lambda item: (item[0][0].casefold(), item[0][1].casefold()))]


def matching_installed_boards(boards, query):
    query = query.strip().casefold()
    return sorted((board for board in boards if query in (board['name'] + ' ' + board['fqbn']).casefold()),
                  key=lambda board: (board['name'].casefold(), board['fqbn']))


def classic_profile_options(profile, details):
    return ({}, []) if profile.get('manual_mapping') else classic_options(profile, details)


class BoardManager(tk.Toplevel):
    def __init__(self, app, page=0):
        super().__init__(app)
        self.app = app
        classic_root = resolve_classic_root(Path(__file__).resolve().parents[2], app.config_data.get('flprog_root'))
        service_key = (app.config_data['arduino_cli'], app.config_data['cli_config'], str(app.service.log_dir),
                       classic_root)
        mappings = app.config_data.setdefault('classic_board_mappings', {})
        if getattr(app, '_board_service_key', None) != service_key:
            app._board_service = BoardService(*service_key, classic_mappings=mappings)
            app._board_service_key = service_key
            app._board_metadata_lock = threading.Lock()
            app._board_catalog_cache = None
            app._board_details_cache = {}
        if not getattr(app, '_board_metadata_lock', None):
            app._board_metadata_lock = threading.Lock()
        self.service = app._board_service
        self.metadata_lock = app._board_metadata_lock
        self.service_key = service_key
        try:
            self.core_version = load_project_core(app.project)
        except (OSError, ValueError):
            self.core_version = DEFAULT_ESP32_CORE_VERSION
        self.catalog_key = (service_key, self.core_version)
        self.title('Платы и пакеты · Среда прошивки для FLProg')
        self.configure(bg=SURFACE)
        width, height = min(1160, self.winfo_screenwidth()-80), min(840, self.winfo_screenheight()-100)
        self.geometry('%dx%d+%d+%d' % (width, height,
            max(0, app.winfo_rootx()+(app.winfo_width()-width)//2),
            max(0, app.winfo_rooty()+(app.winfo_height()-height)//2)))
        self.minsize(960, 720)
        self.transient(app)
        self.protocol('WM_DELETE_WINDOW', self.close)
        self.tasks = queue.Queue()
        self.working = False
        self.metadata_working = False
        self.metadata_pending = None
        self.catalog_refresh_pending = False
        self.metadata_serial = 0
        self.details_generation = 0
        self.selected_board = None
        self.board_filter_job = None
        self._board_filter_key = None
        self._board_filter_cache = OrderedDict()
        self._updating_board_tree = False
        self.compile_busy = bool(app.busy or app.service.running)
        self.pending_board = None
        self.catalog_data = None
        self.boards = []
        self.classic_profiles = {}
        self._classic_selection = None
        self.platforms = {}
        self.packages_requested = False
        self.cache_loading = False
        self.details_data = None
        self.option_vars = {}
        self.option_widgets = []
        self.current_base = None
        self.invalid_options = False
        self.buttons = []
        dialog_header(self, 'Платы и пакеты',
                      'Выбор платы, параметры проекта и установка поддержки новых семейств.')
        bottom = dialog_footer(self)
        self.status = self.label(bottom, 'Загрузка каталога…', fg=MUTED, font=FONT_SMALL, anchor='w')
        self.status.pack(side='left', fill='x', expand=True)
        self.close_button = ttk.Button(bottom, text='Закрыть', command=self.close)
        self.close_button.pack(side='right')
        filters = tk.Frame(self, bg=SURFACE, padx=DIALOG_PAD, pady=12)
        filters.pack(fill='x')
        self.flprog_only = tk.BooleanVar(self, value=app.config_data.get('flprog_boards_only', True))
        self.flprog_checkbox = ttk.Checkbutton(filters, text='Только контроллеры FLProg', style='Surface.TCheckbutton',
            variable=self.flprog_only, command=self.change_flprog_filter)
        self.flprog_checkbox.pack(anchor='w')
        self.book = ttk.Notebook(self)
        self.book.pack(fill='both', expand=True, padx=DIALOG_PAD, pady=(0, SECTION_PAD))
        self.board_page, self.package_page, self.sources_page = [tk.Frame(self.book, bg=PANEL, padx=SECTION_PAD, pady=SECTION_PAD) for _ in range(3)]
        self.classic_page = tk.Frame(self.book, bg=PANEL, padx=SECTION_PAD, pady=SECTION_PAD)
        for frame, name in ((self.board_page, 'Плата и параметры'), (self.package_page, 'Менеджер плат'),
                            (self.sources_page, 'Источники пакетов'), (self.classic_page, 'Платы Classic')):
            self.book.add(frame, text=name)
        self.make_board_page()
        self.make_package_page()
        self.make_sources_page()
        self.make_classic_page()
        self.book.select(page)
        self.book.bind('<<NotebookTabChanged>>', self.load_visible_page)
        app.install_shortcuts(self)
        self.grab_set()
        self.poll_job = self.after(70, self.poll)
        cached = getattr(app, '_board_catalog_cache', None)
        if getattr(app, '_board_catalog_key', None) != self.catalog_key:
            cached = None
        if self.compile_busy:
            if cached:
                self.loaded_catalog(cached)
            else:
                self.load_local_snapshot()
            self.status.configure(text='Сборка выполняется. Доступны локальные сведения только для просмотра.', fg=MUTED)
            self.update_controls()
        elif cached:
            self.loaded_catalog(cached)
            self.request_metadata('Проверяю актуальность списка плат', self.project_catalog,
                                  self.refresh_catalog_if_changed, kind='catalog_refresh')
        else:
            self.request_metadata('Читаю список установленных плат', self.project_catalog,
                                  self.loaded_catalog, kind='catalog')

    def label(self, parent, text, **kw):
        kw.setdefault('fg', FG)
        kw.setdefault('font', FONT_UI)
        return tk.Label(parent, text=text, bg=parent.cget('bg'), **kw)

    def button(self, parent, text, command, **kw):
        result = ttk.Button(parent, text=text, command=command, **kw)
        self.buttons.append(result)
        return result

    def tree(self, parent, columns, widths, show='headings'):
        frame = tk.Frame(parent, bg=PANEL)
        frame.pack(fill='both', expand=True)
        tree = ttk.Treeview(frame, columns=[c[0] for c in columns], show=show, selectmode='browse', height=5, style='Dialog.Treeview')
        for (key, name), width in zip(columns, widths):
            tree.heading(key, text=name)
            tree.column(key, width=width, minwidth=60)
        scroll = ttk.Scrollbar(frame, command=tree.yview)
        tree.configure(yscrollcommand=scroll.set)
        scroll.pack(side='right', fill='y')
        tree.pack(fill='both', expand=True)
        return tree

    def make_board_page(self):
        columns = tk.PanedWindow(self.board_page, orient='horizontal', bg=PANEL, sashwidth=8, bd=0)
        columns.pack(fill='both', expand=True)
        left, right = tk.Frame(columns, bg=PANEL), tk.Frame(columns, bg=PANEL)
        columns.add(left, minsize=260, width=365)
        columns.add(right, minsize=400)
        self.board_filter = tk.StringVar()
        self.label(left, 'Поиск среди установленных плат', font=FONT_SMALL, fg=MUTED).pack(anchor='w', pady=(0, 8))
        entry = ttk.Entry(left, textvariable=self.board_filter)
        entry.pack(fill='x', pady=(0, 8))
        self.board_filter.trace_add('write', lambda *_: self.schedule_filter_boards())
        self.board_tree = self.tree(left, [('core', 'Пакет')], [105], show='tree headings')
        self.board_tree.column('#0', width=205, minwidth=145, stretch=True)
        self.board_tree.heading('#0', text='Производитель / плата')
        self.board_tree.bind('<<TreeviewSelect>>', self.select_board)
        self.board_count = self.label(left, '', fg=MUTED, font=FONT_SMALL)
        self.board_count.pack(anchor='w', pady=6)
        self.button(left, '+ Установить поддержку плат', lambda: self.book.select(1)).pack(anchor='w')
        if getattr(self.app, '_esp32_core_unlocked', False):
            from esp32_core_dialog import show_core_dialog
            self.button(left, 'Ядро Arduino ESP32…', lambda: show_core_dialog(self, self.app)).pack(anchor='w', pady=(8, 0))
        self.board_heading = self.label(right, 'Выберите плату', font=FONT_HEADING, anchor='w')
        self.board_heading.pack(fill='x')
        self.board_metadata = self.label(right, '', fg=MUTED, font=FONT_SMALL, anchor='w', justify='left', wraplength=580)
        self.board_metadata.pack(fill='x', pady=(4, 9))
        scroll_area = tk.Frame(right, bg=PANEL)
        scroll_area.pack(fill='both', expand=True)
        self.canvas = tk.Canvas(scroll_area, bg=PANEL, bd=0, highlightthickness=0)
        scrollbar = ttk.Scrollbar(scroll_area, command=self.canvas.yview)
        self.canvas.configure(yscrollcommand=scrollbar.set)
        scrollbar.pack(side='right', fill='y')
        self.canvas.pack(fill='both', expand=True)
        self.form = tk.Frame(self.canvas, bg=PANEL)
        self.form_window = self.canvas.create_window(0, 0, window=self.form, anchor='nw')
        self.form.bind('<Configure>', lambda e: self.canvas.configure(scrollregion=self.canvas.bbox('all')))
        self.canvas.bind('<Configure>', lambda e: self.canvas.itemconfigure(self.form_window, width=e.width))
        self.canvas.bind('<MouseWheel>', self.scroll_options)
        self.option_notice = self.label(right, '', fg=MUTED, font=FONT_SMALL, justify='left', wraplength=580)
        self.option_notice.pack(fill='x', pady=(6, 10))
        row = tk.Frame(right, bg=PANEL)
        row.pack(fill='x')
        self.defaults_button = self.button(row, 'По умолчанию', self.reset_options)
        self.defaults_button.pack(side='left')
        self.apply_button = self.button(row, 'Применить к проекту', self.apply_board, style='Accent.TButton')
        self.apply_button.pack(side='right')

    def make_package_page(self):
        top = tk.Frame(self.package_page, bg=PANEL)
        top.pack(fill='x', pady=(0, 16))
        self.package_filter = tk.StringVar()
        self.label(top, 'Поиск пакета или платы', font=FONT_SMALL, fg=MUTED).pack(side='left')
        ttk.Entry(top, textvariable=self.package_filter).pack(side='left', fill='x', expand=True, padx=12)
        self.installed_only = tk.BooleanVar()
        ttk.Checkbutton(top, text='Установленные', variable=self.installed_only, command=self.filter_packages).pack(side='left')
        self.update_index_button = self.button(top, 'Обновить каталог', self.update_index)
        self.update_index_button.pack(side='right', padx=(8, 0))
        self.package_filter.trace_add('write', lambda *_: self.filter_packages())
        self.package_tree = self.tree(self.package_page, [('name', 'Пакет'), ('author', 'Разработчик'), ('installed', 'Установлен'), ('latest', 'Доступен')], [360, 240, 100, 100])
        self.package_tree.bind('<<TreeviewSelect>>', self.select_package)
        row = tk.Frame(self.package_page, bg=PANEL, pady=16)
        row.pack(fill='x')
        self.label(row, 'Версия').pack(side='left')
        self.version_var = tk.StringVar()
        self.version_box = ttk.Combobox(row, textvariable=self.version_var, width=26, state='readonly')
        self.version_box.pack(side='left', padx=10)
        self.version_box.bind('<<ComboboxSelected>>', lambda e: self.show_package_details())
        self.install_button = self.button(row, 'Установить с зависимостями', self.install_package, style='Accent.TButton')
        self.install_button.pack(side='left')
        self.package_info = tk.Text(self.package_page, bg=BG, fg=FG, height=5, wrap='word', bd=0, padx=16, pady=12, font=FONT_UI, state='disabled')
        self.package_info.pack(fill='x', pady=(0, 8))
        self.label(self.package_page, 'Ход установки и сообщения Arduino CLI', fg=MUTED, font=FONT_SMALL).pack(anchor='w')
        self.operation_log = tk.Text(self.package_page, bg=BG, fg=MUTED, height=4, wrap='word', bd=0, padx=16, pady=12, font=FONT_LOG, state='disabled')
        self.operation_log.pack(fill='x', pady=(4, 0))

    def make_sources_page(self):
        self.label(self.sources_page, 'Дополнительные каталоги производителей', font=FONT_HEADING).pack(anchor='w')
        self.label(self.sources_page, 'Вставьте URL индекса из инструкции производителя — по одному адресу на строку.\nОсновной каталог Arduino подключён автоматически.', fg=MUTED, justify='left').pack(anchor='w', pady=12)
        self.urls = tk.Text(self.sources_page, bg=BG, fg=FG, insertbackground=ACCENT, height=10, wrap='word', padx=16, pady=12, bd=0, font=FONT_LOG, undo=True)
        self.urls.pack(fill='both', expand=True)
        self.label(self.sources_page, 'После обновления каталога пакет появится во вкладке «Менеджер плат».', fg=MUTED).pack(anchor='w', pady=12)
        self.save_urls_button = self.button(self.sources_page, 'Сохранить адреса и обновить каталог', self.save_sources, style='Accent.TButton')
        self.save_urls_button.pack(anchor='e')

    def make_classic_page(self):
        self.label(self.classic_page, 'Описания плат из установленного FLProg Classic',
                   font=FONT_HEADING).pack(anchor='w')
        self.classic_filter = tk.StringVar()
        ttk.Entry(self.classic_page, textvariable=self.classic_filter).pack(fill='x', pady=(10, 8))
        self.classic_tree = self.tree(self.classic_page, [('name', 'Плата Classic'),
            ('target', 'Плата Arduino'), ('status', 'Состояние')], [340, 270, 200])
        self.classic_tree.bind('<<TreeviewSelect>>', self.classic_selection_changed)
        self.classic_tree.bind('<Double-1>', lambda _event: self.configure_classic_board())
        self.classic_filter.trace_add('write', lambda *_: self.fill_classic_tree())
        self.classic_notice = self.label(self.classic_page, '', fg=MUTED, justify='left', wraplength=850)
        self.classic_notice.pack(fill='x', pady=10)
        buttons = tk.Frame(self.classic_page, bg=PANEL)
        buttons.pack(fill='x')
        self.classic_refresh = self.button(buttons, 'Обновить из Classic', self.refresh_classic_boards)
        self.classic_refresh.pack(side='left')
        self.classic_unlink = self.button(buttons, 'Снять привязку', self.unlink_classic_board)
        self.classic_unlink.pack(side='left', padx=6)
        self.classic_link = self.button(buttons, 'Связать с платой Arduino…', self.link_classic_board)
        self.classic_link.pack(side='left')
        self.classic_configure = self.button(buttons, 'Настроить выбранную плату', self.configure_classic_board,
                                             style='Accent.TButton')
        self.classic_configure.pack(side='right')

    def fill_classic_tree(self):
        selected = self.classic_tree.selection()
        self.classic_tree.delete(*self.classic_tree.get_children())
        query = self.classic_filter.get().strip().casefold()
        for ident, profile in self.classic_profiles.items():
            if query and query not in (profile['name'] + ' ' + profile['target']).casefold():
                continue
            status = ('Связана вручную' if profile.get('manual_mapping') and profile['fqbn'] else
                      'Доступна' if profile['fqbn'] else
                      'Пакет или плата не установлены' if profile['target'] else 'Не задана плата Arduino')
            self.classic_tree.insert('', 'end', iid=ident, values=(profile['name'], profile['fqbn'] or profile['target'] or '—', status))
        if selected and self.classic_tree.exists(selected[0]):
            self.classic_tree.selection_set(selected[0])
        self.classic_selection_changed()

    def classic_selection_changed(self, _event=None):
        selected = self.classic_tree.selection()
        profile = self.classic_profiles.get(selected[0]) if selected else None
        has_mapping = bool(profile and profile.get('mapping_key') in self.app.config_data.get('classic_board_mappings', {}))
        message = (self.catalog_data or {}).get('classic_message', '')
        if profile:
            message = ('Выберите «Настроить выбранную плату» и проверьте параметры перед применением.'
                       if profile['fqbn'] else
                       'В Classic не задана плата Arduino. Добавьте привязку в описании платы Classic.'
                       if not profile['target'] else 'Установите пакет, содержащий указанную плату Arduino.')
            if profile.get('manual_mapping') and profile['fqbn']:
                message = 'Плата связана вручную. Параметры Classic не переносятся. Проверьте параметры Arduino.'
            elif profile.get('manual_mapping'):
                message = 'Плата из ручной привязки больше не установлена. Выберите другую или снимите привязку.'
            elif not profile['fqbn']:
                message += ' Можно вручную связать плату с установленным профилем Arduino.'
            if has_mapping and not profile.get('manual_mapping'):
                message += ' Сохранённая ручная привязка сейчас не используется.'
        self.classic_notice.configure(text=message or 'Список обновляется при изменении образа FLProg Classic.')
        if hasattr(self, 'classic_configure'):
            enabled = bool(profile and profile['fqbn'] and not (self.working or self.compile_busy or
                            self.app.busy or self.metadata_working))
            self.classic_configure.configure(state='normal' if enabled else 'disabled')
            locked = self.working or self.compile_busy or self.app.busy or self.metadata_working
            self.classic_link.configure(state='normal' if profile and profile.get('mapping_key') and
                (not profile['fqbn'] or profile.get('manual_mapping')) and not locked else 'disabled')
            self.classic_unlink.configure(state='normal' if has_mapping and not locked else 'disabled')

    def refresh_classic_boards(self):
        if self.working or self.compile_busy or self.app.busy:
            return
        self.request_metadata('Читаю платы Classic', self.project_catalog, self.loaded_catalog, kind='catalog_refresh')

    def save_classic_mapping(self, key, fqbn):
        if self.mutations_blocked() or self.metadata_working or not key:
            return False
        if fqbn is not None and fqbn not in {board['fqbn'] for board in self.boards}:
            return False
        mappings = self.app.config_data.setdefault('classic_board_mappings', {})
        previous = mappings.copy()
        if fqbn is None:
            mappings.pop(key, None)
        else:
            mappings[key] = fqbn
        if self.app.persist() is False:
            mappings.clear()
            mappings.update(previous)
            self.status.configure(text='Не удалось сохранить привязку Classic.', fg=ERROR)
            return False
        self.refresh_classic_boards()
        return True

    def unlink_classic_board(self):
        selected = self.classic_tree.selection()
        profile = self.classic_profiles.get(selected[0]) if selected else None
        if profile and profile.get('mapping_key') in self.app.config_data.get('classic_board_mappings', {}) and messagebox.askyesno('Привязка Classic',
                'Снять ручную привязку для «%s»?' % profile['name'], parent=self):
            self.save_classic_mapping(profile.get('mapping_key'), None)

    def link_classic_board(self):
        selected = self.classic_tree.selection()
        profile = self.classic_profiles.get(selected[0]) if selected else None
        if not profile or not profile.get('mapping_key') or self.mutations_blocked() or self.metadata_working:
            return
        dialog = tk.Toplevel(self)
        dialog.title('Привязка платы Classic')
        dialog.configure(bg=PANEL)
        dialog.transient(self)
        dialog.geometry('680x480')
        self.label(dialog, 'Выберите установленную плату для «%s»' % profile['name'],
                   font=FONT_HEADING).pack(anchor='w', padx=16, pady=12)
        query = tk.StringVar(dialog)
        ttk.Entry(dialog, textvariable=query).pack(fill='x', padx=16, pady=(0, 8))
        table = tk.Frame(dialog, bg=PANEL)
        table.pack(fill='both', expand=True, padx=16)
        tree = ttk.Treeview(table, columns=('name', 'fqbn'), show='headings', selectmode='browse')
        tree.heading('name', text='Плата Arduino')
        tree.heading('fqbn', text='FQBN')
        scrollbar = ttk.Scrollbar(table, command=tree.yview)
        tree.configure(yscrollcommand=scrollbar.set)
        scrollbar.pack(side='right', fill='y')
        tree.pack(fill='both', expand=True)
        def populate(*_args):
            tree.delete(*tree.get_children())
            for board in matching_installed_boards(self.boards, query.get()):
                tree.insert('', 'end', iid=board['fqbn'], values=(board['name'], board['fqbn']))
            confirm.configure(state='disabled')
        def selected_board(_event=None):
            confirm.configure(state='normal' if tree.selection() else 'disabled')
        def close():
            dialog.destroy()
            self.grab_set()
        def save():
            selection = tree.selection()
            if not selection:
                return
            fqbn = selection[0]
            if messagebox.askyesno('Подтверждение привязки', 'Связать «%s» с %s?\nПараметры Classic переноситься не будут.' %
                                   (profile['name'], fqbn), parent=dialog):
                if self.save_classic_mapping(profile['mapping_key'], fqbn):
                    close()
        row = tk.Frame(dialog, bg=PANEL)
        row.pack(fill='x', padx=16, pady=12)
        ttk.Button(row, text='Отмена', command=close).pack(side='left')
        confirm = ttk.Button(row, text='Связать', command=save, state='disabled')
        confirm.pack(side='right')
        query.trace_add('write', populate)
        tree.bind('<<TreeviewSelect>>', selected_board)
        dialog.protocol('WM_DELETE_WINDOW', close)
        populate()
        dialog.grab_set()

    def configure_classic_board(self):
        selected = self.classic_tree.selection()
        profile = self.classic_profiles.get(selected[0]) if selected else None
        if not profile or not profile['fqbn'] or self.working or self.compile_busy or self.app.busy:
            return
        self._classic_selection = profile
        self.selected_board = profile['fqbn']
        self.details_generation += 1
        self.pending_board = self.selected_board
        if self.board_tree.exists(self.selected_board):
            self.board_tree.selection_set(self.selected_board)
            self.board_tree.see(self.selected_board)
        else:
            self.board_tree.selection_remove(*self.board_tree.selection())
        self.book.select(self.board_page)
        self.load_pending_board()

    def run_task(self, title, operation, success):
        if self.metadata_working:
            self.status.configure(text='Дождитесь завершения чтения локальных сведений.', fg=MUTED)
            return False
        if self.app.busy or self.compile_busy:
            self.status.configure(text='Операция заблокирована, пока идёт компиляция.', fg=MUTED)
            return False
        if self.working:
            return False
        self.working = self.app.hardware_busy = True
        self.task_title, self.task_started = title, time.perf_counter()
        self.status.configure(text=title + '…', fg=MUTED)
        self.app.cancel_auto()
        self.app.set_busy_controls(True)
        self.update_controls()
        def worker():
            try:
                self.tasks.put(('result', (success, operation(), None)))
            except Exception as exc:
                self.tasks.put(('result', (success, None, str(exc))))
        threading.Thread(target=worker, daemon=True).start()
        return True

    def request_metadata(self, title, operation, success, *, key=None, kind='metadata', coalesce=True):
        """Read local metadata without locking the editor or marking hardware busy."""
        self.metadata_serial += 1
        request = (self.metadata_serial, kind, title, operation, success, key)
        if self.metadata_working:
            if not coalesce:
                return False
            pending_kind = self.metadata_pending[1] if self.metadata_pending is not None else None
            if kind == 'packages':
                if pending_kind is None:
                    self.metadata_pending = request
                    return True
                return False
            if kind in ('details', 'catalog', 'catalog_refresh'):
                if pending_kind in ('catalog', 'catalog_refresh') and kind == 'details':
                    self.catalog_refresh_pending = True
                elif pending_kind == 'details' and kind in ('catalog', 'catalog_refresh'):
                    self.catalog_refresh_pending = True
                    return True
                elif pending_kind == 'packages':
                    self.packages_requested = False
                self.metadata_pending = request
                return True
            if self.metadata_pending is None:
                self.metadata_pending = request
                return True
            return False
        self._start_metadata(request)
        return True

    def _start_metadata(self, request):
        token, kind, title, operation, success, key = request
        self.metadata_working = True
        self.status.configure(text=title + '…', fg=MUTED)
        self.update_controls()
        def worker():
            try:
                with self.metadata_lock:
                    result, error = operation(), None
            except Exception as exc:
                result, error = None, str(exc)
            self.tasks.put(('metadata_result', (token, kind, success, result, error, key)))
        threading.Thread(target=worker, daemon=True).start()

    def _start_pending_metadata(self):
        if self.metadata_working or self.metadata_pending is None:
            return
        request, self.metadata_pending = self.metadata_pending, None
        self._start_metadata(request)

    def refresh_catalog_if_changed(self, data):
        if data == self.catalog_data:
            self.status.configure(text='Список плат актуален', fg=MUTED)
            return
        self.loaded_catalog(data)

    def load_local_snapshot(self):
        if self.cache_loading:
            return
        self.cache_loading = True
        self.status.configure(text='Читаю локальные сведения об установленных платах…', fg=MUTED)
        packages = self.app.config_data.get('packages_dir')
        sketchbook = self.app.config_data.get('sketchbook_dir')
        def worker():
            try:
                result, error = self.project_catalog((packages, sketchbook)), None
            except Exception as exc:
                result, error = None, str(exc)
            self.tasks.put(('local_result', (self.loaded_catalog, result, error)))
        threading.Thread(target=worker, daemon=True).start()

    def emit(self, line):
        self.tasks.put(('line', line))

    def log(self, line):
        self.operation_log.configure(state='normal')
        self.operation_log.insert('end', line)
        if int(self.operation_log.index('end-1c').split('.')[0]) > 1500:
            self.operation_log.delete('1.0', '500.0')
        self.operation_log.configure(state='disabled')
        self.operation_log.see('end')

    def poll(self):
        for _ in range(150):
            try:
                kind, payload = self.tasks.get_nowait()
            except queue.Empty:
                break
            if kind == 'line':
                self.log(payload)
            elif kind == 'metadata_result':
                token, kind, callback, result, error, key = payload
                self.metadata_working = False
                is_current = key is None
                if isinstance(key, tuple) and key[:1] == ('details',):
                    is_current = key[1] == self.selected_board and key[2] == self.details_generation
                elif key is not None:
                    is_current = key == self.selected_board
                if error and kind == 'packages':
                    self.packages_requested = False
                if error:
                    if is_current:
                        self.status.configure(text='Не удалось прочитать локальные сведения: ' + error[:300], fg=ERROR)
                        if key is not None:
                            self.board_metadata.configure(text='Параметры недоступны: ' + error[:300])
                elif is_current:
                    if self.metadata_pending is None:
                        self.status.configure(text='Готово', fg=ACCENT)
                    callback(result)
                elif kind == 'packages':
                    self.packages_requested = False
                self.update_controls()
                self._start_pending_metadata()
                if not self.metadata_working and self.catalog_refresh_pending:
                    self.catalog_refresh_pending = False
                    self.request_metadata('Проверяю актуальность списка плат', self.project_catalog,
                                          self.refresh_catalog_if_changed, kind='catalog_refresh')
                if not self.metadata_working and not self.working and not error:
                    self.load_visible_page()
            elif kind in ('result', 'local_result'):
                callback, result, error = payload
                if kind == 'result':
                    self.working = self.app.hardware_busy = False
                    self.app.set_busy_controls(self.app.busy)
                else:
                    self.cache_loading = False
                if error:
                    if kind == 'result':
                        self.log('\nОшибка: ' + error + '\n')
                        self.status.configure(text='Ошибка операции. Подробности в журнале.', fg=ERROR)
                        messagebox.showerror('Платы и пакеты', error[:4000], parent=self)
                    else:
                        self.status.configure(text='Локальные сведения недоступны: ' + error[:300], fg=MUTED)
                else:
                    if kind == 'result':
                        self.status.configure(text='Готово · %.2f с' % (time.perf_counter()-self.task_started), fg=ACCENT)
                    callback(result)
                self.update_controls()
                if kind == 'result' or (kind == 'local_result' and not self.compile_busy and not self.app.busy):
                    self.load_visible_page()
        if self.working:
            self.status.configure(text='%s…  %.1f с' % (self.task_title, time.perf_counter()-self.task_started))
        self.poll_job = self.after(70, self.poll)

    def update_controls(self):
        locked = self.working or self.compile_busy or self.app.busy
        metadata_locked = locked or self.metadata_working
        details_ready = bool(self.details_data and self.current_base == self.selected_board)
        for button in self.buttons:
            button.configure(state='disabled' if locked else 'normal')
        self.close_button.configure(state='disabled' if self.working else 'normal')
        self.apply_button.configure(state='normal' if details_ready and not metadata_locked and not self.invalid_options else 'disabled')
        self.defaults_button.configure(state='normal' if details_ready and not metadata_locked else 'disabled')
        self.version_box.configure(state='disabled' if locked else 'readonly')
        self.install_button.configure(state='normal' if self.selected_package() and self.version_var.get() and not metadata_locked else 'disabled')
        self.update_index_button.configure(state='disabled' if metadata_locked else 'normal')
        self.save_urls_button.configure(state='disabled' if metadata_locked else 'normal')
        self.flprog_checkbox.configure(state='disabled' if self.working else 'normal')
        for widget in self.option_widgets:
            widget.configure(state='disabled' if metadata_locked else 'readonly')
        self.classic_selection_changed()
        if locked:
            self.urls.configure(state='disabled')
        else:
            self.urls.configure(state='normal')

    def build_state_changed(self, busy):
        was_busy = self.compile_busy
        self.compile_busy = bool(busy)
        self.update_controls()
        if was_busy and not self.compile_busy and not self.working:
            if self.catalog_data is None and not self.cache_loading:
                self.request_metadata('Читаю список установленных плат', self.project_catalog, self.loaded_catalog,
                                      kind='catalog')
            else:
                self.load_visible_page()

    def project_catalog(self, local=None):
        data = self.service.local_catalog(*local) if local is not None else self.service.catalog()
        if self.core_version == DEFAULT_ESP32_CORE_VERSION:
            return data
        config = data['config']
        status = esp32_core_status(self.service.config, self.core_version, cli=self.service.cli)
        data['boards'] = [b for b in data['boards'] if not b['fqbn'].startswith('esp32:esp32:')]
        data['esp32_config'] = None
        if status.get('available'):
            selected = dict(config, directories=dict(config['directories'], data=status['data_root']))
            data['esp32_config'] = selected
            data['boards'].extend(b for b in self.service.boards(selected) if b['fqbn'].startswith('esp32:esp32:'))
        return self.service._with_classic(data, refresh=False)

    def board_configuration(self, fqbn):
        if not self.catalog_data:
            return None
        if fqbn.startswith('esp32:esp32:') and 'esp32_config' in self.catalog_data:
            return self.catalog_data['esp32_config']
        return self.catalog_data.get('config')

    def core_changed(self):
        try:
            version = load_project_core(self.app.project)
        except (OSError, ValueError):
            return
        if version != self.core_version:
            self.core_version = version
            self.catalog_key = (self.service_key, version)
            self.reload_catalog()

    def loaded_catalog(self, data):
        if self._classic_selection:
            self._classic_selection = None
            self.current_base = None
            self.details_data = None
            self.details_generation += 1
        self.catalog_data = data
        self.app._board_catalog_cache = data
        self.app._board_catalog_key = self.catalog_key
        boards_changed = data['boards'] != self.boards
        self.boards = data['boards']
        self.classic_profiles = {str(p['id']): p for p in data.get('classic_profiles', [])}
        self.fill_classic_tree()
        self._board_filter_cache.clear()
        self._board_filter_key = None
        if boards_changed:
            self.board_tree.delete(*self.board_tree.get_children())
        self.platforms = {p['id']: p for p in data.get('platforms', [])}
        self.packages_requested = bool(data.get('platforms_complete', 'platforms' in data))
        if not self.app.busy:
            self.app.board_labels = {b['fqbn']: b['name'] for b in self.boards}
            classic_name = self.app.config_data.get('classic_board_labels', {}).get(self.app.config_data['fqbn'])
            if classic_name:
                self.app.board_labels[split_fqbn(self.app.config_data['fqbn'])[0]] = classic_name
            self.app.config_data['board_labels'] = self.app.board_labels
            self.app.board_var.set(self.app.board_name())
        self.urls.configure(state='normal')
        self.urls.delete('1.0', 'end')
        self.urls.insert('1.0', '\n'.join(data['config'].get('board_manager', {}).get('additional_urls', [])))
        if self.app.busy or self.compile_busy:
            self.urls.configure(state='disabled')
        self.filter_boards()
        self.filter_packages()
        current = split_fqbn(self.app.config_data['fqbn'])[0]
        if self.board_tree.exists(current):
            self.board_tree.selection_set(current)
            self.board_tree.see(current)
            self.selected_board = current
            if self.current_base != current:
                self.pending_board = current
                self.load_pending_board()
        elif any(b['fqbn'] == current for b in self.boards):
            self.option_notice.configure(text='Текущая плата скрыта фильтром. Её параметры доступны для просмотра; снимите фильтр, чтобы выбрать другую плату.')
            self.selected_board = current
            if self.current_base != current:
                self.pending_board = current
                self.load_pending_board()
        elif self.boards:
            self.option_notice.configure(text='Ранее выбранная плата не установлена. Выберите другую или установите её пакет.')
        self.update_controls()

    def load_visible_page(self, _event=None):
        if self.working or self.catalog_data is None:
            return
        page = self.book.index(self.book.select())
        if page == 0 and self.pending_board:
            self.load_pending_board()
        elif page == 1 and not self.packages_requested and not (self.compile_busy or self.app.busy):
            if self.request_metadata('Читаю каталог пакетов', self.service.platforms, self.loaded_packages,
                                     kind='packages'):
                self.packages_requested = True

    def loaded_packages(self, platforms):
        self.platforms = {p['id']: p for p in platforms}
        self.filter_packages()

    def change_flprog_filter(self):
        if self.mutations_blocked():
            self.filter_boards()
            self.filter_packages()
            return
        self.app.config_data['flprog_boards_only'] = self.flprog_only.get()
        self.app.persist()
        self.filter_boards()
        self.filter_packages()

    def schedule_filter_boards(self):
        if self.board_filter_job:
            self.after_cancel(self.board_filter_job)
        self.board_filter_job = self.after(120, self.filter_boards)

    def filter_boards(self):
        self.board_filter_job = None
        text = self.board_filter.get().strip().casefold()
        filter_key = (bool(self.flprog_only.get()), text)
        if filter_key == self._board_filter_key:
            return
        self._board_filter_key = filter_key
        rows = self._board_filter_cache.get(filter_key)
        if rows is None:
            rows = grouped_board_rows(self.boards, filter_key[0], text)
            self._board_filter_cache[filter_key] = rows
            while len(self._board_filter_cache) > 32:
                self._board_filter_cache.popitem(last=False)
        else:
            self._board_filter_cache.move_to_end(filter_key)
        desired_vendors, desired_families, desired_boards = {}, {}, {}
        leaf_count = 0
        for maker, family, members in rows:
            vendor_iid = 'vendor::' + maker.casefold().replace(' ', '_')
            desired_vendors[vendor_iid] = maker
            family_iid = vendor_iid + '::' + family
            desired_families[family_iid] = (vendor_iid, board_family_label(family))
            for board in members:
                desired_boards[board['fqbn']] = (family_iid, board['name'],
                    ':'.join(board['fqbn'].split(':')[:2]))
                leaf_count += 1
        selected = self.board_tree.selection()
        self._updating_board_tree = True
        try:
            # Remove only rows that left the filtered result. Existing rows stay
            # in place, so Treeview does not rebuild thousands of Tcl items per key.
            for vendor in self.board_tree.get_children(''):
                for family in self.board_tree.get_children(vendor):
                    for board in self.board_tree.get_children(family):
                        if board not in desired_boards:
                            self.board_tree.delete(board)
                    if family not in desired_families:
                        self.board_tree.delete(family)
                if vendor not in desired_vendors:
                    self.board_tree.delete(vendor)
            for vendor, maker in desired_vendors.items():
                if not self.board_tree.exists(vendor):
                    self.board_tree.insert('', 'end', iid=vendor, text=maker, values=('',), tags=('group',), open=True)
            for family, (vendor, label) in desired_families.items():
                if not self.board_tree.exists(family):
                    self.board_tree.insert(vendor, 'end', iid=family, text=label, values=('',), tags=('group',), open=True)
            for board, (family, name, package) in desired_boards.items():
                if not self.board_tree.exists(board):
                    self.board_tree.insert(family, 'end', iid=board, text=name, values=(package,))
            if selected and selected[0] in desired_boards:
                self.board_tree.selection_set(selected[0])
        finally:
            self._updating_board_tree = False
        self.board_count.configure(text='Показано %d плат' % leaf_count)

    @staticmethod
    def vendor_label(vendor):
        return board_vendor_label(vendor)

    @staticmethod
    def family_label(family):
        return board_family_label(family)

    def select_board(self, _event=None):
        if self._updating_board_tree:
            return
        selected = self.board_tree.selection()
        if not selected:
            return
        base = selected[0]
        if self.board_tree.parent(base) == '':
            return
        if not self.board_tree.parent(base):
            return
        if base not in {board['fqbn'] for board in self.boards}:
            return
        # TreeviewSelect is also generated by configure_classic_board.
        if base == self.selected_board and (self.metadata_working or self.details_data):
            return
        if self._classic_selection:
            self._classic_selection = None
            self.details_data = None
        if base == self.selected_board and (self.metadata_working or self.details_data):
            return
        self.selected_board = base
        self.details_generation += 1
        self.pending_board = base
        self.load_pending_board()

    def load_pending_board(self):
        if self.working:
            return
        base, self.pending_board = self.pending_board, None
        self.selected_board = base
        self.details_data = None
        self.current_base = base
        self.board_heading.configure(text=next((b['name'] for b in self.boards if b['fqbn'] == base), base))
        self.board_metadata.configure(text='Загрузка параметров…')
        self.option_widgets = []
        self.option_vars = {}
        for widget in self.form.winfo_children():
            widget.destroy()
        self.update_controls()
        config = self.board_configuration(base)
        generation = self.details_generation
        self.request_metadata('Читаю параметры платы', lambda: self.service.details(base, configuration=config),
                              lambda details, selected=base, gen=generation: self.accept_details(details, selected, gen),
                              key=('details', base, generation), kind='details')

    def accept_details(self, details, selected, generation):
        if generation != self.details_generation or selected != self.selected_board:
            return
        self.show_options(details)

    def show_options(self, details):
        if split_fqbn(details['fqbn'])[0] != self.selected_board:
            return
        self.option_widgets = []
        self.option_vars = {}
        for widget in self.form.winfo_children():
            widget.destroy()
        self.details_data = details
        self.current_base = split_fqbn(details['fqbn'])[0]
        classic = self._classic_selection if self._classic_selection and self._classic_selection['fqbn'] == self.current_base else None
        self.board_heading.configure(text=classic['name'] if classic else details.get('name') or self.current_base)
        self.app.__dict__.setdefault('_board_details_cache', {})[self.current_base] = details
        self.board_metadata.configure(text='%s  ·  версия пакета %s' % (self.current_base, details.get('version', '—')))
        remembered = self.app.config_data.get('board_profiles', {}).get(self.current_base, self.current_base)
        if split_fqbn(self.app.config_data['fqbn'])[0] == self.current_base:
            remembered = self.app.config_data['fqbn']
        _, overrides = split_fqbn(remembered)
        skipped = []
        if classic:
            overrides, skipped = classic_profile_options(classic, details)
        values = option_defaults(details)
        self.invalid_options = False
        notice = 'Параметры сохраняются для текущего проекта и передаются при сборке и загрузке.\nПорт контроллера выбирается кнопкой «Компиляция + загрузка» (F8).'
        if classic:
            notice += '\nПрофиль Classic: ' + classic['name'] + '. Проверьте параметры перед применением.'
            if classic.get('manual_mapping'):
                notice += '\nИспользуется ручная привязка. Параметры Classic не перенесены.'
            if skipped:
                notice += '\nПараметры Classic без соответствия в установленном пакете: ' + ', '.join(skipped) + '. Использованы значения пакета.'
        if not self.board_tree.exists(self.current_base):
            notice += '\nПлата скрыта текущим фильтром списка плат.'
        try:
            validate_options(details, overrides)
            values.update(overrides)
        except ValueError as exc:
            notice = str(exc) + '\nНажмите «По умолчанию», чтобы сбросить устаревшие параметры.'
            self.invalid_options = True
        self.option_vars = {}
        self.option_widgets = []
        for row, option in enumerate(details.get('config_options', [])):
            name = option['option']
            label = OPTION_LABELS.get(name, option.get('option_label', name))
            self.label(self.form, label, anchor='w').grid(row=row*2, column=0, sticky='ew', pady=(5, 3))
            choices = {v.get('value_label', v['value']) + '  [' + v['value'] + ']': v['value'] for v in option.get('values', [])}
            var = tk.StringVar(value=next((label for label, value in choices.items() if value == values.get(name)), ''))
            busy = self.app.busy or self.compile_busy
            box = ttk.Combobox(self.form, textvariable=var, values=list(choices), state='disabled' if busy else 'readonly', width=45)
            box.grid(row=row*2+1, column=0, sticky='ew', padx=(0, 8), pady=(0, 7))
            box.bind('<MouseWheel>', self.scroll_options)
            self.option_vars[name] = (var, choices)
            self.option_widgets.append(box)
        self.form.columnconfigure(0, weight=1)
        if not self.option_vars:
            self.label(self.form, 'У этой платы нет дополнительных параметров.', fg=MUTED).pack(anchor='w', pady=20)
        self.canvas.yview_moveto(0)
        self.option_notice.configure(text=notice)
        self.app.install_shortcuts(self.form)

    def scroll_options(self, event):
        self.canvas.yview_scroll(-int(event.delta / 120), 'units')
        return 'break'

    def reset_options(self):
        if not self.details_data or self.mutations_blocked():
            return
        values = option_defaults(self.details_data)
        for key, (var, choices) in self.option_vars.items():
            var.set(next(label for label, value in choices.items() if value == values[key]))
        self.invalid_options = False
        self.option_notice.configure(text='Выбраны значения по умолчанию из установленного пакета. Нажмите «Применить к проекту».')
        self.update_controls()

    def chosen_fqbn(self):
        options = {key: choices[var.get()] for key, (var, choices) in self.option_vars.items()}
        validate_options(self.details_data, options)
        return make_fqbn(self.current_base, options)

    def apply_board(self):
        if self.mutations_blocked() or not self.details_data or self.invalid_options:
            return
        fqbn = self.chosen_fqbn()
        classic = self._classic_selection if self._classic_selection and self._classic_selection['fqbn'] == self.current_base else None
        name = classic['name'] if classic else self.details_data['name']
        def accepted(_details):
            if self.selected_board != split_fqbn(fqbn)[0] or self.mutations_blocked():
                return
            labels = self.app.config_data.setdefault('classic_board_labels', {})
            if classic:
                labels[fqbn] = name
            else:
                labels.pop(fqbn, None)
            if self.app.apply_board_profile(fqbn, name) is False:
                self.status.configure(text='Плата применена в текущем окне, но записать настройки не удалось.', fg=ERROR)
                return
            self.status.configure(text='Плата и параметры сохранены для проекта ' + (self.app.project.name if self.app.project else '(нового)'), fg=ACCENT)
        config = self.board_configuration(fqbn)
        self.request_metadata('Проверяю параметры', lambda: self.service.details(fqbn, configuration=config), accepted,
                              key=('details', self.selected_board, self.details_generation), kind='details')

    def filter_packages(self):
        selected = self.package_tree.selection()
        self.package_tree.delete(*self.package_tree.get_children())
        text = self.package_filter.get().strip().casefold()
        flprog_packages = {':'.join(b['fqbn'].split(':')[:2]) for b in self.boards if is_flprog_board(b)}
        for key, package in self.platforms.items():
            if self.flprog_only.get() and key not in flprog_packages and not any(
                    is_flprog_board(board) for release in package.get('releases', {}).values()
                    for board in release.get('boards', [])):
                continue
            latest = package.get('latest_version', '') or package.get('installed_version', '')
            release = package.get('releases', {}).get(latest, {})
            name = release.get('name', key)
            haystack = ' '.join([key, name, package.get('maintainer', '')] + [b.get('name', '') for b in release.get('boards', [])]).casefold()
            if text in haystack and (not self.installed_only.get() or package.get('installed_version')):
                self.package_tree.insert('', 'end', iid=key, values=(name + ' · ' + key, package.get('maintainer', ''), package.get('installed_version') or '—', latest or '—'))
        if selected and self.package_tree.exists(selected[0]):
            self.package_tree.selection_set(selected)
        self.select_package()

    def selected_package(self):
        selected = self.package_tree.selection()
        return self.platforms.get(selected[0]) if selected else None

    def select_package(self, _event=None):
        package = self.selected_package()
        versions = sorted(package.get('releases', {}), key=version_key, reverse=True) if package else []
        self.version_box.configure(values=versions)
        self.version_var.set((package.get('latest_version') or versions[0]) if versions else '')
        self.show_package_details()
        self.update_controls()

    def show_package_details(self):
        package = self.selected_package()
        lines = ['Выберите пакет. Компиляторы и инструменты установятся автоматически вместе с ним.']
        if package:
            release = package.get('releases', {}).get(self.version_var.get(), {})
            lines = [package['id'] + ' @ ' + self.version_var.get()]
            deps = release.get('toolsDependencies', []) + release.get('platformDependencies', [])
            lines.append('Зависимости: ' + ('; '.join('%s:%s @ %s' % (d.get('packager', d.get('package', '')), d.get('name', d.get('architecture', '')), d.get('version', '')) for d in deps) if deps else 'определяет Arduino CLI по пакету.'))
            boards = release.get('boards', [])
            lines.append('Платы (%d): %s%s' % (len(boards), ', '.join(b.get('name', '') for b in boards[:12]), '…' if len(boards) > 12 else ''))
            if package.get('installed_version') == self.version_var.get():
                lines.append('Эта версия уже установлена.')
        self.package_info.configure(state='normal')
        self.package_info.delete('1.0', 'end')
        self.package_info.insert('1.0', '\n\n'.join(lines))
        self.package_info.configure(state='disabled')

    def reload_catalog(self, _result=None):
        if self.mutations_blocked():
            return
        self.pending_board = None
        self.details_data = None
        self.current_base = None
        self.selected_board = None
        self.details_generation += 1
        self.option_widgets = []
        self.option_vars = {}
        for widget in self.form.winfo_children():
            widget.destroy()
        self.catalog_data = None
        self.packages_requested = False
        self.cache_loading = False
        self.platforms = {}
        self.update_controls()
        self.request_metadata('Обновляю список плат', self.project_catalog, self.loaded_catalog, kind='catalog')

    def update_index(self):
        if self.mutations_blocked():
            return
        self.run_task('Обновляю каталог пакетов', lambda: self.service.run(['core', 'update-index'], self.emit), self.reload_catalog)

    def save_sources(self):
        if self.mutations_blocked():
            return
        try:
            urls = parse_urls(self.urls.get('1.0', 'end-1c'))
        except ValueError as exc:
            messagebox.showerror('Источники пакетов', str(exc), parent=self)
            return
        def operation():
            self.service.save_urls(urls, self.emit)
            self.emit('Адреса сохранены. Обновление каталога…\n')
            return self.service.run(['core', 'update-index'], self.emit)
        self.book.select(1)
        self.run_task('Сохраняю адреса и загружаю каталоги', operation, self.reload_catalog)

    def install_package(self):
        if self.mutations_blocked():
            return
        package, version = self.selected_package(), self.version_var.get()
        if self.working or not package or not version:
            return
        installed = package.get('installed_version', '')
        if installed == version:
            self.status.configure(text='Эта версия уже установлена. Выберите плату во вкладке «Плата и параметры».')
            return
        if installed and not messagebox.askyesno('Смена версии пакета',
                '%s: заменить версию %s на %s?\nВсе проекты этого семейства будут использовать выбранную версию.' % (package['id'], installed, version), parent=self):
            return
        self.run_task('Устанавливаю ' + package['id'] + ' @ ' + version,
            lambda: self.service.install(package['id'], version, installed, self.emit), self.reload_catalog)

    def close(self):
        if self.working:
            self.status.configure(text='Дождитесь завершения операции с пакетами.')
            return
        self.after_cancel(self.poll_job)
        self.grab_release()
        self.app.hardware_dialog = None
        self.destroy()

    def mutations_blocked(self):
        return bool(self.working or self.compile_busy or self.app.busy)


class HardwareFeatures:
    def boards_dialog(self, page=0):
        dialog = getattr(self, 'hardware_dialog', None)
        if dialog and dialog.winfo_exists():
            dialog.book.select(page)
            dialog.lift()
            return dialog
        if self.upload_dialog and self.upload_dialog.winfo_exists():
            self.set_status('Завершите выбор порта или закройте окно прошивки')
            return
        if self.hardware_busy:
            self.set_status('Дождитесь завершения операции с платами и пакетами')
            return
        if not self.busy and not self.ensure_idle():
            return
        self.cancel_auto()
        self.hardware_dialog = BoardManager(self, page)
        return self.hardware_dialog

    def apply_board_profile(self, fqbn, name):
        base, _ = split_fqbn(fqbn)
        self.config_data['fqbn'] = fqbn
        self.config_data.setdefault('board_profiles', {})[base] = fqbn
        self.board_labels[base] = name
        self.config_data['board_labels'] = self.board_labels
        if self.project:
            self.config_data.setdefault('project_boards', {})[str(self.project.resolve()).casefold()] = fqbn
        self.cancel_auto()
        self.board_var.set(self.board_name())
        if self.persist() is False:
            self.set_status('Плата применена в текущем окне; записать настройки не удалось.')
            return False
        self.set_status('Плата и параметры сохранены: ' + name)
        return True

    def load_project_board(self):
        profiles = self.config_data.setdefault('project_boards', {})
        key = str(self.project.resolve()).casefold()
        self.config_data['fqbn'] = profiles.setdefault(key, self.config_data['fqbn'])
        self.board_var.set(self.board_name())
