import json
import sys
import tempfile
import threading
import time
import tkinter as tk
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src' / 'editor'))
import flprog_editor


class ManualCacheDialogTests(unittest.TestCase):
    def make_studio(self, root):
        root = Path(root)
        app_data = root / 'app-data'
        app_data.mkdir()
        config = root / 'settings.json'
        config.write_text(json.dumps({
            'app_data_dir': str(app_data),
            'logs_dir': str(app_data / 'logs'),
            'arduino_cli': str(root / 'missing-cli.exe'),
            'cli_config': str(root / 'cli.yaml'),
            'packages_dir': str(root / 'packages'),
            'flprog_libraries': str(root / 'flprog-libraries'),
            'ide_libraries': str(root / 'ide-libraries'),
            'sketchbook_dir': str(root / 'sketchbook'),
            'integration_dir': str(root / 'integration'),
        }), encoding='utf-8')
        return flprog_editor.Studio(config_path=config, startup=False,
                                    appearance_root=root / 'appearance')

    @staticmethod
    def find_button(widget, label):
        for child in widget.winfo_children():
            try:
                if child.winfo_class() == 'TButton' and child.cget('text') == label:
                    return child
            except tk.TclError:
                pass
            found = ManualCacheDialogTests.find_button(child, label)
            if found is not None:
                return found
        return None

    @staticmethod
    def collect_widgets(widget):
        result = []
        for child in widget.winfo_children():
            result.append(child)
            result.extend(ManualCacheDialogTests.collect_widgets(child))
        return result

    def test_clear_runs_in_worker_and_blocks_close_until_safe_completion(self):
        with tempfile.TemporaryDirectory() as folder:
            try:
                app = self.make_studio(folder)
            except tk.TclError as exc:
                self.skipTest('Tk desktop is unavailable: %s' % exc)
            app.withdraw()
            app_closed = [False]
            release = threading.Event()
            started = threading.Event()
            result_shown = []

            def fake_clear(_root):
                started.set()
                release.wait(5)
                return {'ok': True, 'bytes_removed': 2048}

            try:
                with patch.object(flprog_editor, 'clear_cache', side_effect=fake_clear), \
                        patch.object(flprog_editor.messagebox, 'askyesno', return_value=True), \
                        patch.object(flprog_editor.messagebox, 'showinfo',
                                     side_effect=lambda *args, **kwargs: result_shown.append(args[1])), \
                        patch.object(flprog_editor.messagebox, 'showerror'):
                    app.settings_dialog()
                    app.update()
                    dialog = next(child for child in app.winfo_children()
                                  if isinstance(child, tk.Toplevel))
                    dialog.update_idletasks()
                    spinboxes = [widget for widget in self.collect_widgets(dialog)
                                 if widget.winfo_class() == 'TSpinbox']
                    self.assertEqual(len(spinboxes), 2)
                    bounds = sorted((float(widget.cget('from')), float(widget.cget('to')))
                                    for widget in spinboxes)
                    self.assertEqual(bounds, [(0.0, 65536.0), (64.0, 65536.0)])
                    values = sorted(app.getvar(widget.cget('textvariable')) for widget in spinboxes)
                    self.assertEqual(values, ['0', '1024'])
                    verticals = sorted((widget.winfo_rooty(), widget.winfo_height())
                                       for widget in spinboxes)
                    self.assertGreaterEqual(verticals[1][0], verticals[0][0] + verticals[0][1])
                    self.assertLessEqual(dialog.winfo_reqheight(), dialog.winfo_screenheight())
                    button = self.find_button(dialog, 'Очистить кэш сборки')
                    self.assertIsNotNone(button)
                    button.invoke()
                    self.assertTrue(started.wait(2))
                    self.assertTrue(app._cache_clear_active)
                    self.assertEqual(str(button.cget('state')), 'disabled')
                    cancel = self.find_button(dialog, 'Отмена') or self.find_button(dialog, 'Cancel')
                    self.assertIsNotNone(cancel)
                    cancel.invoke()
                    wm_callback = dialog.protocol('WM_DELETE_WINDOW')
                    dialog.tk.call(wm_callback)
                    dialog.event_generate('<Escape>')
                    app.update()
                    self.assertTrue(dialog.winfo_exists())
                    app.close_app()
                    self.assertTrue(app.winfo_exists())
                    self.assertTrue(app._close_after_background)
                    app._close_after_background = False
                    release.set()
                    deadline = time.monotonic() + 5
                    while app._cache_clear_active and time.monotonic() < deadline:
                        app.update()
                        time.sleep(0.01)
                    app.update()
                    self.assertFalse(app._cache_clear_active)
                    self.assertTrue(any('2.0 KiB' in str(value) for value in result_shown))
                    self.assertEqual(str(button.cget('state')), 'normal')
                    self.assertEqual(int(button.grid_info()['row']), 13)
                    app.close_app()
                    app_closed[0] = True
            finally:
                release.set()
                if not app_closed[0]:
                    for job_name in ('poll_job', '_cache_prune_job', '_lift_job'):
                        timer = getattr(app, job_name, None)
                        if timer:
                            try:
                                app.after_cancel(timer)
                            except tk.TclError:
                                pass
                    app.destroy()

    def test_total_limit_setting_is_persisted(self):
        with tempfile.TemporaryDirectory() as folder:
            try:
                app = self.make_studio(folder)
            except tk.TclError as exc:
                self.skipTest('Tk desktop is unavailable: %s' % exc)
            app.withdraw()
            app_closed = [False]
            try:
                with patch.object(flprog_editor.messagebox, 'showerror'):
                    app.settings_dialog()
                    app.update()
                    dialog = next(child for child in app.winfo_children()
                                  if isinstance(child, tk.Toplevel))
                    spinboxes = [widget for widget in self.collect_widgets(dialog)
                                 if widget.winfo_class() == 'TSpinbox']
                    total_limit = next(widget for widget in spinboxes
                                       if float(widget.cget('from')) == 0.0)
                    app.setvar(total_limit.cget('textvariable'), '128')
                    save_button = self.find_button(dialog, 'Сохранить настройки')
                    if save_button is None:
                        save_button = self.find_button(dialog, 'Save settings')
                    self.assertIsNotNone(save_button)
                    save_button.invoke()
                    saved = json.loads((Path(folder) / 'settings.json').read_text(encoding='utf-8'))
                    self.assertEqual(saved['total_cache_limit_mib'], 128)
                    app.close_app()
                    app_closed[0] = True
            finally:
                if not app_closed[0]:
                    for job_name in ('poll_job', '_cache_prune_job', '_lift_job'):
                        timer = getattr(app, job_name, None)
                        if timer:
                            try:
                                app.after_cancel(timer)
                            except tk.TclError:
                                pass
                    app.destroy()


if __name__ == '__main__':
    unittest.main()
