"""Safe synthetic Tk microbenchmark for editor token painting and index conversion.

Run with the Python 3.8 GUI runtime. It creates only an in-memory Tk Text widget;
it does not import or launch the IDE, open files, or access a device.
"""
import statistics
import sys
import time
import tkinter as tk
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src' / 'editor'))
from code_structure import scan
from editor_offsets import LineOffsetMap


def measure(fn, rounds=3):
    values = []
    for _ in range(rounds):
        start = time.perf_counter()
        fn()
        values.append((time.perf_counter() - start) * 1000)
    return statistics.median(values)


def main():
    root = tk.Tk()
    root.withdraw()
    text = tk.Text(root, undo=False)
    text.pack()
    source = ('void setup() {\n    int value = 42; // число\n    Serial.println("привет");\n}\n' * 300)
    text.insert('1.0', source)
    spans, _pairs = scan(source)
    for tag in ('comment', 'string', 'number', 'keyword', 'preproc'):
        text.tag_configure(tag)

    def old_full_highlight():
        for tag in ('comment', 'string', 'number', 'keyword', 'preproc'):
            text.tag_remove(tag, '1.0', 'end')
        for tag, start, end in spans:
            text.tag_add(tag, text.index('1.0+%dc' % start), text.index('1.0+%dc' % end))

    def grouped_highlight():
        for tag in ('comment', 'string', 'number', 'keyword', 'preproc'):
            text.tag_remove(tag, '1.0', 'end')
        grouped = {}
        offset_map = LineOffsetMap(source)
        for tag, start, end in spans:
            grouped.setdefault(tag, []).extend((offset_map.index(start), offset_map.index(end)))
        for tag, indices in grouped.items():
            for offset in range(0, len(indices), 400):
                text.tag_add(tag, *indices[offset:offset+400])

    target = '850.20'
    target_index = text.index(target)
    offset_map = LineOffsetMap(source)
    old_offset = measure(lambda: len(text.get('1.0', target_index)), 10)
    new_offset = measure(lambda: offset_map.offset(target_index), 10)
    old_paint = measure(old_full_highlight, 2)
    new_paint = measure(grouped_highlight, 2)
    print('Synthetic Tk document: %d chars, %d lexical spans' % (len(source), len(spans)))
    print('Cursor offset old full get: %.3f ms; LineOffsetMap: %.3f ms' % (old_offset, new_offset))
    print('Syntax painting old per-span Tcl conversion: %.2f ms; LineOffsetMap + grouped Tcl: %.2f ms' % (old_paint, new_paint))
    root.destroy()


if __name__ == '__main__':
    main()
