import sys
import time
import tkinter as tk
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src' / 'editor'))

from editor_search import SearchWorker, find_match_index, replace_matches


class EditorSearchTkTests(unittest.TestCase):
    def test_large_synthetic_tk_snapshot_does_not_block_tk_timer(self):
        try:
            root = tk.Tk()
        except tk.TclError as exc:
            self.skipTest('Tk display is unavailable: %s' % exc)
        root.withdraw()
        text = tk.Text(root, undo=False)
        source = ('x 😀 текст\n' * 40000)
        text.insert('1.0', source)
        snapshot = text.get('1.0', 'end-1c')
        worker = SearchWorker()
        heartbeat = []
        root.after(1, lambda: heartbeat.append(True))
        token = worker.submit(('tk', 1), snapshot, '😀')

        result = None
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            root.update()
            result = worker.take_result()
            if result:
                break
            time.sleep(.001)
        self.assertTrue(heartbeat, 'Tk timer should run while worker scans')
        self.assertIsNotNone(result)
        self.assertEqual(result[0], token)
        self.assertEqual(len(result[2]), 40000)
        self.assertEqual(result[2][0], (2, 3))
        root.destroy()

    def test_tk_one_call_replace_is_one_undo_step(self):
        try:
            root = tk.Tk()
        except tk.TclError as exc:
            self.skipTest('Tk display is unavailable: %s' % exc)
        root.withdraw()
        text = tk.Text(root, undo=True)
        source = '😀 foo\nfoo foobar'
        text.insert('1.0', source)
        text.edit_reset()
        matches = find_match_index(source, 'foo', whole_word=True)
        text.replace('1.0', 'end-1c', replace_matches(source, matches, 'д'))
        self.assertEqual(text.get('1.0', 'end-1c'), '😀 д\nд foobar')
        text.edit_undo()
        self.assertEqual(text.get('1.0', 'end-1c'), source)
        root.destroy()


if __name__ == '__main__':
    unittest.main()
