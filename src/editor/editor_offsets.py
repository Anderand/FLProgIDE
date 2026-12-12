"""Map Python source offsets to Tk Text line/column indices in one source pass."""
from bisect import bisect_left, bisect_right


class LineOffsetMap:
    """Translate Python character offsets and Tk indices without per-range Tcl calls."""
    def __init__(self, source):
        self.source = source
        self.line_starts = [0]
        self.non_bmp_offsets = []
        for position, char in enumerate(source):
            if char == '\n':
                self.line_starts.append(position + 1)
            elif ord(char) > 0xffff:
                self.non_bmp_offsets.append(position)

    def index(self, offset):
        offset = max(0, min(int(offset), len(self.source)))
        line = bisect_right(self.line_starts, offset) - 1
        start = self.line_starts[line]
        end = self.line_starts[line + 1] - 1 if line + 1 < len(self.line_starts) else len(self.source)
        column = min(offset - start, end - start)
        non_bmp_before = bisect_left(self.non_bmp_offsets, start)
        tcl_column = column + bisect_left(self.non_bmp_offsets, start + column) - non_bmp_before
        return '%d.%d' % (line + 1, tcl_column)

    def offset(self, text_index):
        row, column = text_index.split('.', 1)
        line = max(0, min(int(row) - 1, len(self.line_starts) - 1))
        start = self.line_starts[line]
        end = self.line_starts[line + 1] - 1 if line + 1 < len(self.line_starts) else len(self.source)
        line_length = max(0, end - start)
        units = int(column)
        # Tk uses UTF-16 code units for non-BMP characters on supported builds.
        # A caret should not split a surrogate pair; floor safely if a caller does.
        non_bmp_before = bisect_left(self.non_bmp_offsets, start)
        low, high = 0, line_length
        while low < high:
            middle = (low + high + 1) // 2
            tcl_column = middle + bisect_left(self.non_bmp_offsets, start + middle) - non_bmp_before
            if tcl_column <= units:
                low = middle
            else:
                high = middle - 1
        py_column = low
        return self.line_starts[line] + py_column
