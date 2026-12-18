"""Discoverable editor actions, keyboard routing, find and replace."""
import os
import bisect
import re
import tkinter as tk
from tkinter import ttk
from editor_keys import key_name, modifiers
from editor_widgets import BG, PANEL, FG, MUTED, ACCENT
from code_structure import function_symbols
from editor_search import MatchIndex, SearchWorker, next_match, replace_matches
from editor_theme import (SURFACE, SELECT, BORDER, NAVY, NAV_TEXT, NAV_MUTED, CYAN, HOVER,
                          FONT_UI, FONT_SMALL, FONT_HEADING, FONT_TITLE,
                          DIALOG_PAD, SECTION_PAD, CONTROL_GAP, center_dialog,
                          dialog_header, dialog_footer, dialog_body)

class _EditorMenu:
    """Command entries shared by the menu bar and its transient popup."""
    def __init__(self):
        self.entries = []

    def add_command(self, **entry):
        self.entries.append(entry)

    def entryconfigure(self, index, **options):
        self.entries[index].update(options)

    def entrycget(self, index, option):
        return self.entries[index][option]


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
                     ('Проекты из FLProg…', '', self.show_transfer_history),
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
        self.close_editor_menu()
        bar = tk.Frame(self, bg=NAVY, padx=6, pady=0)
        self.menu_bar = bar
        bar.pack(fill='x')
        self._menus = []
        self._menu_buttons = []
        self._menu_models = {}
        if not getattr(self, '_menu_keys_bound', False):
            self.bind('<F10>', self.first_editor_menu, add='+')
            self._menu_keys_bound = True
        for title, commands in self.command_groups().items():
            button = tk.Button(bar, text=title, bg=NAVY, fg=NAV_MUTED,
                activebackground=HOVER, activeforeground=CYAN, bd=0,
                padx=7, pady=2, font=FONT_SMALL, relief='flat', takefocus=True)
            menu = _EditorMenu()
            for name, shortcut, command in commands:
                index = len(menu.entries)
                menu.add_command(label=name, accelerator=shortcut, command=command,
                    state='normal' if self.command_available(command) else 'disabled')
                self._menus.append((menu, index, command))
            button.pack(side='left')
            self._menu_buttons.append(button)
            self._menu_models[button] = menu
            button.bind('<ButtonPress-1>', lambda e, b=button: self.menu_button_press(b))
            button.bind('<ButtonRelease-1>', lambda e: 'break')
            button.bind('<Motion>', self.switch_open_menu)
            for key in ('<space>', '<Return>', '<Down>', '<Up>'):
                button.bind(key, lambda e, b=button: self.keyboard_open_menu(b))
            button.bind('<Left>', lambda e, b=button: self.move_menu_button(b, -1))
            button.bind('<Right>', lambda e, b=button: self.move_menu_button(b, 1))
        self.settings_menu_button = tk.Button(bar, text='Настройки', command=self.settings_dialog,
            bg=NAVY, fg=NAV_TEXT, activebackground=NAVY, activeforeground=CYAN,
            bd=0, padx=5, pady=0, height=0, highlightthickness=0, relief='flat',
            overrelief='flat', font=FONT_SMALL, cursor='hand2')
        self.settings_menu_button.pack(side='right', padx=(2, 6), pady=0)
        tk.Label(bar, text='F1  клавиши', bg=NAVY, fg=NAV_MUTED, font=FONT_SMALL).pack(side='right', padx=6)

    def menu_button_at(self, x, y):
        for button in self.__dict__.get('_menu_buttons', ()):
            try:
                left, top = button.winfo_rootx(), button.winfo_rooty()
                if (left <= x < left + button.winfo_width() and
                        top <= y < top + button.winfo_height()):
                    return button
            except tk.TclError:
                continue
        return None

    def first_editor_menu(self, _event=None):
        if self._menu_buttons:
            self.keyboard_open_menu(self._menu_buttons[0])
        return 'break'

    def move_menu_button(self, button, delta):
        buttons = self._menu_buttons
        if button in buttons:
            target = buttons[(buttons.index(button) + delta) % len(buttons)]
            target.focus_set()
            if getattr(self, '_menu_popup', None):
                self.keyboard_open_menu(target)
        return 'break'

    def menu_button_press(self, button):
        if getattr(self, '_open_menu_button', None) is button:
            self.close_editor_menu()
        else:
            self.open_editor_menu(button)
        return 'break'

    def keyboard_open_menu(self, button):
        self.open_editor_menu(button, keyboard=True)
        return 'break'

    def switch_open_menu(self, event):
        current = getattr(self, '_open_menu_button', None)
        if current is not None:
            button = self.menu_button_at(event.x_root, event.y_root)
            if button is not None and button is not current:
                self.open_editor_menu(button)

    def open_editor_menu(self, button, keyboard=False):
        if getattr(self, '_menu_popup', None) is None:
            try:
                self._menu_previous_focus = self.focus_get()
            except (tk.TclError, KeyError):
                self._menu_previous_focus = None
        self.close_editor_menu()
        menu = self._menu_models[button]
        popup = tk.Toplevel(self)
        popup.withdraw()
        popup.overrideredirect(True)
        popup.transient(self)
        popup.configure(bg=BORDER)
        self._menu_popup = popup
        self._open_menu_button = button
        self._menu_active = None
        self._menu_pressed_entry = None
        self._menu_rows = []
        button.configure(bg=HOVER, fg=CYAN)
        for index, entry in enumerate(menu.entries):
            row = tk.Frame(popup, bg=NAVY)
            row.pack(fill='x', padx=1, pady=0)
            label = tk.Label(row, text=entry['label'], bg=NAVY,
                fg=NAV_TEXT if entry['state'] == 'normal' else NAV_MUTED,
                font=FONT_SMALL, anchor='w', padx=10, pady=4)
            label.pack(side='left', fill='x', expand=True)
            shortcut = tk.Label(row, text=entry['accelerator'], bg=NAVY,
                fg=NAV_MUTED, font=FONT_SMALL, anchor='e', padx=10)
            shortcut.pack(side='right')
            self._menu_rows.append((row, label, shortcut))
        popup.update_idletasks()
        x = button.winfo_rootx()
        y = button.winfo_rooty() + button.winfo_height()
        x = min(x, max(0, popup.winfo_screenwidth() - popup.winfo_reqwidth()))
        y = min(y, max(0, popup.winfo_screenheight() - popup.winfo_reqheight()))
        popup.geometry('+%d+%d' % (x, y))
        popup.deiconify()
        popup.lift()
        popup.bind('<Motion>', self.editor_menu_motion)
        popup.bind('<ButtonPress-1>', self.editor_menu_click)
        popup.bind('<ButtonRelease-1>', self.editor_menu_release)
        popup.bind('<Escape>', lambda e: self.close_editor_menu() or 'break')
        popup.bind('<Up>', lambda e: self.move_menu_entry(-1))
        popup.bind('<Down>', lambda e: self.move_menu_entry(1))
        popup.bind('<Left>', lambda e: self.move_menu_button(button, -1))
        popup.bind('<Right>', lambda e: self.move_menu_button(button, 1))
        popup.bind('<Return>', lambda e: self.invoke_menu_entry() or 'break')
        popup.bind('<space>', lambda e: self.invoke_menu_entry() or 'break')
        popup.bind('<FocusOut>', lambda e: self.after_idle(self.check_menu_focus, popup))
        popup.update_idletasks()
        if popup.winfo_viewable():
            popup.grab_set()
            popup.focus_set()
        else:
            self.after_idle(self.activate_editor_menu, popup)
        if keyboard:
            self.move_menu_entry(1)

    def activate_editor_menu(self, popup):
        if getattr(self, '_menu_popup', None) is not popup:
            return
        try:
            if popup.winfo_viewable():
                popup.grab_set()
                popup.focus_set()
            else:
                self.close_editor_menu(restore_focus=False)
        except tk.TclError:
            self.close_editor_menu(restore_focus=False)

    def check_menu_focus(self, popup):
        if getattr(self, '_menu_popup', None) is not popup:
            return
        try:
            focus = self.focus_get()
            if focus is None or focus.winfo_toplevel() is not popup:
                self.close_editor_menu(restore_focus=False)
        except (tk.TclError, KeyError):
            self.close_editor_menu(restore_focus=False)

    def editor_menu_motion(self, event):
        button = self.menu_button_at(event.x_root, event.y_root)
        if button is not None and button is not self._open_menu_button:
            self.open_editor_menu(button)
            return
        index = self.menu_entry_at(event.x_root, event.y_root)
        self.highlight_menu_entry(index)

    def menu_entry_at(self, x, y):
        for index, (row, _label, _shortcut) in enumerate(self._menu_rows):
            left, top = row.winfo_rootx(), row.winfo_rooty()
            if left <= x < left + row.winfo_width() and top <= y < top + row.winfo_height():
                return index
        return None

    def highlight_menu_entry(self, index):
        menu = self._menu_models[self._open_menu_button]
        if index is not None and menu.entries[index]['state'] != 'normal':
            index = None
        self._menu_active = index
        for i, widgets in enumerate(self._menu_rows):
            for widget in widgets:
                widget.configure(bg=HOVER if i == index else NAVY)

    def move_menu_entry(self, delta):
        menu = self._menu_models[self._open_menu_button]
        available = [i for i, entry in enumerate(menu.entries) if entry['state'] == 'normal']
        if available:
            current = getattr(self, '_menu_active', None)
            if current in available:
                index = available[(available.index(current) + delta) % len(available)]
            else:
                index = available[0 if delta > 0 else -1]
            self.highlight_menu_entry(index)
        return 'break'

    def editor_menu_click(self, event):
        button = self.menu_button_at(event.x_root, event.y_root)
        if button is not None:
            self.menu_button_press(button)
            return 'break'
        index = self.menu_entry_at(event.x_root, event.y_root)
        if index is None:
            self.close_editor_menu()
        else:
            self.highlight_menu_entry(index)
            self._menu_pressed_entry = index
        return 'break'

    def editor_menu_release(self, event):
        index = self.menu_entry_at(event.x_root, event.y_root)
        pressed, self._menu_pressed_entry = self._menu_pressed_entry, None
        if pressed is not None and index == pressed:
            self.highlight_menu_entry(index)
            self.invoke_menu_entry()
        return 'break'

    def invoke_menu_entry(self):
        index = getattr(self, '_menu_active', None)
        if index is None:
            return
        entry = self._menu_models[self._open_menu_button].entries[index]
        if entry['state'] != 'normal':
            return
        command = entry['command']
        self.close_editor_menu()
        self.after_idle(command)

    def close_editor_menu(self, restore_focus=True):
        popup = getattr(self, '_menu_popup', None)
        button = getattr(self, '_open_menu_button', None)
        self._menu_popup = None
        self._open_menu_button = None
        if restore_focus and button is not None:
            try:
                previous = getattr(self, '_menu_previous_focus', None)
                target = previous if previous is not None and previous.winfo_exists() else button
                target.focus_set()
            except tk.TclError:
                pass
        if popup is not None:
            try:
                popup.grab_release()
                popup.destroy()
            except tk.TclError:
                pass
        if button is not None:
            try:
                button.configure(bg=NAVY, fg=NAV_MUTED)
            except tk.TclError:
                pass

    def update_menu_states(self):
        for menu, index, command in self.__dict__.get('_menus', []):
            try:
                menu.entryconfigure(index, state='normal' if self.command_available(command) else 'disabled')
            except tk.TclError:
                continue
        button = getattr(self, '_open_menu_button', None)
        if button is not None and getattr(self, '_menu_popup', None) is not None:
            for entry, (_row, label, shortcut) in zip(self._menu_models[button].entries, self._menu_rows):
                label.configure(fg=NAV_TEXT if entry['state'] == 'normal' else NAV_MUTED)
                shortcut.configure(fg=NAV_MUTED)
            self.highlight_menu_entry(self._menu_active)
        settings_button = self.__dict__.get('settings_menu_button')
        if settings_button:
            settings_button.configure(state='disabled' if self.busy else 'normal')

    def command_available(self, command):
        method = getattr(command, '__func__', None)
        name = getattr(method, '__name__', '')
        if name == 'cancel_build':
            return bool(self.busy and getattr(self.service, 'can_cancel', False))
        tools = {'show_board_info', 'show_transfer_history', 'archive_project', 'show_main_ino',
                 'save_as_project', 'format_rt_hw_header'}
        if name in tools:
            return not (self.busy or self.hardware_busy or self.service.running or
                        bool(self.upload_dialog and self.upload_dialog.winfo_exists()))
        blocked = {'open_project', 'new_project', 'settings_dialog', 'start_build',
                   'start_export', 'start_upload', 'open_firmware_manager', 'start_warmup'}
        return not (self.busy and name in blocked)

    def show_transfer_history(self):
        if not self.ensure_idle():
            return
        from transfer_history import TransferHistoryDialog
        dialog = getattr(self, 'transfer_history_dialog', None)
        if dialog and dialog.winfo_exists():
            dialog.lift()
            return dialog
        self.transfer_history_dialog = TransferHistoryDialog(self)
        return self.transfer_history_dialog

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
        self.find_job = None
        self._find_worker = None
        self._find_poll_job = None
        self._find_token = None
        self._find_requested = None
        self._find_pending_action = None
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
            ttk.Checkbutton(options, text=title, variable=var, command=self.schedule_highlight_matches).pack(side='left', padx=(0, SECTION_PAD))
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
        self.find_var.trace_add('write', lambda *a: self.schedule_highlight_matches())

    def schedule_highlight_matches(self):
        if not self.find_bar.winfo_manager():
            return
        doc = self.active_doc()
        if not doc:
            return
        key = self._search_key(doc)
        if key == getattr(doc, '_search_cache_key', None):
            if self.find_job:
                try:
                    self.after_cancel(self.find_job)
                except tk.TclError:
                    pass
            self.find_job = self.after_idle(self._run_scheduled_highlight)
            return
        pending = self._find_pending_action
        self.cancel_find_job()
        if pending and pending[0] is doc and pending[1] in (None, key):
            self._find_pending_action = pending
        self.find_job = self.after(100, self._start_find_search)

    def _run_scheduled_highlight(self):
        self.find_job = None
        self.highlight_matches()

    def _search_key(self, doc):
        return (doc.revision, bool(doc.text.edit_modified()), self.find_var.get(),
                bool(self.find_case.get()), bool(self.find_word.get()))

    def _start_find_search(self):
        self.find_job = None
        doc = self.active_doc()
        if not doc or not self.find_bar.winfo_manager():
            return
        needle = self.find_var.get()
        key = self._search_key(doc)
        if not needle:
            doc._search_cache_matches = MatchIndex()
            doc._search_cache_key = key
            self.highlight_matches(force=True)
            return
        # Tk is read only here, on its owning thread. Regex scanning happens in
        # the one persistent worker and never calls Tk.
        source = doc.content()
        key = self._search_key(doc)
        if self._find_worker is None:
            self._find_worker = SearchWorker()
        token = self._find_worker.submit(key, source, needle,
            bool(self.find_case.get()), bool(self.find_word.get()))
        self._find_token = token
        self._find_requested = (doc, key)
        self.find_count.configure(text='Поиск…')
        self._schedule_find_poll()

    def _schedule_find_poll(self):
        if self._find_poll_job is None:
            self._find_poll_job = self.after(30, self._poll_find_result)

    def _poll_find_result(self):
        self._find_poll_job = None
        if not self._find_worker:
            return
        result = self._find_worker.take_result()
        if result is None:
            if self._find_requested:
                self._schedule_find_poll()
            return
        token, key, matches = result
        request = self._find_requested
        if (request and token == self._find_token and key == request[1] and
                self.active_doc() is request[0] and self.find_bar.winfo_manager() and
                self._search_key(request[0]) == key):
            doc = request[0]
            doc._search_cache_matches = matches
            doc._search_cache_key = key
            self._find_requested = None
            self.highlight_matches(force=True)
            pending, self._find_pending_action = self._find_pending_action, None
            if pending and pending[0] is doc and pending[1] in (None, key):
                action, backward = pending[2], pending[3]
                if action == 'find':
                    self.find_next(backward)
                elif action == 'replace_one':
                    self.replace_one()
                elif action == 'replace_all':
                    self.replace_all()
        elif request:
            self._find_requested = None
            if self.find_bar.winfo_manager() and self.active_doc():
                self.schedule_highlight_matches()

    def cancel_find_job(self):
        if self.find_job:
            try:
                self.after_cancel(self.find_job)
            except tk.TclError:
                pass
            self.find_job = None
        if self._find_worker:
            self._find_worker.cancel()
        self._find_requested = None
        self._find_pending_action = None
        if self._find_poll_job:
            try:
                self.after_cancel(self._find_poll_job)
            except tk.TclError:
                pass
            self._find_poll_job = None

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
        doc.search_refresh_callback = self.schedule_highlight_matches
        if replace:
            self.replace_row.grid(row=2, column=0, columnspan=3, sticky='ew', pady=(12, 0))
        self.find_entry.focus_set()
        self.find_entry.selection_range(0, 'end')
        self.schedule_highlight_matches()
        if not getattr(doc, '_search_configure_bound', False):
            doc.text.bind('<Configure>', lambda _event: self.schedule_highlight_matches(), add='+')
            doc._search_configure_bound = True

    def show_replace(self):
        self.show_find(replace=True)

    def hide_find(self):
        self.cancel_find_job()
        self.find_bar.pack_forget()
        self.replace_row.grid_remove()
        doc = self.active_doc()
        if doc:
            doc.text.tag_remove('search', '1.0', 'end')
            doc._search_highlight_range = None
        if self.active_doc():
            self.active_doc().text.focus_set()

    def matches(self):
        doc, needle = self.active_doc(), self.find_var.get()
        if not doc:
            return MatchIndex()
        key = self._search_key(doc)
        if getattr(doc, '_search_cache_key', None) != key:
            self.schedule_highlight_matches()
            return MatchIndex()
        return getattr(doc, '_search_cache_matches', MatchIndex())

    def highlight_matches(self, force=False):
        doc = self.active_doc()
        if not doc:
            return
        if not self.find_bar.winfo_manager():
            return
        if getattr(self, '_find_doc', None) is not doc:
            old_doc = getattr(self, '_find_doc', None)
            if old_doc:
                try:
                    if old_doc.winfo_exists():
                        old_doc.text.tag_remove('search', '1.0', 'end')
                        old_doc._search_highlight_range = None
                        old_doc._search_cache_matches = None
                        old_doc._search_cache_key = None
                except tk.TclError:
                    pass
            self._find_doc = doc
            doc.search_refresh_callback = self.schedule_highlight_matches
        key = self._search_key(doc)
        if not force and key != getattr(doc, '_search_cache_key', None):
            self.schedule_highlight_matches()
            return
        if key != getattr(doc, '_search_cache_key', None):
            self.schedule_highlight_matches()
            return
        matches = self.matches()
        try:
            top = doc.offset('@0,0')
            bottom = doc.offset('@%d,%d' % (max(1, doc.text.winfo_width()-1),
                                             max(1, doc.text.winfo_height()-1)))
        except tk.TclError:
            top, bottom = 0, 0
        previous = getattr(doc, '_search_highlight_range', None)
        if previous:
            doc.text.tag_remove('search', doc.index_at(previous[0]), doc.index_at(previous[1]))
        if not self.find_var.get():
            doc.text.tag_remove('search', '1.0', 'end')
            doc._search_highlight_range = None
            self.find_count.configure(text='')
            return
        begin = max(0, top-len(self.find_var.get()))
        index = bisect.bisect_left(matches, (begin,))
        indices = []
        painted = 0
        while index < len(matches) and matches[index][0] <= bottom and painted < 500:
            start, end = matches[index]
            if end >= top:
                indices.extend((doc.index_at(start), doc.index_at(end)))
                painted += 1
            index += 1
        for begin in range(0, len(indices), 400):
            doc.text.tag_add('search', *indices[begin:begin+400])
        doc._search_highlight_range = (top, bottom) if indices else None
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
        self.schedule_highlight_matches()

    def find_next(self, backward=False):
        doc, matches = self.active_doc(), self.matches()
        if not doc or not self.find_var.get():
            self.show_find()
            return
        if not matches:
            key = self._search_key(doc)
            if getattr(doc, '_search_cache_key', None) != key:
                self._find_pending_action = (doc, key, 'find', bool(backward))
            return
        pos = doc.offset('insert')
        selection = doc.selection()
        selected = tuple(doc.offset(index) for index in selection) if selection else None
        match = next_match(matches, pos, backward, selected)
        self.show_match(match)

    def replace_one(self):
        doc = self.active_doc()
        if not doc or doc.readonly:
            self.set_status('Замена доступна только в редактируемом файле проекта')
            return
        if getattr(doc, '_search_cache_key', None) != self._search_key(doc):
            self._find_pending_action = (doc, self._search_key(doc), 'replace_one', False)
            self.schedule_highlight_matches()
            return
        selection = doc.selection()
        selected = tuple(doc.offset(index) for index in selection) if selection else None
        if selected not in self.matches():
            if getattr(doc, '_search_cache_key', None) != self._search_key(doc):
                self._find_pending_action = (doc, self._search_key(doc), 'replace_one', False)
            self.find_next()
            return
        with doc.transaction():
            doc.replace_selection(self.replace_var.get())
        self._find_pending_action = (doc, None, 'find', False)
        self.schedule_highlight_matches()

    def replace_all(self):
        doc = self.active_doc()
        if not doc or doc.readonly:
            self.set_status('Замена доступна только в редактируемом файле проекта')
            return
        if getattr(doc, '_search_cache_key', None) != self._search_key(doc):
            self._find_pending_action = (doc, self._search_key(doc), 'replace_all', False)
            self.schedule_highlight_matches()
            return
        matches = self.matches()
        if not matches:
            if getattr(doc, '_search_cache_key', None) != self._search_key(doc):
                self._find_pending_action = (doc, self._search_key(doc), 'replace_all', False)
            return
        doc.unfold_all()
        source = doc.content()
        replaced = replace_matches(source, matches, self.replace_var.get())
        with doc.transaction():
            # One Tk command keeps large replace-all operations in a single
            # undo step and avoids millions of Tcl crossings for dense hits.
            doc.text.replace('1.0', 'end-1c', replaced)
            doc.text.tag_remove('sel', '1.0', 'end')
        self.schedule_highlight_matches()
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
