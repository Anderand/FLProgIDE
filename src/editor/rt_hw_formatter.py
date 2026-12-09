"""Narrow formatter for FLProg RT_HW board metadata comment groups."""
from __future__ import annotations

import re


_BOARD_LINE = re.compile(r'^(?P<indent>[ \t]*)//Плата:(?P<number>[0-9]+)[ \t]*$')
_NAME_LINE = re.compile(r'^(?P<indent>[ \t]*)//Наименование:(?P<value>.*)$')
_COMMENTS_LINE = re.compile(r'^(?P<indent>[ \t]*)//Комментарии:(?P<value>.*)$')
_FORMATTED_BOARD = re.compile(r'^(?P<indent>[ \t]*)// Плата:(?P<number>[0-9]+) {14}(?P<name>.*)$')
_SEPARATOR = '//' + ('=' * 136)


def _split_eol(line):
    if line.endswith('\r\n'):
        return line[:-2], '\r\n'
    if line.endswith('\n') or line.endswith('\r'):
        return line[:-1], line[-1:]
    return line, ''


def format_rt_hw_board_headers(source):
    """Format only complete, consecutive RT_HW board metadata groups."""
    if not isinstance(source, str) or not source:
        return source, 0
    lines = source.splitlines(keepends=True)
    changed = 0
    index = 0
    while index + 2 < len(lines):
        board_text, first_eol = _split_eol(lines[index])
        name_text, second_eol = _split_eol(lines[index + 1])
        comments_text, final_eol = _split_eol(lines[index + 2])
        board = _BOARD_LINE.fullmatch(board_text)
        name = _NAME_LINE.fullmatch(name_text)
        comments = _COMMENTS_LINE.fullmatch(comments_text)
        previous_text = _split_eol(lines[index - 1])[0] if index else ''
        has_separator = board and previous_text == board.group('indent') + _SEPARATOR
        if board and name and comments and first_eol and second_eol and not has_separator:
            indent = board.group('indent')
            name_value = name.group('value').lstrip(' \t')
            comments_value = comments.group('value').lstrip(' \t')
            normalized = (
                indent + _SEPARATOR + first_eol,
                indent + '// Плата:' + board.group('number') + (' ' * 14)
                + name_value + first_eol,
                indent + '// Комментарии:' + comments_value + second_eol,
                indent + _SEPARATOR + final_eol,
            )
            lines[index:index + 3] = normalized
            changed += 1
            index += 4
        else:
            index += 1
    return ''.join(lines), changed


def has_formatted_rt_hw_board_headers(source):
    """Return whether source contains at least one normalized four-line group."""
    if not isinstance(source, str) or not source:
        return False
    lines = source.splitlines()
    for index in range(len(lines) - 3):
        board = _FORMATTED_BOARD.fullmatch(lines[index + 1])
        if board is None:
            continue
        comments = lines[index + 2].startswith('// Комментарии:')
        separator = (lines[index] == board.group('indent') + _SEPARATOR and
                     lines[index + 3] == board.group('indent') + _SEPARATOR)
        if comments and separator:
            return True
    return False


def format_rt_hw_file(path):
    """Format the copied UTF-8 sketch while preserving BOM and line endings."""
    from pathlib import Path

    path = Path(path)
    raw = path.read_bytes()
    source = raw.decode('utf-8-sig')
    formatted, count = format_rt_hw_board_headers(source)
    if count:
        encoding = 'utf-8-sig' if raw.startswith(b'\xef\xbb\xbf') else 'utf-8'
        path.write_bytes(formatted.encode(encoding))
    return count
