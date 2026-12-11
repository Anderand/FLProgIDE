"""Discoverable editor actions, keyboard routing, find and replace."""
import os
import re
import tkinter as tk
from tkinter import ttk
from editor_keys import key_name, modifiers
from editor_widgets import BG, PANEL, FG, MUTED, ACCENT
from code_structure import function_symbols
from editor_theme import (SURFACE, SELECT, BORDER, NAVY, NAV_TEXT, NAV_MUTED, CYAN, HOVER,
                          FONT_UI, FONT_SMALL, FONT_HEADING, FONT_TITLE,
                          DIALOG_PAD, SECTION_PAD, CONTROL_GAP, center_dialog,
                          dialog_header, dialog_footer, dialog_body)


class EditorFeatures:
    def doc_action(self, name, *args):
        doc = self.active_doc()
        if doc:
            result = getattr(doc, name)(*args)
            doc.text.focus_set()
            return result

    def command_groups(self):
        d = lambda method, *args: lambda: self.doc_action(method, *args)
        close_windows = [('Закрыть все окна FLProg IDE', '', self.close_all_windows)] if os.name == 'nt' else []
        return {
            'Файл': [('Открыть проект…', 'Ctrl+O', self.open_project), ('Открыть папку проекта', '', self.open_project_folder),
                     ('Новый проект…', 'Ctrl+N', self.new_project),
                     ('Быстро открыть файл…', 'Ctrl+P', self.quick_open), ('Сохранить', 'Ctrl+S', self.save_current),
                     ('Сохранить всё', 'Ctrl+Shift+S', self.save_all_action), ('Закрыть вкладку', 'Ctrl+W', self.close_tab),
                     ('Вернуть закрытую вкладку', 'Ctrl+Shift+T', self.reopen_tab),
                     ('Настройки…', '', self.settings_dialog)] + close_windows,
            'Правка': [('Отменить', 'Ctrl+Z', d('undo')), ('Повторить', 'Ctrl+Y / Ctrl+Shift+Z', d('redo')),
                       ('Вырезать', 'Ctrl+X', d('cut')), ('Копировать', 'Ctrl+C', d('copy')), ('Вставить', 'Ctrl+V', d('paste')),
                       ('Выделить всё', 'Ctrl+A', d('select_all')), ('Выделить строку', 'Ctrl+L', d('select_line')),
                       ('Дублировать строки', 'Ctrl+D', d('duplicate_lines')), ('Удалить строки', 'Ctrl+Shift+K', d('delete_lines')),
                       ('Строки вверх', 'Alt+↑', d('move_lines', False)), ('Строки вниз', 'Alt+↓', d('move_lines', True)),
                       ('Добавить строку ниже', 'Ctrl+Enter', d('insert_line', False)), ('Добавить строку выше', 'Ctrl+Shift+Enter', d('insert_line', True)),
                       ('Увеличить отступ', 'Tab', d('indent', False)), ('Уменьшить отступ', 'Shift+Tab', d('indent', True)),
                       ('Комментарий / снять', 'Ctrl+/', d('toggle_comment')), ('Дополнить слово / шаблон', 'Ctrl+Space', d('complete')),
                       ('Расширить выделение', 'Alt+Shift+→', d('expand_selection')), ('Сузить выделение', 'Alt+Shift+←', d('expand_selection', True)),
                       ('Убрать пробелы в концах строк', 'Ctrl+K, Ctrl+X', d('trim_whitespace'))],
            'Поиск': [('Найти…', 'Ctrl+F', self.show_find), ('Заменить…', 'Ctrl+H', self.show_replace),
                      ('Следующее совпадение', 'F3', self.find_next), ('Предыдущее совпадение', 'Shift+F3', lambda: self.find_next(True)),
                      ('Перейти к строке…', 'Ctrl+G', self.goto_line), ('К парной скобке', 'Ctrl+Shift+\\', d('jump_bracket')),
                      ('Поставить / снять закладку', 'Ctrl+F2', d('toggle_bookmark')), ('Следующая закладка', 'F2', d('next_bookmark')),
                      ('Предыдущая закладка', 'Shift+F2', d('next_bookmark', True)),
                      ('Перейти к функции…', 'Ctrl+Shift+O', self.go_to_symbol)],
            'Вид': [('Свернуть / развернуть блок', 'Ctrl+[', d('toggle_fold')), ('Развернуть блок', 'Ctrl+]', d('unfold_current')),
                    ('Свернуть все блоки', 'Ctrl+Shift+[', d('fold_all')), ('Развернуть всё', 'Ctrl+Shift+]', d('unfold_all')),
                    ('Перенос длинных строк', 'Alt+Z', d('toggle_wrap')), ('Увеличить шрифт', 'Ctrl++', d('zoom', 1)),
                    ('Уменьшить шрифт', 'Ctrl+-', d('zoom', -1)), ('Сбросить размер шрифта', 'Ctrl+0', d('zoom')),
                    ('Следующая вкладка', 'Ctrl+Tab', lambda: self.cycle_tab(1)), ('Предыдущая вкладка', 'Ctrl+Shift+Tab', lambda: self.cycle_tab(-1)),
                    ('Показать / скрыть дерево', 'Ctrl+B', self.toggle_sidebar), ('Показать / скрыть вывод', 'Ctrl+J', self.toggle_output)],
            'Сборка': [('Компиляция', 'F7', self.start_build),
                       ('Прервать текущую операцию', '', self.cancel_build),
                       ('Собрать файлы прошивки', 'Shift+F7', self.start_export),
                       ('Открыть папку прошивки', '', self.open_firmware_folder),
                       ('Компиляция + загрузка…', 'F8', self.start_upload),
                       ('Прошивки, OTA и память…', '', self.open_firmware_manager),
                       ('Прогреть кэш', '', self.start_warmup)],
            'Платы': [('Плата и параметры…', '', self.boards_dialog),
                      ('Менеджер плат…', '', lambda: self.boards_dialog(1)),
                      ('Источники пакетов…', '', lambda: self.boards_dialog(2))],
            'Инструменты': [('Сведения о плате…', '', self.show_board_info),
                            ('Архивировать скетч…', '', self.archive_project),
                            ('Показать скетч', '', self.show_main_ino),
                            ('Сохранить скетч как…', '', self.save_as_project),
                            ('Форматировать скетч в стиле RT_HW', '', self.format_rt_hw_header)],
            'Помощь': [('Все команды…', 'Ctrl+Shift+P', self.command_palette), ('Горячие клавиши', 'F1', self.shortcuts_help),
                       ('Поиск команды по клавишам…', 'Ctrl+K, Ctrl+S', self.search_shortcuts)]
        }

    def make_menus(self):
        bar = tk.Frame(self, bg=NAVY, padx=6, pady=0)
        self.menu_bar = bar
        bar.pack(fill='x')
        self._menus = []
        for title, commands in self.command_groups().items():
            button = tk.Menubutton(bar, text=title, bg=NAVY, fg=NAV_MUTED, activebackground=HOVER,
                                   activeforeground=CYAN, bd=0, padx=7, pady=2, font=FONT_SMALL)
            menu = tk.Menu(button, tearoff=False)
            for name, shortcut, command in commands:
                index = menu.index('end')
                index = 0 if index is None else index + 1
                menu.add_command(label=name, accelerator=shortcut, command=command,
                                 state='normal' if self.command_available(command) else 'disabled')
                self._menus.append((menu, index, command))
            button.configure(menu=menu)
            button.pack(side='left')
        self.settings_menu_button = tk.Button(bar, text='Настройки', command=self.settings_dialog,
            bg=NAVY, fg=NAV_TEXT, activebackground=NAVY, activeforeground=CYAN,
            bd=0, padx=5, pady=0, height=0, highlightthickness=0, relief='flat',
            overrelief='flat', font=FONT_SMALL, cursor='hand2')
        self.settings_menu_button.pack(side='right', padx=(2, 6), pady=0)
        tk.Label(bar, text='F1  клавиши', bg=NAVY, fg=NAV_MUTED, font=FONT_SMALL).pack(side='right', padx=6)

    def update_menu_states(self):
        for menu, index, command in self.__dict__.get('_menus', []):
            try:
                menu.entryconfigure(index, state='normal' if self.command_available(command) else 'disabled')
            except tk.TclError:
                continue
        settings_button = self.__dict__.get('settings_menu_button')
        if settings_button:
            settings_button.configure(state='disabled' if self.busy else 'normal')

    def command_available(self, command):
        method = getattr(command, '__func__', None)
        name = getattr(method, '__name__', '')
        if name == 'cancel_build':
            return bool(self.busy and getattr(self.service, 'can_cancel', False))
        tools = {'show_board_info', 'archive_project', 'show_main_ino',
                 'save_as_project', 'format_rt_hw_header'}
        if name in tools:
            return not (self.busy or self.hardware_busy or self.service.running or
                        bool(self.upload_dialog and self.upload_dialog.winfo_exists()))
        blocked = {'open_project', 'new_project', 'settings_dialog', 'start_build',
                   'start_export', 'start_upload', 'open_firmware_manager', 'start_warmup'}
        return not (self.busy and name in blocked)

    def bind_shortcuts(self):
        self.chord_pending = False
        self.chord_job = None
        self.bind_class('StudioChords', '<KeyPress>', self.chord_key)
        self.bind_class('StudioShortcuts', '<KeyPress>', self.global_key)
        self.install_shortcuts(self)

    def install_shortcuts(self, widget):
        tags = widget.bindtags()
        if 'StudioShortcuts' not in tags:
            widget.bindtags(('StudioChords', tags[0], 'StudioShortcuts')+tags[1:])
        for child in widget.winfo_children():
            self.install_shortcuts(child)

    def global_key(self, event):
        key = key_name(event)
        ctrl, shift, alt = modifiers(event)
        widget = event.widget
        # Explicit VK routing also fixes RU-layout copy/paste in search/settings fields.
        virtual = None
        if ctrl and not alt:
            virtual = {'c': 'Copy', 'x': 'Cut', 'v': 'Paste', 'z': 'Redo' if shift else 'Undo',
                       'y': 'Redo', 'insert': 'Copy'}.get(key)
        elif shift and not ctrl and not alt:
            virtual = {'insert': 'Paste', 'delete': 'Cut'}.get(key)
        if isinstance(widget, (tk.Text, tk.Entry, ttk.Entry, ttk.Combobox)):
            if ctrl and key == 'a':
                if isinstance(widget, tk.Text):
                    widget.tag_add('sel', '1.0', 'end-1c')
                else:
                    widget.selection_range(0, 'end')
                return 'break'
            if virtual:
                widget.event_generate('<<%s>>' % virtual)
                return 'break'
        if widget.winfo_toplevel() is not self:
            return None
        command = None
        if ctrl and not alt:
            command = {'o': self.go_to_symbol if shift else self.open_project, 'n': self.new_project, 's': self.save_all_action if shift else self.save_current,
                       'w': self.close_tab, 'f': self.show_find, 'h': self.show_replace, 'g': self.goto_line,
                       'p': self.command_palette if shift else self.quick_open, 'b': self.toggle_sidebar,
                       'j': self.toggle_output, 'tab': lambda: self.cycle_tab(-1 if shift else 1)}.get(key)
            if shift and key == 't':
                command = self.reopen_tab
        elif alt and not ctrl and key == 'z':
            command = lambda: self.doc_action('toggle_wrap')
        elif not ctrl and not alt:
            command = {'f1': self.shortcuts_help, 'f3': lambda: self.find_next(shift),
                       'f7': self.start_export if shift else self.start_build,
                       'f8': self.start_upload}.get(key)
            if key == 'escape' and self.find_bar.winfo_ismapped():
                command = self.hide_find
        if command:
            if not self.command_available(command):
                self.set_status('Команда временно недоступна во время текущей операции')
                return 'break'
            command()
            return 'break'
        return None

    def chord_key(self, event):
        if event.widget.winfo_toplevel() is not self:
            return None
        key = key_name(event)
        ctrl, shift, alt = modifiers(event)
        if getattr(event, 'keycode', 0) in (16, 17, 18) or key in ('control_l', 'control_r', 'shift_l', 'shift_r', 'alt_l', 'alt_r'):
            return None
        if self.chord_pending:
            self.cancel_chord()
            if key == 'escape':
                return 'break'
            actions = {'0': lambda: self.doc_action('fold_all'), 'j': lambda: self.doc_action('unfold_all'),
                       'l': lambda: self.doc_action('toggle_fold'), 'c': lambda: self.doc_action('toggle_comment', True),
                       'u': lambda: self.doc_action('toggle_comment', False), 'x': lambda: self.doc_action('trim_whitespace'),
                       's': self.search_shortcuts}
            if ctrl and not alt and key in actions:
                actions[key]()
            else:
                self.set_status('Комбинация Ctrl+K отменена: такой команды нет')
            return 'break'
        if ctrl and not shift and not alt and key == 'k':
            self.chord_pending = True
            self.chord_status = self.status_text.cget('text')
            self.set_status('Ctrl+K…  Ctrl+0 — свернуть всё · Ctrl+J — развернуть · Ctrl+S — клавиши')
            self.chord_job = self.after(3000, self.cancel_chord)
            return 'break'
        return None

    def cancel_chord(self):
        if self.chord_job:
            self.after_cancel(self.chord_job)
            self.chord_job = None
        if self.chord_pending:
            self.set_status(getattr(self, 'chord_status', 'Готов'))
        self.chord_pending = False

    def search_shortcuts(self):
        commands = [(shortcut+' — '+title, action) for items in self.command_groups().values()
                    for title, shortcut, action in items if shortcut and action != self.search_shortcuts]
        self.choices_dialog('Команды и сочетания клавиш', commands)

    def go_to_symbol(self):
        doc = self.active_doc()
        if not doc:
            return
        commands = []
        for name, offset in function_symbols(doc.content()):
            index = doc.index_at(offset)
            commands.append((name+'()    ·    строка '+index.split('.')[0], lambda i=index: doc.navigate(i)))
        if not commands:
            self.set_status('В текущем файле не найдены обычные определения функций C/C++')
            return
        self.choices_dialog('Функции текущего файла · Ctrl+Shift+O', commands)

    def reopen_tab(self):
        history = getattr(self, 'closed_tabs', [])
        while history:
            path, readonly, cursor = history.pop()
            if path.is_file():
                doc = self.open_doc(path, readonly)
                if doc:
                    doc.navigate(cursor)
                return
        self.set_status('Нет закрытых вкладок для восстановления')

    def cycle_tab(self, direction):
        tabs = self.tabs.tabs()
        if tabs:
            index = self.tabs.index('current')
            self.tabs.select(tabs[(index+direction) % len(tabs)])
            if self.active_doc():
                self.active_doc().text.focus_set()

    def toggle_sidebar(self):
        if str(self.sidebar_widget) in tuple(map(str, self.outer.panes())):
            self.sidebar_width = self.sidebar_widget.winfo_width()
            self.outer.forget(self.sidebar_widget)
        else:
            self.outer.add(self.sidebar_widget, before=self.workarea, width=getattr(self, 'sidebar_width', 210), minsize=170)

    def toggle_output(self):
        if str(self.output_area) in tuple(map(str, self.workarea.panes())):
            self.output_height = self.output_area.winfo_height()
            self.workarea.forget(self.output_area)
        else:
            self.workarea.add(self.output_area, height=max(80, getattr(self, 'output_height', 100)), minsize=80, stretch='never')

    def make_find_bar(self, parent):
        self.find_bar = tk.Frame(parent, bg=PANEL, highlightbackground=BORDER, highlightthickness=1)
        header = dialog_header(self.find_bar, 'Поиск и замена', compact=True)
        ttk.Button(header, text='×', width=2, style='Header.TButton', command=self.hide_find).pack(side='right')
        body = tk.Frame(self.find_bar, bg=PANEL, padx=SECTION_PAD, pady=12)
        body.pack(fill='x')
        body.columnconfigure(1, weight=1)
        self.find_var, self.replace_var = tk.StringVar(), tk.StringVar()
        self.find_case, self.find_word = tk.BooleanVar(), tk.BooleanVar()
        tk.Label(body, text='Найти', width=9, anchor='w', bg=PANEL, fg=MUTED, font=FONT_SMALL).grid(row=0, column=0, sticky='w', padx=(0, CONTROL_GAP))
        self.find_entry = ttk.Entry(body, textvariable=self.find_var, width=29)
        self.find_entry.grid(row=0, column=1, sticky='ew')
        self.find_entry.bind('<Return>', lambda e: (self.find_next(), 'break')[1])
        self.find_entry.bind('<Shift-Return>', lambda e: (self.find_next(True), 'break')[1])
        navigation = tk.Frame(body, bg=PANEL)
        navigation.grid(row=0, column=2, padx=(CONTROL_GAP, 0))
        ttk.Button(navigation, text='↑', width=3, command=lambda: self.find_next(True)).pack(side='left', padx=(0, CONTROL_GAP))
        ttk.Button(navigation, text='↓', width=3, command=self.find_next).pack(side='left')
        options = tk.Frame(body, bg=PANEL)
        options.grid(row=1, column=0, columnspan=3, sticky='ew', pady=(CONTROL_GAP, 0))
        for title, var in (('Аа', self.find_case), ('Слово целиком', self.find_word)):
            ttk.Checkbutton(options, text=title, variable=var, command=self.highlight_matches).pack(side='left', padx=(0, SECTION_PAD))
        self.find_count = tk.Label(options, text='', bg=PANEL, fg=MUTED, font=FONT_SMALL)
        self.find_count.pack(side='right')
        self.replace_row = tk.Frame(body, bg=PANEL)
        self.replace_row.columnconfigure(1, weight=1)
        tk.Label(self.replace_row, text='Заменить', width=9, anchor='w', bg=PANEL, fg=MUTED, font=FONT_SMALL).grid(row=0, column=0, sticky='w', padx=(0, CONTROL_GAP))
        self.replace_entry = ttk.Entry(self.replace_row, textvariable=self.replace_var, width=29)
        self.replace_entry.grid(row=0, column=1, sticky='ew')
        self.replace_entry.bind('<Return>', lambda e: (self.replace_one(), 'break')[1])
        actions = tk.Frame(self.replace_row, bg=PANEL)
        actions.grid(row=0, column=2, padx=(CONTROL_GAP, 0))
        ttk.Button(actions, text='Заменить', style='Accent.TButton', command=self.replace_one).pack(side='left', padx=(0, CONTROL_GAP))
        ttk.Button(actions, text='Заменить всё', command=self.replace_all).pack(side='left')
        self.find_var.trace_add('write', lambda *a: self.highlight_matches())

    def show_find(self, replace=False):
        doc = self.active_doc()
        if not doc:
            return
        selection = doc.selection()
        if selection:
            value = doc.text.get(*selection)
            if '\n' not in value:
                self.find_var.set(value)
        self.find_bar.pack(fill='x', before=self.tabs, padx=12, pady=(0, 12))
        if replace:
            self.replace_row.grid(row=2, column=0, columnspan=3, sticky='ew', pady=(12, 0))
        self.find_entry.focus_set()
        self.find_entry.selection_range(0, 'end')
        self.highlight_matches()

    def show_replace(self):
        self.show_find(replace=True)

    def hide_find(self):
        self.find_bar.pack_forget()
        self.replace_row.grid_remove()
        if self.active_doc():
            self.active_doc().text.focus_set()

    def matches(self):
        doc, needle = self.active_doc(), self.find_var.get()
        if not doc or not needle:
            return []
        pattern = re.escape(needle)
        if self.find_word.get():
            pattern = r'(?<!\w)'+pattern+r'(?!\w)'
        flags = 0 if self.find_case.get() else re.IGNORECASE
        return [(m.start(), m.end()) for m in re.finditer(pattern, doc.content(), flags)]

    def highlight_matches(self):
        doc = self.active_doc()
        if not doc:
            return
        doc.text.tag_remove('search', '1.0', 'end')
        matches = self.matches()
        for start, end in matches[:5000]:
            doc.text.tag_add('search', doc.index_at(start), doc.index_at(end))
        self.find_count.configure(text=('%d совпадений' % len(matches)) if self.find_var.get() else '')

    def show_match(self, match):
        doc = self.active_doc()
        start, end = (doc.index_at(offset) for offset in match)
        doc.reveal(start)
        doc.reveal(end)
        doc.text.mark_set('insert', start)
        doc.text.see(start)
        doc.text.tag_remove('sel', '1.0', 'end')
        doc.text.tag_add('sel', start, end)
        doc.cursor_changed()

    def find_next(self, backward=False):
        doc, matches = self.active_doc(), self.matches()
        if not doc or not self.find_var.get():
            self.show_find()
            return
        if not matches:
            return
        pos = doc.offset('insert')
        selection = doc.selection()
        selected = tuple(doc.offset(index) for index in selection) if selection else None
        if backward:
            choices = [match for match in matches if match[0] < pos]
            match = choices[-1] if choices else matches[-1]
        else:
            choices = [match for match in matches if match[0] >= pos and match != selected]
            match = choices[0] if choices else matches[0]
        self.show_match(match)

    def replace_one(self):
        doc = self.active_doc()
        if not doc or doc.readonly:
            self.set_status('Замена доступна только в редактируемом файле проекта')
            return
        selection = doc.selection()
        selected = tuple(doc.offset(index) for index in selection) if selection else None
        if selected not in self.matches():
            self.find_next()
            return
        with doc.transaction():
            doc.replace_selection(self.replace_var.get())
        self.highlight_matches()
        self.find_next()

    def replace_all(self):
        doc = self.active_doc()
        if not doc or doc.readonly:
            self.set_status('Замена доступна только в редактируемом файле проекта')
            return
        matches = self.matches()
        if not matches:
            return
        doc.unfold_all()
        with doc.transaction():
            for start, end in reversed(matches):
                doc.text.replace(doc.index_at(start), doc.index_at(end), self.replace_var.get())
            doc.text.tag_remove('sel', '1.0', 'end')
        self.highlight_matches()
        self.set_status('Заменено совпадений: %d · Ctrl+Z отменяет всю замену' % len(matches))

    def choices_dialog(self, title, commands):
        dialog = tk.Toplevel(self)
        dialog.withdraw()
        dialog.title(title)
        dialog.configure(bg=PANEL)
        dialog.transient(self)
        dialog.minsize(660, 440)
        dialog_header(dialog, title.split(' · ', 1)[0], 'Введите название, чтобы сузить список.')
        footer = dialog_footer(dialog)
        tk.Label(footer, text='Enter — выбрать     ↑ ↓ — перемещение     Esc — закрыть',
                 bg=PANEL, fg=MUTED, font=FONT_SMALL).pack(side='left')
        query = tk.StringVar()
        entry = ttk.Entry(dialog, textvariable=query)
        entry.pack(fill='x', padx=DIALOG_PAD, pady=(SECTION_PAD, 12))
        listing = ttk.Treeview(dialog, columns=('shortcut',), show='tree', selectmode='browse', style='Dialog.Treeview')
        listing.column('#0', width=440)
        listing.column('shortcut', width=180, stretch=False, anchor='e')
        listing.tag_configure('unavailable', foreground=MUTED)
        listing.pack(fill='both', expand=True, padx=DIALOG_PAD, pady=(0, SECTION_PAD))
        visible = []
        def filter_commands(*_args):
            visible[:] = [cmd for cmd in commands if query.get().lower() in cmd[0].lower()]
            listing.delete(*listing.get_children())
            for index, item in enumerate(visible):
                unavailable = not self.command_available(item[1])
                listing.insert('', 'end', iid=str(index), text=item[0], values=(item[2] if len(item) > 2 else '',),
                               tags=('unavailable',) if unavailable else ())
            if visible:
                listing.selection_set('0')
        def execute(_event=None):
            if listing.selection():
                item = visible[int(listing.selection()[0])]
                if not self.command_available(item[1]):
                    self.set_status('Команда недоступна во время текущей операции')
                    return 'break'
                action = item[1]
                dialog.destroy()
                self.after_idle(action)
            return 'break'
        def move(delta):
            if visible:
                current = int(listing.selection()[0]) if listing.selection() else 0
                selected = (current+delta) % len(visible)
                listing.selection_set(str(selected))
                listing.see(str(selected))
            return 'break'
        query.trace_add('write', filter_commands)
        entry.bind('<Return>', execute)
        entry.bind('<Down>', lambda e: move(1))
        entry.bind('<Up>', lambda e: move(-1))
        listing.bind('<Return>', execute)
        listing.bind('<Double-1>', execute)
        dialog.bind('<Escape>', lambda e: dialog.destroy())
        ttk.Button(footer, text='Выбрать', style='Accent.TButton', command=execute).pack(side='right')
        self.install_shortcuts(dialog)
        filter_commands()
        center_dialog(dialog, self, size=(760, 520))
        dialog.deiconify()
        entry.focus_set()
        dialog.grab_set()

    def command_palette(self):
        commands = [(group+' · '+title, action, shortcut)
                    for group, items in self.command_groups().items() for title, shortcut, action in items
                    if action != self.command_palette]
        self.choices_dialog('Все команды · Среда прошивки для FLProg', commands)

    def quick_open(self):
        commands = [(str(path.relative_to(self.project)), lambda p=path: self.open_doc(p))
                    for path in self.tree_paths.values() if path.is_file()] if self.project else []
        self.choices_dialog('Быстро открыть файл · Ctrl+P', sorted(commands, key=lambda item: item[0].lower()))

    def shortcuts_help(self):
        dialog = tk.Toplevel(self)
        dialog.title('Горячие клавиши · Среда прошивки для FLProg')
        dialog.configure(bg=PANEL)
        dialog.geometry('780x660')
        dialog.transient(self)
        text = tk.Text(dialog, bg=BG, fg=FG, font=FONT_UI, padx=24, pady=20, wrap='word', bd=0,
                       tabs=(210,), spacing1=2, spacing3=3)
        scroll = ttk.Scrollbar(dialog, command=text.yview)
        scroll.pack(side='right', fill='y')
        text.pack(fill='both', expand=True)
        text.configure(yscrollcommand=scroll.set)
        text.tag_configure('title', foreground=ACCENT, font=FONT_HEADING)
        for group, commands in self.command_groups().items():
            text.insert('end', group+'\n', 'title')
            for title, shortcut, _fn in commands:
                if shortcut:
                    text.insert('end', '%s\t%s\n' % (shortcut, title))
            text.insert('end', '\n')
        text.insert('end', 'Также: Ctrl+колесо — размер шрифта; Ctrl+Insert / Shift+Insert — копировать / вставить;\n'
                    'Alt+Shift+↑/↓ — дублировать строки; щелчок по стрелке слева — свернуть блок.\n'
                    'Сворачивание не изменяет исходник. Закладки действуют до закрытия вкладки.\n'
                    'Ctrl+Space предлагает слова текущего файла и шаблоны if / for / while / switch / setup / loop.\n'
                    'Сочетания Ctrl работают и при русской раскладке.\n')
        text.configure(state='disabled')
        self.install_shortcuts(dialog)
        dialog.bind('<Escape>', lambda e: dialog.destroy())
