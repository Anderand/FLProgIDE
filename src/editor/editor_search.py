"""Pure search helpers and a single coalescing worker for editor find."""
import bisect
from array import array
import io
import re
import threading


class MatchIndex:
    """Compact sorted match offsets (8 bytes per match on 64-bit Python)."""
    __slots__ = ('starts', 'length')

    def __init__(self, starts=(), length=0):
        self.starts = starts if isinstance(starts, array) and starts.typecode == 'Q' else array('Q', starts)
        self.length = int(length)

    def __len__(self):
        return len(self.starts)

    def __getitem__(self, index):
        if isinstance(index, slice):
            return [self[i] for i in range(*index.indices(len(self)))]
        start = self.starts[index]
        return start, start + self.length

    def __iter__(self):
        length = self.length
        return ((start, start + length) for start in self.starts)

    def __contains__(self, match):
        if not isinstance(match, tuple) or len(match) != 2 or match[1] - match[0] != self.length:
            return False
        index = bisect.bisect_left(self.starts, match[0])
        return index < len(self.starts) and self.starts[index] == match[0]

    def start_at(self, index):
        return self.starts[index]


def _pattern(needle, case_sensitive, whole_word):
    pattern = re.escape(needle)
    if whole_word:
        pattern = r'(?<!\w)' + pattern + r'(?!\w)'
    return re.compile(pattern, 0 if case_sensitive else re.IGNORECASE)


def find_matches(source, needle, case_sensitive=False, whole_word=False):
    """Return list form for existing non-interactive callers and tests."""
    if not needle:
        return []
    return [(match.start(), match.end()) for match in
            _pattern(needle, case_sensitive, whole_word).finditer(source)]


def find_match_index(source, needle, case_sensitive=False, whole_word=False, cancelled=None):
    """Scan a snapshot into compact offsets; return None when superseded."""
    if not needle:
        return MatchIndex((), 0)
    starts = array('Q')
    length = len(needle)
    for number, match in enumerate(_pattern(needle, case_sensitive, whole_word).finditer(source)):
        if number % 1024 == 0 and cancelled and cancelled():
            return None
        starts.append(match.start())
    if cancelled and cancelled():
        return None
    return MatchIndex(starts, length)


def replace_matches(source, matches, replacement):
    """Build one replacement string without per-hit Tk calls or a hit-sized list."""
    output = io.StringIO()
    cursor = 0
    for start, end in matches:
        output.write(source[cursor:start])
        output.write(replacement)
        cursor = end
    output.write(source[cursor:])
    return output.getvalue()


def next_match(matches, position, backward=False, selected=None):
    """Return the wrapped match nearest position with logarithmic navigation."""
    if not matches:
        return None
    starts = matches.starts if isinstance(matches, MatchIndex) else None
    if backward:
        index = (bisect.bisect_left(starts, position) if starts is not None
                 else bisect.bisect_left(matches, (position,))) - 1
        if index < 0:
            index = len(matches) - 1
    else:
        index = (bisect.bisect_left(starts, position) if starts is not None
                 else bisect.bisect_left(matches, (position,)))
        if index == len(matches):
            index = 0
        if matches[index] == selected:
            index = (index + 1) % len(matches)
    return matches[index]


class SearchWorker:
    """One daemon thread; new input replaces queued work and invalidates old work."""
    def __init__(self):
        self._condition = threading.Condition()
        self._pending = None
        self._result = None
        self._generation = 0
        self._thread = threading.Thread(target=self._run, name='editor-search', daemon=True)
        self._thread.start()

    def submit(self, key, source, needle, case_sensitive=False, whole_word=False):
        with self._condition:
            self._generation += 1
            token = self._generation
            self._pending = (token, key, source, needle, case_sensitive, whole_word)
            self._result = None
            self._condition.notify()
            return token

    def cancel(self):
        with self._condition:
            self._generation += 1
            self._pending = None
            self._result = None
            self._condition.notify()

    def take_result(self):
        with self._condition:
            result, self._result = self._result, None
            return result

    def _is_stale(self, token):
        with self._condition:
            return token != self._generation

    def _run(self):
        while True:
            with self._condition:
                while self._pending is None:
                    self._condition.wait()
                request, self._pending = self._pending, None
            token, key, source, needle, case_sensitive, whole_word = request
            matches = find_match_index(source, needle, case_sensitive, whole_word,
                                       lambda: self._is_stale(token))
            if matches is None:
                token = key = source = needle = case_sensitive = whole_word = request = None
                continue
            with self._condition:
                if token == self._generation:
                    self._result = (token, key, matches)
            # Do not keep the last document snapshot and its index alive while
            # the worker waits for the next request (or after ESC cancels it).
            token = key = source = needle = case_sensitive = whole_word = matches = request = None
