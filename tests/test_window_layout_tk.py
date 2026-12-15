"""Exercise the actual Tk panes when a display is available."""
import json
import sys
import tempfile
import time
import tkinter as tk
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src' / 'editor'))
from flprog_editor import Studio


class WindowLayoutTkTests(unittest.TestCase):
    def open_studio(self, config, root):
        try:
            app = Studio(config_path=config, startup=False, appearance_root=root)
        except tk.TclError as exc:
            self.skipTest('Tk display unavailable: ' + str(exc))
        try:
            app.attributes('-alpha', 0)
        except tk.TclError:
            pass
        deadline = time.monotonic() + 3
        while not app._window_layout_ready and time.monotonic() < deadline:
            app.update()
            time.sleep(0.01)
        return app

    @staticmethod
    def dispose(app):
        for job in app.tk.splitlist(app.tk.call('after', 'info')):
            app.after_cancel(job)
        app.destroy()

    def test_output_height_survives_repeated_restarts(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            config = root / 'settings.json'
            config.write_text(json.dumps({'app_data_dir': str(root)}), encoding='utf-8')
            app = self.open_studio(config, root)
            try:
                self.assertTrue(app._window_layout_ready)
                self.assertAlmostEqual(app.output_area.winfo_height(), 250, delta=2)
                height = app.workarea.winfo_height() - 360 - int(app.workarea.cget('sashwidth'))
                app.workarea.sash_place(0, 0, height)
                app.update()
                self.assertAlmostEqual(app.output_area.winfo_height(), 360, delta=2)
                if app._window_layout_save_job:
                    app.after_cancel(app._window_layout_save_job)
                app._save_window_layout()
            finally:
                self.dispose(app)
            for _ in range(2):
                app = self.open_studio(config, root)
                try:
                    self.assertTrue(app._window_layout_ready)
                    self.assertAlmostEqual(app.output_area.winfo_height(), 360, delta=2)
                finally:
                    self.dispose(app)
