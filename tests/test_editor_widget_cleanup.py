"""Check that closing an edited tab removes its pending Tk callbacks."""
import sys
import tkinter as tk
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src' / 'editor'))
from editor_widgets import CodeTab


class CodeTabCleanupTests(unittest.TestCase):
    def setUp(self):
        try:
            self.root = tk.Tk()
        except tk.TclError as exc:
            self.skipTest('Tk desktop unavailable: %s' % exc)
        self.root.withdraw()
        self.addCleanup(self.root.destroy)

    def test_destroy_cancels_pending_callbacks(self):
        tab = CodeTab(self.root, Path('test.ino'), 'void setup() {}\n', lambda _tab: None, lambda _tab: None)
        tab.text.insert('end', '// edit\n')
        tab.modified()
        tab.schedule_redraw()
        jobs = [tab.highlight_job, tab.redraw_job, tab.dirty_job]
        self.assertTrue(all(jobs))
        tab.destroy()
        for job in jobs:
            with self.assertRaises(tk.TclError):
                self.root.tk.call('after', 'info', job)
        self.root.update()


if __name__ == '__main__':
    unittest.main()
