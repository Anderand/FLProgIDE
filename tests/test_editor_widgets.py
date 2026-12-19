import sys
import time
import tkinter as tk
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src' / 'editor'))

from editor_widgets import CodeTab


class EditorWidgetTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        try:
            cls.root = tk.Tk()
            cls.root.withdraw()
        except tk.TclError as exc:
            raise unittest.SkipTest('Tk display is unavailable: %s' % exc)

    @classmethod
    def tearDownClass(cls):
        if getattr(cls, 'root', None):
            cls.root.destroy()

    def test_constructor_does_not_read_path_and_offset_counts_unicode(self):
        missing = Path(str(self.root.tk.call('file', 'join', self.root.tk.call('pwd'),
                                              'nonexistent_editor_fixture.ino')))
        source = 'Привет 😀\nfoo'
        tab = CodeTab(self.root, missing, source, lambda _doc: None, lambda _doc: None)
        try:
            self.root.update_idletasks()
            self.assertIsNone(tab.disk_bytes)
            self.assertEqual(tab.offset('1.5'), 5)
            self.assertEqual(tab.offset('2.0'), len('Привет 😀\n'))
            self.assertEqual(tab.index_at(source.index('foo')), '2.0')
        finally:
            tab.destroy()

    def test_modified_revision_and_undo_dirty_state(self):
        path = Path(str(self.root.tk.call('file', 'join', self.root.tk.call('pwd'),
                                           'nonexistent_editor_fixture_undo.ino')))
        tab = CodeTab(self.root, path, 'int value;', lambda _doc: None, lambda _doc: None)
        try:
            self.root.update_idletasks()
            tab.text.insert('end-1c', ' + 1')
            self.root.update()
            self.assertTrue(tab.dirty)
            self.assertGreater(tab.revision, 0)
            self.assertEqual(tab.offset('end-1c'), len('int value; + 1'))
            tab.undo()
            self.root.update()
            self.assertEqual(tab.content(), 'int value;')
            # Let the scheduled refresh run. Calling it directly clears the
            # stored timer id while leaving the Tcl callback scheduled.
            deadline = time.monotonic() + 3
            while tab.dirty and time.monotonic() < deadline:
                self.root.update()
                time.sleep(.005)
            self.assertFalse(tab.dirty)
        finally:
            tab.destroy()


if __name__ == '__main__':
    unittest.main()
