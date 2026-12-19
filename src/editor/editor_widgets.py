"""Native code editing, folding and navigation for the FLProg firmware environment."""
from __future__ import annotations
from contextlib import contextmanager
import re
import tkinter as tk
from tkinter import ttk
from code_structure import KEYWORDS, scan
from editor_offsets import LineOffsetMap
from editor_keys import key_name, modifiers
from editor_theme import (BG, PANEL, SURFACE, FG, MUTED, ACCENT, BORDER, SELECT,
                          UI_FAMILY, FONT_LOG)


def _color_luminance(color):
    """Return a simple perceived brightness estimate for a #RRGGBB color."""
    red, green, blue = (int(color[index:index+2], 16) for index in (1, 3, 5))
    return (0.2126 * red + 0.7152 * green + 0.0722 * blue) / 255


LIGHT_SYNTAX_COLORS = {
    'comment': '#526b57', 'string': '#83521c', 'number': '#60418f',
    'keyword': '#145a8e', 'preproc': '#783b78',
}
DARK_SYNTAX_COLORS = {
    'comment': '#7fa98e', 'string': '#d6b98c', 'number': '#b8a5dc',
    'keyword': '#7bb7ee', 'preproc': '#c5a0c8',
}


def _syntax_colors_for_background(background):
    return LIGHT_SYNTAX_COLORS if _color_luminance(background) >= 0.62 else DARK_SYNTAX_COLORS


LIGHT_EDITOR = _color_luminance(BG) >= 0.62
SYNTAX_COLORS = _syntax_colors_for_background(BG)
# FONT_LOG is sourced from the active appearance profile. Keep code readable
# even when a profile requests a smaller size, and preserve it as the zoom reset.
EDITOR_FONT_FAMILY = FONT_LOG[0]
EDITOR_BASE_FONT_SIZE = max(11, int(FONT_LOG[1]))

SNIPPETS = {
    'if': 'if (|condition) {\n    \n}',
    'for': 'for (int |i = 0; i < 10; ++i) {\n    \n}',
    'while': 'while (|condition) {\n    \n}',
    'switch': 'switch (|value) {\n    case 0:\n        break;\n    default:\n        break;\n}',
    'setup': 'void setup() {\n    |\n}', 'loop': 'void loop() {\n    |\n}'
}

class CodeTab(ttk.Frame):
    def __init__(self, parent, path, source, changed, cursor, readonly=False):
        super().__init__(parent)
        # open_doc has already read these bytes to decode the source.  Keep the
        # attribute for save conflict checks without causing a second disk read.
        self.path, self.saved_text, self.disk_bytes = path, source, None
        self.readonly, self.dirty = readonly, False
        self.revision = 0
        self.changed_callback, self.cursor_callback = changed, cursor
        self.highlight_job = self.redraw_job = self.dirty_job = None
        self.search_refresh_callback = None
        self.folded, self.fold_lines, self.pairs, self.bookmarks = {}, {}, {}, []
        self.fold_serial = self.bookmark_serial = 0
        self.structure_source = None
        self.offset_map = LineOffsetMap(source)
        self.offset_revision = 0
        self.offset_edit_modified = False
        self.font_size, self.wrap = EDITOR_BASE_FONT_SIZE, False
        self.completion = None
        self.selection_steps = []
        self.selection_source = None
        self.gutter = tk.Canvas(self, width=78, bg=BG, highlightthickness=0, cursor='hand2')
        self.gutter.grid(row=0, column=0, sticky='ns')
        self.gutter.bind('<Button-1>', self.gutter_click)
        self.text = tk.Text(self, wrap='none', undo=True, maxundo=500, font=(EDITOR_FONT_FAMILY, self.font_size),
            bg=BG, fg=FG, insertbackground=ACCENT, selectbackground=SELECT, selectforeground=FG,
            bd=0, highlightthickness=0, padx=10, pady=12, tabs=(32,), spacing1=1, spacing3=1,
            exportselection=False)
        self.text.grid(row=0, column=1, sticky='nsew')
        self.vscroll = ttk.Scrollbar(self, command=self.text.yview)
        self.vscroll.grid(row=0, column=2, sticky='ns')
        self.hscroll = ttk.Scrollbar(self, orient='horizontal', command=self.text.xview)
        self.hscroll.grid(row=1, column=1, sticky='ew')
        self.text.configure(yscrollcommand=self.scrolled, xscrollcommand=self.xscrolled)
        self.rowconfigure(0, weight=1)
        self.columnconfigure(1, weight=1)
        for tag, color in SYNTAX_COLORS.items():
            self.text.tag_configure(tag, foreground=color)
        self.text.tag_configure('current', background=SURFACE if LIGHT_EDITOR else '#102944')
        self.text.tag_configure('search', background='#554a31', foreground='#e8d6a6')
        self.text.tag_configure('bracket', background='#254d67', foreground='#b2d4ef')
        self.text.insert('1.0', source)
        self.text.mark_set('insert', '1.0')
        self.text.edit_reset()
        self.text.edit_modified(False)
        self.text.bind('<<Modified>>', self.modified)
        self.text.bind('<KeyPress>', self.on_key)
        self.text.bind('<KeyRelease>', self.cursor_changed)
        self.text.bind('<ButtonRelease-1>', self.cursor_changed)
        self.text.bind('<Configure>', self.schedule_redraw)
        self.text.bind('<Button-3>', self.context_menu)
        self.text.bind('<Control-MouseWheel>', self.wheel_zoom)
        for virtual, fn in (('Copy', self.copy), ('Cut', self.cut), ('Paste', self.paste),
                            ('Undo', self.undo), ('Redo', self.redo), ('SelectAll', self.select_all)):
            self.text.bind('<<%s>>' % virtual, lambda e, action=fn: action())
        if readonly:
            self.text.configure(state='disabled')
        self.highlight_job = self.after_idle(self.highlight)
        self.cursor_changed()

    def content(self):
        return self.text.get('1.0', 'end-1c')

    def offset(self, index):
        self.ensure_offset_map()
        return self.offset_map.offset(self.text.index(index))

    def index_at(self, offset):
        self.ensure_offset_map()
        return self.offset_map.index(offset)

    def ensure_offset_map(self):
        modified = bool(self.text.edit_modified())
        if self.offset_revision != self.revision or (modified and not self.offset_edit_modified):
            self.update_offset_map(self.content())

    def update_offset_map(self, source):
        self.offset_map = LineOffsetMap(source)
        self.offset_revision = self.revision
        self.offset_edit_modified = bool(self.text.edit_modified())

    def selection(self):
        try:
            return self.text.index('sel.first'), self.text.index('sel.last')
        except tk.TclError:
            return None

    @contextmanager
    def transaction(self):
        self.text.edit_separator()
        self.text.configure(autoseparators=False)
        try:
            yield
        finally:
            self.text.configure(autoseparators=True)
            self.text.edit_separator()
            self.cursor_changed()

    def modified(self, _event=None):
        if not self.text.edit_modified():
            return
        self.text.edit_modified(False)
        self.revision += 1
        self.offset_revision = -1
        self.offset_edit_modified = False
        self.dirty = True
        self.changed_callback(self)
        if self.highlight_job:
            self.after_cancel(self.highlight_job)
        # Delay the full lexical scan until typing pauses.  Revision checks
        # keep bracket highlighting correct while the old structure is stale.
        self.highlight_job = self.after(300, self.highlight)
        if self.dirty_job:
            self.after_cancel(self.dirty_job)
        self.dirty_job = self.after(180, self.refresh_dirty)
        self.schedule_redraw()

    def refresh_dirty(self):
        self.dirty_job = None
        dirty = self.content() != self.saved_text
        if dirty != self.dirty:
            self.dirty = dirty
            self.changed_callback(self)

    def mark_saved(self):
        self.saved_text, self.disk_bytes = self.content(), self.path.read_bytes()
        self.dirty = False
        if self.dirty_job:
            self.after_cancel(self.dirty_job)
            self.dirty_job = None
        self.changed_callback(self)

    def ensure_structure(self):
        if self.revision != getattr(self, 'structure_revision', -1):
            self.highlight()

    def highlight(self):
        if self.highlight_job:
            self.after_cancel(self.highlight_job)
            self.highlight_job = None
        source = self.content()
        self.update_offset_map(source)
        spans, self.pairs = scan(source)
        self.structure_source = source
        self.structure_revision = self.revision
        for tag in ('comment', 'string', 'number', 'keyword', 'preproc'):
            self.text.tag_remove(tag, '1.0', 'end')
        grouped = {}
        for tag, start, end in spans:
            grouped.setdefault(tag, []).extend((self.offset_map.index(start), self.offset_map.index(end)))
        # One Tcl call per chunk instead of one Python/Tcl round trip per token.
        for tag, indices in grouped.items():
            for begin in range(0, len(indices), 400):
                self.text.tag_add(tag, *indices[begin:begin+400])
        self.fold_lines = {}
        for start, end in self.pairs.items():
            if start >= end or source[start] != '{':
                continue
            first, last = int(self.index_at(start).split('.')[0]), int(self.index_at(end).split('.')[0])
            if last > first + 1 and (first not in self.fold_lines or self.fold_lines[first][1] < end):
                self.fold_lines[first] = (start, end)
        for tag, marks in list(self.folded.items()):
            start, end = (self.offset(mark) for mark in marks)
            line = int(self.text.index(marks[0]).split('.')[0])
            if self.pairs.get(start) != end or self.fold_lines.get(line) != (start, end):
                self.remove_fold(tag)
            else:
                self.text.tag_remove(tag, '1.0', 'end')
                self.text.tag_add(tag, marks[0]+' linestart+1line', marks[1]+' linestart')
        self.text.tag_lower('current')
        self.text.tag_raise('bracket')
        self.text.tag_raise('sel')
        self.highlight_bracket()
        self.schedule_redraw()

    def scrolled(self, first, last):
        self.vscroll.set(first, last)
        self.schedule_redraw()
        if self.search_refresh_callback:
            self.search_refresh_callback()

    def xscrolled(self, first, last):
        self.hscroll.set(first, last)
        if self.search_refresh_callback:
            self.search_refresh_callback()

    def schedule_redraw(self, _event=None):
        if self.redraw_job is None:
            self.redraw_job = self.after_idle(self.redraw)

    def redraw(self):
        self.redraw_job = None
        self.gutter.delete('all')
        index, previous_line = self.text.index('@0,0'), None
        active = self.text.index('insert').split('.')[0]
        folded_lines = {int(self.text.index(m[0]).split('.')[0]) for m in self.folded.values()}
        bookmarked = {self.text.index(m).split('.')[0] for m in self.bookmarks}
        while True:
            info = self.text.dlineinfo(index)
            if info is None:
                break
            line = index.split('.')[0]
            if line != previous_line:
                self.gutter.create_text(51, info[1], anchor='ne', text=line, font=(EDITOR_FONT_FAMILY, self.font_size-1),
                    fill=ACCENT if line == active else MUTED)
                if int(line) in self.fold_lines:
                    self.gutter.create_text(66, info[1], anchor='n', text='▸' if int(line) in folded_lines else '▾',
                        font=(UI_FAMILY, self.font_size-1), fill=ACCENT if int(line) in folded_lines else MUTED)
                if line in bookmarked:
                    self.gutter.create_oval(5, info[1]+5, 11, info[1]+11, fill='#79b8ff', outline='')
            previous_line = line
            next_index = self.text.index(index+' +1displaylines')
            if next_index == index:
                break
            index = next_index

    def cursor_changed(self, _event=None):
        if '__current_start' in self.text.mark_names():
            self.text.tag_remove('current', '__current_start', '__current_end')
        self.text.mark_set('__current_start', 'insert linestart')
        self.text.mark_set('__current_end', 'insert lineend+1c')
        self.text.mark_gravity('__current_start', 'left')
        self.text.mark_gravity('__current_end', 'right')
        self.text.tag_add('current', '__current_start', '__current_end')
        self.text.tag_lower('current')
        self.highlight_bracket()
        self.schedule_redraw()
        self.cursor_callback(self)

    def highlight_bracket(self):
        if '__bracket_start' in self.text.mark_names():
            self.text.tag_remove('bracket', '__bracket_start', '__bracket_end')
            self.text.mark_unset('__bracket_start', '__bracket_end')
        if self.revision != getattr(self, 'structure_revision', -1):
            return
        pos = self.offset('insert')
        for candidate in (pos, pos-1):
            if candidate in self.pairs:
                for offset in (candidate, self.pairs[candidate]):
                    self.text.tag_add('bracket', self.index_at(offset), self.index_at(offset+1))
                first = min(candidate, self.pairs[candidate])
                self.text.mark_set('__bracket_start', self.index_at(first))
                self.text.mark_set('__bracket_end', self.index_at(max(candidate, self.pairs[candidate])+1))
                self.text.mark_gravity('__bracket_start', 'left')
                self.text.mark_gravity('__bracket_end', 'right')
                break

    def jump_bracket(self):
        self.ensure_structure()
        pos = self.offset('insert')
        for candidate in (pos, pos-1):
            if candidate in self.pairs:
                self.navigate(self.index_at(self.pairs[candidate]))
                break
        return 'break'

    def navigate(self, index):
        self.reveal(index)
        self.text.mark_set('insert', index)
        self.text.see('insert')
        self.text.focus_set()
        self.cursor_changed()

    def remove_fold(self, tag):
        self.text.tag_delete(tag)
        for mark in self.folded.pop(tag):
            self.text.mark_unset(mark)

    def reveal(self, index):
        index = self.text.index(index)
        for tag, (start, end) in list(self.folded.items()):
            if self.text.compare(index, '>', start) and self.text.compare(index, '<', end):
                self.remove_fold(tag)
        self.schedule_redraw()

    def toggle_fold(self, line=None):
        self.ensure_structure()
        line = int(self.text.index('insert').split('.')[0]) if line is None else int(line)
        if line not in self.fold_lines:
            candidates = [row for row, (_a, b) in self.fold_lines.items()
                          if row <= line <= int(self.index_at(b).split('.')[0])]
            if not candidates:
                return 'break'
            line = max(candidates)
        for tag, marks in list(self.folded.items()):
            if int(self.text.index(marks[0]).split('.')[0]) == line:
                self.remove_fold(tag)
                self.schedule_redraw()
                return 'break'
        start, end = self.fold_lines[line]
        self.fold_serial += 1
        tag = '__fold_%d' % self.fold_serial
        marks = (tag+'_start', tag+'_end')
        for mark, offset in zip(marks, (start, end)):
            self.text.mark_set(mark, self.index_at(offset))
            self.text.mark_gravity(mark, 'right')
        self.folded[tag] = marks
        self.text.tag_configure(tag, elide=True)
        self.text.tag_add(tag, '%d.0' % (line+1), marks[1]+' linestart')
        if start < self.offset('insert') < end:
            self.text.mark_set('insert', marks[0])
        self.cursor_changed()
        return 'break'

    def fold_all(self):
        self.ensure_structure()
        self.unfold_all()
        # Fold outer blocks only; opening them reveals their nested blocks normally.
        hidden_until = -1
        for line, (start, end) in sorted(self.fold_lines.items()):
            if start > hidden_until:
                self.toggle_fold(line)
                hidden_until = end
        return 'break'

    def unfold_all(self):
        for tag in list(self.folded):
            self.remove_fold(tag)
        self.schedule_redraw()
        return 'break'

    def unfold_current(self):
        line = int(self.text.index('insert').split('.')[0])
        candidates = [(int(self.text.index(m[0]).split('.')[0]), tag) for tag, m in self.folded.items()
                      if int(self.text.index(m[0]).split('.')[0]) <= line <= int(self.text.index(m[1]).split('.')[0])]
        if candidates:
            self.remove_fold(max(candidates)[1])
            self.schedule_redraw()
        return 'break'

    def gutter_click(self, event):
        line = int(self.text.index('@0,%d' % event.y).split('.')[0])
        if event.x >= 56:
            self.toggle_fold(line)
        elif event.x < 17:
            self.toggle_bookmark(line)
        else:
            self.text.mark_set('insert', '%d.0' % line)
            self.select_line()

    def toggle_bookmark(self, line=None):
        line = str(line or self.text.index('insert').split('.')[0])
        for mark in self.bookmarks:
            if self.text.index(mark).split('.')[0] == line:
                self.text.mark_unset(mark)
                self.bookmarks.remove(mark)
                self.schedule_redraw()
                return 'break'
        self.bookmark_serial += 1
        mark = '__bookmark_%d' % self.bookmark_serial
        self.text.mark_set(mark, line+'.0')
        self.bookmarks.append(mark)
        self.schedule_redraw()
        return 'break'

    def next_bookmark(self, backward=False):
        rows = sorted({int(self.text.index(mark).split('.')[0]) for mark in self.bookmarks})
        if rows:
            current = int(self.text.index('insert').split('.')[0])
            choices = [row for row in rows if row < current] if backward else [row for row in rows if row > current]
            row = (choices[-1] if choices else rows[-1]) if backward else (choices[0] if choices else rows[0])
            self.navigate('%d.0' % row)
        return 'break'

    def select_all(self):
        self.text.tag_add('sel', '1.0', 'end-1c')
        return 'break'

    def select_line(self):
        self.text.tag_remove('sel', '1.0', 'end')
        self.text.tag_add('sel', 'insert linestart', 'insert lineend+1c')
        return 'break'

    def copy(self):
        bounds = self.selection() or (self.text.index('insert linestart'), self.text.index('insert lineend+1c'))
        value = self.text.get(*bounds)
        if value:
            self.clipboard_clear()
            self.clipboard_append(value)
        return 'break'

    def cut(self):
        if not self.readonly:
            if not self.selection():
                self.select_line()
            self.copy()
            with self.transaction():
                self.text.delete('sel.first', 'sel.last')
        return 'break'

    def replace_selection(self, value):
        bounds = self.selection()
        if bounds:
            self.reveal(bounds[0])
            self.text.mark_set('insert', bounds[0])
            self.text.delete(*bounds)
        self.text.tag_remove('sel', '1.0', 'end')
        self.reveal('insert')
        self.text.insert('insert', value)

    def paste(self):
        if not self.readonly:
            try:
                value = self.clipboard_get().replace('\r\n', '\n').replace('\r', '\n')
            except tk.TclError:
                return 'break'
            with self.transaction():
                self.replace_selection(value)
        return 'break'

    def undo(self):
        if not self.readonly:
            try:
                self.text.edit_undo()
                self.reveal('insert')
                self.cursor_changed()
            except tk.TclError:
                pass
        return 'break'

    def redo(self):
        if not self.readonly:
            try:
                self.text.edit_redo()
                self.reveal('insert')
                self.cursor_changed()
            except tk.TclError:
                pass
        return 'break'

    def selected_lines(self):
        bounds = self.selection()
        if bounds:
            return int(bounds[0].split('.')[0]), int(self.text.index(bounds[1]+'-1c').split('.')[0])
        row = int(self.text.index('insert').split('.')[0])
        return row, row

    def indent(self, backward=False):
        if self.readonly:
            return 'break'
        first, last = self.selected_lines()
        selected = bool(self.selection())
        with self.transaction():
            if not selected and not backward:
                self.text.insert('insert', '    ')
            else:
                for row in range(first, last+1):
                    if backward:
                        prefix = self.text.get('%d.0' % row, '%d.4' % row)
                        count = 1 if prefix.startswith('\t') else min(4, len(prefix)-len(prefix.lstrip(' ')))
                        self.text.delete('%d.0' % row, '%d.%d' % (row, count))
                    else:
                        self.text.insert('%d.0' % row, '    ')
                if selected:
                    self.text.tag_add('sel', '%d.0' % first, '%d.end' % last)
        return 'break'

    def newline(self):
        if not self.readonly:
            with self.transaction():
                if self.selection():
                    self.replace_selection('')
                before = self.text.get('insert linestart', 'insert')
                after = self.text.get('insert', 'insert lineend')
                prefix = re.match(r'[ \t]*', before).group()
                extra = '    ' if before.rstrip().endswith('{') else ''
                if extra and after.lstrip().startswith('}'):
                    self.text.delete('insert', 'insert+%dc' % (len(after)-len(after.lstrip())))
                    position = self.text.index('insert')
                    self.text.insert('insert', '\n'+prefix+extra+'\n'+prefix)
                    self.text.mark_set('insert', position+'+%dc' % (1+len(prefix+extra)))
                else:
                    self.text.insert('insert', '\n'+prefix+extra)
        return 'break'

    def toggle_comment(self, force=None):
        if self.readonly:
            return 'break'
        first, last = self.selected_lines()
        lines = [self.text.get('%d.0' % n, '%d.end' % n) for n in range(first, last+1)]
        nonempty = [line for line in lines if line.strip()]
        uncomment = bool(nonempty) and all(line.lstrip().startswith('//') for line in nonempty)
        if force is not None:
            uncomment = not force
        with self.transaction():
            for row, line in reversed(list(zip(range(first, last+1), lines))):
                col = len(line)-len(line.lstrip())
                if uncomment and line[col:].startswith('//'):
                    count = 3 if line[col:col+3] == '// ' else 2
                    self.text.delete('%d.%d' % (row, col), '%d.%d' % (row, col+count))
                elif not uncomment and not (force is True and line[col:].startswith('//')):
                    self.text.insert('%d.%d' % (row, col), '// ')
        return 'break'

    def expand_selection(self, shrink=False):
        self.ensure_structure()
        source = self.content()
        bounds = self.selection()
        current = tuple(self.offset(index) for index in bounds) if bounds else (self.offset('insert'),)*2
        if self.selection_source != source or not self.selection_steps or self.selection_steps[-1] != current:
            self.selection_steps, self.selection_source = [current], source
        if shrink:
            if len(self.selection_steps) < 2:
                return 'break'
            self.selection_steps.pop()
            selected = self.selection_steps[-1]
        else:
            candidates = [(0, len(source))]
            for match in re.finditer(r'\w+', source):
                if match.start() <= current[0] <= match.end():
                    candidates.append(match.span())
            row_start = self.offset(self.index_at(current[0])+' linestart')
            row_end = self.offset(self.index_at(current[1])+' lineend')
            candidates.append((row_start, row_end))
            for start, end in self.pairs.items():
                if start < end:
                    candidates.extend(((start+1, end), (start, end+1)))
            containing = [span for span in candidates if span != current and span[0] <= current[0]
                          and span[1] >= current[1] and span[0] != span[1]]
            if not containing:
                return 'break'
            selected = min(containing, key=lambda span: (span[1]-span[0], -span[0]))
            self.selection_steps.append(selected)
        self.text.tag_remove('sel', '1.0', 'end')
        self.reveal(self.index_at(selected[0]))
        self.reveal(self.index_at(selected[1]))
        if selected[0] != selected[1]:
            self.text.tag_add('sel', self.index_at(selected[0]), self.index_at(selected[1]))
        self.text.mark_set('insert', self.index_at(selected[0]))
        self.text.see('insert')
        self.cursor_changed()
        return 'break'

    def trim_whitespace(self):
        if self.readonly:
            return 'break'
        matches = list(re.finditer(r'[ \t]+(?=\n|$)', self.content()))
        if matches:
            with self.transaction():
                for match in reversed(matches):
                    self.text.delete(self.index_at(match.start()), self.index_at(match.end()))
        return 'break'

    def duplicate_lines(self, above=False):
        if self.readonly:
            return 'break'
        first, last = self.selected_lines()
        value = self.text.get('%d.0' % first, '%d.end' % last)
        with self.transaction():
            if above:
                self.text.insert('%d.0' % first, value+'\n')
                self.text.mark_set('insert', '%d.0' % first)
            else:
                self.text.insert('%d.end' % last, '\n'+value)
                self.text.mark_set('insert', '%d.0' % (last+1))
            self.text.tag_remove('sel', '1.0', 'end')
        return 'break'

    def move_lines(self, down=False):
        if self.readonly:
            return 'break'
        first, last = self.selected_lines()
        rows = self.content().split('\n')
        if (not down and first == 1) or (down and last >= len(rows)):
            return 'break'
        start, end = (first-1, last+1) if down else (first-2, last)
        region = rows[start:end]
        rotated = [region[-1]]+region[:-1] if down else region[1:]+region[:1]
        with self.transaction():
            self.text.replace('%d.0' % (start+1), '%d.end' % end, '\n'.join(rotated))
            shift = 1 if down else -1
            self.text.tag_remove('sel', '1.0', 'end')
            self.text.tag_add('sel', '%d.0' % (first+shift), '%d.end' % (last+shift))
            self.text.mark_set('insert', '%d.0' % (first+shift))
        return 'break'

    def delete_lines(self):
        if not self.readonly:
            first, last = self.selected_lines()
            with self.transaction():
                if self.text.compare('%d.end' % last, '==', 'end-1c') and first > 1:
                    self.text.delete('%d.end' % (first-1), 'end-1c')
                else:
                    self.text.delete('%d.0' % first, '%d.0' % (last+1))
        return 'break'

    def insert_line(self, above=False):
        if not self.readonly:
            with self.transaction():
                self.text.tag_remove('sel', '1.0', 'end')
                row = int(self.text.index('insert').split('.')[0])
                prefix = re.match(r'[ \t]*', self.text.get('%d.0' % row, '%d.end' % row)).group()
                if above:
                    self.text.insert('%d.0' % row, prefix+'\n')
                    self.text.mark_set('insert', '%d.%d' % (row, len(prefix)))
                else:
                    self.text.insert('%d.end' % row, '\n'+prefix)
                    self.text.mark_set('insert', '%d.%d' % (row+1, len(prefix)))
        return 'break'

    def smart_symbol(self, char):
        if self.readonly:
            return None
        partners = {'(': ')', '[': ']', '{': '}', '"': '"', "'": "'"}
        selected = self.selection()
        if char in partners and selected:
            value = self.text.get(*selected)
            with self.transaction():
                self.replace_selection(char+value+partners[char])
            return 'break'
        following = self.text.get('insert', 'insert+1c')
        if char in ')]}' and following == char:
            self.text.mark_set('insert', 'insert+1c')
            return 'break'
        # Quotes inside a string and symbols inside comments retain normal typing.
        self.ensure_structure()
        tags = self.text.tag_names('insert-1c')
        if char in ('"', "'") and following == char and 'string' in tags:
            self.text.mark_set('insert', 'insert+1c')
            return 'break'
        if 'comment' in tags or 'string' in tags:
            return None
        if char in partners and (not following or following.isspace() or following in ')]};,'):
            with self.transaction():
                self.text.insert('insert', char+partners[char])
                self.text.mark_set('insert', 'insert-1c')
            return 'break'
        return None

    def zoom(self, delta=0):
        self.font_size = max(9, min(28, self.font_size+delta)) if delta else EDITOR_BASE_FONT_SIZE
        self.text.configure(font=(EDITOR_FONT_FAMILY, self.font_size), tabs=(int(self.font_size*8/3),))
        self.schedule_redraw()
        return 'break'

    def wheel_zoom(self, event):
        return self.zoom(1 if event.delta > 0 else -1)

    def toggle_wrap(self):
        self.wrap = not self.wrap
        self.text.configure(wrap='word' if self.wrap else 'none')
        self.hscroll.grid_remove() if self.wrap else self.hscroll.grid()
        self.schedule_redraw()

    def complete(self):
        if self.readonly:
            return 'break'
        self.close_completion()
        before = self.text.get('insert linestart', 'insert')
        match = re.search(r'[A-Za-z_]\w*$', before)
        prefix = match.group() if match else ''
        words = set(KEYWORDS) | set(re.findall(r'\b[A-Za-z_]\w{2,}\b', self.content())) | set(SNIPPETS)
        self.completion_words = sorted(word for word in words if word.startswith(prefix))[:60]
        if not self.completion_words:
            return 'break'
        self.completion_start = self.text.index('insert-%dc' % len(prefix))
        self.completion = tk.Toplevel(self)
        self.completion.overrideredirect(True)
        self.completion.transient(self.winfo_toplevel())
        self.completion_list = tk.Listbox(self.completion, bg=PANEL, fg=FG, selectbackground=SELECT,
            font=FONT_LOG, bd=0, highlightthickness=1, highlightbackground=BORDER, highlightcolor=ACCENT,
            width=34, height=min(8, len(self.completion_words)), exportselection=False)
        self.completion_list.pack()
        for word in self.completion_words:
            self.completion_list.insert('end', word+('  · шаблон' if word in SNIPPETS else ''))
        self.completion_list.selection_set(0)
        self.completion_list.bind('<Double-1>', lambda e: self.accept_completion())
        self.completion_list.bind('<Return>', lambda e: self.accept_completion())
        self.completion_list.bind('<Escape>', lambda e: self.close_completion())
        box = self.text.bbox('insert') or (0, 0, 0, 20)
        x, y = self.text.winfo_rootx()+box[0], self.text.winfo_rooty()+box[1]+box[3]
        self.completion.update_idletasks()
        x = min(x, self.winfo_screenwidth()-self.completion.winfo_reqwidth()-10)
        if y+self.completion.winfo_reqheight() > self.winfo_screenheight()-50:
            y -= self.completion.winfo_reqheight()+box[3]
        self.completion.geometry('+%d+%d' % (max(0, x), max(0, y)))
        return 'break'

    def accept_completion(self):
        if not self.completion or not self.completion_list.curselection():
            return 'break'
        word = self.completion_words[self.completion_list.curselection()[0]]
        template = SNIPPETS.get(word, word+'|')
        indent = re.match(r'[ \t]*', self.text.get('insert linestart', 'insert')).group()
        template = template.replace('\n', '\n'+indent)
        cursor = template.index('|')
        start = self.completion_start
        with self.transaction():
            self.text.delete(start, 'insert')
            self.text.insert(start, template.replace('|', ''))
            self.text.mark_set('insert', start+'+%dc' % cursor)
        self.close_completion()
        self.text.focus_set()
        return 'break'

    def close_completion(self):
        if self.completion:
            self.completion.destroy()
            self.completion = None
        return 'break'

    def on_key(self, event):
        key = key_name(event)
        ctrl, shift, alt = modifiers(event)
        if self.completion:
            if key in ('up', 'down'):
                current = self.completion_list.curselection()[0]
                row = (current+(1 if key == 'down' else -1)) % len(self.completion_words)
                self.completion_list.selection_clear(0, 'end')
                self.completion_list.selection_set(row)
                self.completion_list.see(row)
                return 'break'
            if key in ('return', 'tab'):
                return self.accept_completion()
            self.close_completion()
            if key == 'escape':
                return 'break'
        if ctrl and not alt:
            commands = {'c': self.copy, 'x': self.cut, 'v': self.paste, 'a': self.select_all,
                'z': self.redo if shift else self.undo, 'y': self.redo, 'l': self.select_line,
                'slash': self.toggle_comment, 'd': self.duplicate_lines, 'space': self.complete,
                'return': lambda: self.insert_line(shift), 'equal': lambda: self.zoom(1),
                'minus': lambda: self.zoom(-1), '0': self.zoom, 'insert': self.copy,
                'bracketleft': self.fold_all if shift else self.toggle_fold,
                'bracketright': self.unfold_all if shift else self.unfold_current,
                'f2': self.toggle_bookmark}
            if shift and key == 'k':
                return self.delete_lines()
            if shift and key == 'backslash':
                return self.jump_bracket()
            if key in commands:
                commands[key]()
                return 'break'
        if alt and not ctrl and key in ('up', 'down'):
            return self.duplicate_lines(above=key == 'up') if shift else self.move_lines(down=key == 'down')
        if alt and shift and not ctrl and key in ('left', 'right'):
            return self.expand_selection(shrink=key == 'left')
        if not ctrl and not alt:
            if key == 'insert' and shift:
                return self.paste()
            if key == 'delete' and shift:
                return self.cut()
            if key == 'tab':
                return self.indent(shift)
            if key == 'return':
                return self.newline()
            if key == 'f2':
                return self.next_bookmark(shift)
            if key == 'backspace' and not self.readonly and not self.selection():
                if self.text.get('insert-1c', 'insert+1c') in ('()', '[]', '{}', '""', "''"):
                    with self.transaction():
                        self.text.delete('insert-1c', 'insert+1c')
                    return 'break'
            if getattr(event, 'char', '') in ('(', ')', '[', ']', '{', '}', '"', "'"):
                return self.smart_symbol(event.char)
        return None

    def context_menu(self, event):
        self.text.focus_set()
        menu = tk.Menu(self, tearoff=False, bg=PANEL, fg=FG)
        commands = [('Отменить', 'Ctrl+Z', self.undo, True), ('Повторить', 'Ctrl+Y', self.redo, True),
            ('Вырезать', 'Ctrl+X', self.cut, True), ('Копировать', 'Ctrl+C', self.copy, False),
            ('Вставить', 'Ctrl+V', self.paste, True), ('Выделить всё', 'Ctrl+A', self.select_all, False),
            ('Дублировать строки', 'Ctrl+D', self.duplicate_lines, True),
            ('Комментарий', 'Ctrl+/', self.toggle_comment, True),
            ('Свернуть / развернуть блок', 'Ctrl+[', self.toggle_fold, False),
            ('Развернуть всё', 'Ctrl+Shift+]', self.unfold_all, False),
            ('К парной скобке', 'Ctrl+Shift+\\', self.jump_bracket, False)]
        for title, shortcut, fn, edits in commands:
            menu.add_command(label=title, accelerator=shortcut, command=fn,
                             state='disabled' if self.readonly and edits else 'normal')
        try:
            menu.tk_popup(event.x_root, event.y_root)
        finally:
            menu.grab_release()

    def destroy(self):
        self.close_completion()
        for attribute in ('highlight_job', 'redraw_job', 'dirty_job'):
            token = getattr(self, attribute, None)
            if token:
                try:
                    self.after_cancel(token)
                except tk.TclError:
                    pass  # The timer or interpreter may already have been removed.
                setattr(self, attribute, None)
        super().destroy()
