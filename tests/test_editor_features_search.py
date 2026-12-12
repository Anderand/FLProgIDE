import sys
import time
import tkinter as tk
import unittest
from pathlib import Path
from tkinter import ttk

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src' / 'editor'))

from editor_features import EditorFeatures
from editor_widgets import CodeTab


class FindHarness(EditorFeatures):
    def __init__(self, root, doc):
        self.root = root
        self.doc = doc
        self.tabs = ttk.Notebook(root)
        self.tabs.pack(fill='both', expand=True)
        self.find_bar = tk.Frame(root)
        self.find_var, self.replace_var = tk.StringVar(root), tk.StringVar(root)
        self.find_case, self.find_word = tk.BooleanVar(root), tk.BooleanVar(root)
        self.find_entry = ttk.Entry(self.find_bar, textvariable=self.find_var)
        self.find_count = tk.Label(self.find_bar)
        self.replace_entry = ttk.Entry(self.find_bar, textvariable=self.replace_var)
        self.replace_row = tk.Frame(self.find_bar)
        self.status = ''
        self.find_job = self._find_worker = self._find_poll_job = None
        self._find_token = self._find_requested = self._find_pending_action = None
        self.find_var.trace_add('write', lambda *_args: self.schedule_highlight_matches())

    def __getattr__(self, name):
        return getattr(self.root, name)

    def active_doc(self):
        return self.doc

    def set_status(self, text):
        self.status = text


class EditorFeaturesSearchTkTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        try:
            probe = tk.Tk()
            probe.withdraw()
            probe.destroy()
        except tk.TclError as exc:
            raise unittest.SkipTest('Tk display is unavailable: %s' % exc)

    def setUp(self):
        self.root = tk.Tk()
        self.root.withdraw()
        self.hosts = []
        self.docs = []
        self.root.update_idletasks()
        self.root.update()

    def tearDown(self):
        for host in self.hosts:
            host.cancel_find_job()
        for doc in self.docs:
            if doc.dirty_job:
                try:
                    doc.after_cancel(doc.dirty_job)
                except tk.TclError:
                    pass
                doc.dirty_job = None
        self.root.destroy()

    def make_doc(self, source):
        doc = CodeTab(self.root, Path('synthetic.ino'), source, lambda _doc: None,
                      lambda _doc: None)
        doc.pack(fill='both', expand=True)
        self.docs.append(doc)
        return doc

    def make_host(self, doc):
        host = FindHarness(self.root, doc)
        self.hosts.append(host)
        return host

    def pump_until(self, predicate, timeout=5):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            self.root.update()
            if predicate():
                return True
            time.sleep(.002)
        return False

    def test_f3_and_shift_f3_pressed_before_initial_worker_finishes(self):
        doc = self.make_doc('needle\n😀\nneedle\nneedle')
        host = self.make_host(doc)
        host.show_find()
        host.find_var.set('needle')
        host.find_next()  # queues the navigation while the search is debounced
        self.assertTrue(self.pump_until(lambda: doc.selection() is not None))
        self.assertEqual(tuple(doc.offset(i) for i in doc.selection()), (0, 6))
        host.find_next()
        self.assertEqual(tuple(doc.offset(i) for i in doc.selection()), (9, 15))
        host.find_next(backward=True)
        self.assertEqual(tuple(doc.offset(i) for i in doc.selection()), (0, 6))

    def test_new_document_and_query_ignore_old_response_and_escape_cancels(self):
        first = self.make_doc('old ' * 300000)
        second = self.make_doc('новое 😀 новое')
        host = self.make_host(first)
        host.show_find()
        host.find_var.set('old')
        self.assertTrue(self.pump_until(lambda: host._find_requested is not None))
        host.find_var.set('новое')
        host.doc = second
        host.highlight_matches()
        self.assertTrue(self.pump_until(lambda: getattr(second, '_search_cache_key', None) == host._search_key(second)))
        self.assertIsNone(getattr(first, '_search_cache_key', None))
        self.assertEqual(list(second._search_cache_matches), [(0, 5), (8, 13)])
        host.find_var.set('поздно')
        self.assertTrue(self.pump_until(lambda: host._find_requested is not None))
        host.hide_find()
        self.root.update()
        self.assertNotEqual(getattr(second, '_search_cache_key', None), host._search_key(second))

    def test_replace_all_waits_for_search_and_undoes_as_one_text_action(self):
        source = '😀 a\na a'
        doc = self.make_doc(source)
        host = self.make_host(doc)
        host.show_find(replace=True)
        host.find_var.set('a')
        host.replace_var.set('я')
        host.replace_all()
        self.assertTrue(self.pump_until(lambda: doc.content() == '😀 я\nя я'))
        doc.undo()
        self.root.update()
        self.assertEqual(doc.content(), source)


if __name__ == '__main__':
    unittest.main()
