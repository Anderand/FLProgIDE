"""Apply the selected locale to Tk and ttk presentation text."""
from __future__ import annotations

import tkinter as tk
from tkinter import filedialog, messagebox, ttk

from localization import translate_text

_ACTIVE_LOCALE = 'ru'
_PATCHED = False


def translate_ui_text(template, *args):
    """Translate display text before inserting any explicitly supplied values."""
    if _ACTIVE_LOCALE != 'ru':
        template = translate_text(template, _ACTIVE_LOCALE)
    return template % args if args else template


def _translated(value, option):
    if option in ('text', 'label', 'heading') and isinstance(value, str):
        return translate_text(value, _ACTIVE_LOCALE)
    if option == 'values' and isinstance(value, (tuple, list)):
        return tuple(translate_text(item, _ACTIVE_LOCALE) for item in value)
    if isinstance(value, tuple) and len(value) == 5 and isinstance(value[-1], str):
        return value[:-1] + (translate_text(value[-1], _ACTIVE_LOCALE),)
    return value


def _patch_tk():
    global _PATCHED
    if _PATCHED:
        return

    base_options = tk.BaseWidget._options

    def localized_options(self, cnf, kw=None):
        if isinstance(cnf, dict):
            cnf = {key: _translated(value, key.lstrip('-')) for key, value in cnf.items()}
        if isinstance(kw, dict):
            kw = {key: _translated(value, key.lstrip('-')) for key, value in kw.items()}
        return base_options(self, cnf, kw)

    tk.BaseWidget._options = localized_options

    notebook_add = ttk.Notebook.add

    def localized_notebook_add(self, child, **kw):
        if 'text' in kw:
            kw['text'] = _translated(kw['text'], 'text')
        return notebook_add(self, child, **kw)

    ttk.Notebook.add = localized_notebook_add

    wm_title = tk.Wm.wm_title

    def localized_title(self, string=None):
        if string is not None:
            string = translate_text(string, _ACTIVE_LOCALE)
        return wm_title(self, string)

    tk.Wm.wm_title = localized_title
    tk.Wm.title = localized_title

    messagebox_show = messagebox._show

    def localized_messagebox_show(title=None, message=None, _icon=None, _type=None, **options):
        if _ACTIVE_LOCALE != 'ru':
            title = translate_text(title, _ACTIVE_LOCALE)
            message = translate_text(message, _ACTIVE_LOCALE)
        return messagebox_show(title, message, _icon, _type, **options)

    messagebox._show = localized_messagebox_show

    file_dialog_show = filedialog.Open.show

    def localized_file_dialog_show(self, **options):
        title = options.get('title', self.options.get('title'))
        if _ACTIVE_LOCALE == 'ru' or not isinstance(title, str):
            return file_dialog_show(self, **options)
        options['title'] = translate_text(title, _ACTIVE_LOCALE)
        try:
            return file_dialog_show(self, **options)
        finally:
            # The dialog remembers the caller's title if it is shown again.
            self.options['title'] = title

    for dialog_class in (filedialog.Open, filedialog.SaveAs, filedialog.Directory):
        dialog_class.show = localized_file_dialog_show

    tree_heading = ttk.Treeview.heading

    def localized_tree_heading(self, column, option=None, **options):
        if _ACTIVE_LOCALE != 'ru' and 'text' in options:
            options['text'] = translate_text(options['text'], _ACTIVE_LOCALE)
        return tree_heading(self, column, option, **options)

    ttk.Treeview.heading = localized_tree_heading

    tree_insert = ttk.Treeview.insert

    def localized_tree_insert(self, parent, index, iid=None, *, _translate_text=False, **options):
        if _ACTIVE_LOCALE != 'ru':
            if _translate_text and getattr(self, '_translate_tree_labels', False) and 'text' in options:
                options['text'] = translate_text(options['text'], _ACTIVE_LOCALE)
            column = getattr(self, '_translate_tree_value_column', None)
            values = options.get('values')
            if column is not None and isinstance(values, (list, tuple)) and column < len(values):
                translated = translate_text(values[column], _ACTIVE_LOCALE)
                options['values'] = tuple(values[:column]) + (translated,) + tuple(values[column + 1:])
        return tree_insert(self, parent, index, iid, **options)

    ttk.Treeview.insert = localized_tree_insert

    text_insert = tk.Text.insert

    def localized_text_insert(self, index, chars, *args):
        if _ACTIVE_LOCALE != 'ru' and getattr(self, '_translate_output_text', False):
            chars = translate_text(chars, _ACTIVE_LOCALE)
            if len(args) > 1:
                segments = list(args)
                segments[1::2] = [translate_text(text, _ACTIVE_LOCALE) for text in segments[1::2]]
                args = tuple(segments)
        return text_insert(self, index, chars, *args)

    tk.Text.insert = localized_text_insert
    _PATCHED = True


def install_tk_translation(locale):
    """Set the active locale for subsequently created or configured Tk widgets."""
    global _ACTIVE_LOCALE
    _ACTIVE_LOCALE = locale if isinstance(locale, str) else 'ru'
    _patch_tk()
