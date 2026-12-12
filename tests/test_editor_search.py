import sys
import time
import unittest
from pathlib import Path
from array import array

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src' / 'editor'))

from editor_search import (MatchIndex, SearchWorker, find_match_index, find_matches,
                           next_match, replace_matches)
from editor_offsets import LineOffsetMap


class EditorSearchTests(unittest.TestCase):
    def test_case_and_word_flags_preserve_unicode_offsets(self):
        source = 'Привет foo Foo foobar'
        self.assertEqual(find_matches(source, 'foo'), [(7, 10), (11, 14), (15, 18)])
        self.assertEqual(find_matches(source, 'foo', case_sensitive=True), [(7, 10), (15, 18)])
        self.assertEqual(find_matches(source, 'foo', whole_word=True), [(7, 10), (11, 14)])
        self.assertEqual(find_matches(source, 'Привет'), [(0, 6)])

    def test_navigation_wraps_and_skips_selected_forward_match(self):
        matches = [(2, 4), (8, 10), (15, 17)]
        self.assertEqual(next_match(matches, 8, selected=(8, 10)), (15, 17))
        self.assertEqual(next_match(matches, 16), (2, 4))
        self.assertEqual(next_match(matches, 8, backward=True), (2, 4))
        self.assertEqual(next_match(matches, 1, backward=True), (15, 17))

    def test_empty_query_and_no_matches(self):
        self.assertEqual(find_matches('текст', ''), [])
        self.assertIsNone(next_match([], 0))

    def test_compact_index_supports_forward_backward_and_reverse_iteration(self):
        matches = find_match_index('x😀x x', 'x')
        self.assertIsInstance(matches.starts, array)
        self.assertEqual(list(matches), [(0, 1), (2, 3), (4, 5)])
        self.assertEqual(next_match(matches, 2, selected=(2, 3)), (4, 5))
        self.assertEqual(next_match(matches, 2, backward=True), (0, 1))
        self.assertEqual(list(reversed(matches)), [(4, 5), (2, 3), (0, 1)])

    def test_compact_index_keeps_million_repeated_matches_under_10mb(self):
        matches = find_match_index('x' * 1_000_000, 'x')
        self.assertEqual(len(matches), 1_000_000)
        self.assertLessEqual(matches.starts.itemsize * len(matches), 8_000_000)

    def test_worker_coalesces_and_discards_superseded_answer(self):
        worker = SearchWorker()
        worker.submit(('old',), 'old ' * 200_000, 'old')
        expected_key = ('new',)
        expected_token = worker.submit(expected_key, 'Привет 😀 новое новое', 'новое')
        result = None
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            result = worker.take_result()
            if result:
                break
            time.sleep(.005)
        self.assertIsNotNone(result)
        token, key, matches = result
        self.assertEqual((token, key), (expected_token, expected_key))
        self.assertEqual(list(matches), [(9, 14), (15, 20)])

    def test_worker_cancel_suppresses_stale_result(self):
        worker = SearchWorker()
        worker.submit(('stale',), 'q' * 500_000, 'q')
        worker.cancel()
        time.sleep(.02)
        self.assertIsNone(worker.take_result())

    def test_replace_matches_builds_single_unicode_preserving_result(self):
        source = '😀 foo\nfoo foobar'
        matches = find_match_index(source, 'foo', whole_word=True)
        self.assertEqual(replace_matches(source, matches, 'д'), '😀 д\nд foobar')

    def test_offset_map_handles_multiline_cyrillic_and_non_bmp(self):
        source = 'тест 😀x\nвторая строка\n'
        offsets = LineOffsetMap(source)
        self.assertEqual(offsets.index(source.index('x')), '1.7')
        self.assertEqual(offsets.offset('1.7'), source.index('x'))
        self.assertEqual(offsets.index(source.index('вторая')), '2.0')
        self.assertEqual(offsets.offset('2.7'), source.index('строка'))

    def test_offset_map_stores_only_line_and_non_bmp_positions(self):
        source = 'x' * 3_500_000
        offsets = LineOffsetMap(source)
        self.assertEqual(offsets.line_starts, [0])
        self.assertEqual(offsets.non_bmp_offsets, [])
        self.assertEqual(offsets.index(len(source)), '1.3500000')


if __name__ == '__main__':
    unittest.main()
