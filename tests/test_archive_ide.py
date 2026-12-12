import sys
import tempfile
import threading
import json
import tkinter as tk
import time
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src' / 'editor'))
import project_archive
import flprog_editor


class ProjectArchiveWorkerTests(unittest.TestCase):
    def make_project(self, root, payload=None):
        project = Path(root) / 'Sketch'
        (project / 'src').mkdir(parents=True)
        (project / 'empty').mkdir()
        (project / 'build').mkdir()
        (project / 'src' / 'main.cpp').write_bytes(payload if payload is not None else b'int main() {}\n')
        (project / 'build' / 'ignored.bin').write_bytes(b'artifact')
        return project

    def temp_archives(self, parent):
        return list(Path(parent).glob('.*.tmp'))

    def test_creates_verified_archive_with_empty_dirs_and_omits_root_build(self):
        with tempfile.TemporaryDirectory() as folder:
            project = self.make_project(folder)
            destination = Path(folder) / 'Sketch.zip'
            result = project_archive.create_project_archive(project, destination)
            self.assertTrue(result['ok'])
            self.assertEqual(result['files'], 1)
            with zipfile.ZipFile(destination) as archive:
                self.assertIsNone(archive.testzip())
                self.assertIn('Sketch/empty/', archive.namelist())
                self.assertIn('Sketch/src/main.cpp', archive.namelist())
                self.assertNotIn('Sketch/build/ignored.bin', archive.namelist())
            self.assertEqual(self.temp_archives(folder), [])

    def test_cancel_keeps_previous_archive_and_removes_temp_file(self):
        with tempfile.TemporaryDirectory() as folder:
            project = self.make_project(folder, b'a' * (3 * 1024 * 1024))
            destination = Path(folder) / 'Sketch.zip'
            destination.write_bytes(b'old archive')
            before = destination.read_bytes()
            cancel = threading.Event()

            def progress(stage, done, _total):
                if stage == 'Запись ZIP' and done:
                    cancel.set()

            with self.assertRaises(project_archive.ArchiveCancelled):
                project_archive.create_project_archive(project, destination,
                    cancel_event=cancel, progress=progress)
            self.assertEqual(destination.read_bytes(), before)
            self.assertEqual(self.temp_archives(folder), [])

    def test_project_change_during_archive_preserves_old_archive(self):
        with tempfile.TemporaryDirectory() as folder:
            project = self.make_project(folder, b'original' * 200000)
            source = project / 'src' / 'main.cpp'
            destination = Path(folder) / 'Sketch.zip'
            destination.write_bytes(b'previous')
            before = destination.read_bytes()
            changed = [False]

            def progress(stage, done, _total):
                if stage == 'Проверка изменений проекта' and not changed[0]:
                    changed[0] = True
                    source.write_bytes(b'external change')

            with self.assertRaisesRegex(OSError, 'изменился'):
                project_archive.create_project_archive(project, destination, progress=progress)
            self.assertEqual(destination.read_bytes(), before)
            self.assertEqual(self.temp_archives(folder), [])

    def test_destination_change_after_selection_is_not_overwritten(self):
        with tempfile.TemporaryDirectory() as folder:
            project = self.make_project(folder)
            destination = Path(folder) / 'Sketch.zip'
            expected = project_archive.destination_signature(destination)
            created = [False]

            def progress(stage, _done, _total):
                if stage == 'Запись ZIP' and not created[0]:
                    destination.write_bytes(b'created by another app')
                    created[0] = True

            with self.assertRaisesRegex(OSError, 'изменился после выбора'):
                project_archive.create_project_archive(project, destination,
                    expected_destination=expected, progress=progress)
            self.assertEqual(destination.read_bytes(), b'created by another app')
            self.assertEqual(self.temp_archives(folder), [])

    def test_rejects_destination_inside_project(self):
        with tempfile.TemporaryDirectory() as folder:
            project = self.make_project(folder)
            destination = project / 'nested.zip'
            with self.assertRaisesRegex(ValueError, 'вне папки проекта'):
                project_archive.create_project_archive(project, destination)
            self.assertFalse(destination.exists())


class ArchiveDialogTests(unittest.TestCase):
    def test_archive_project_returns_to_tk_and_publishes_valid_zip(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            app_data = root / 'app-data'
            app_data.mkdir()
            settings = root / 'settings.json'
            settings.write_text(json.dumps({
                'app_data_dir': str(app_data), 'logs_dir': str(app_data / 'logs'),
                'arduino_cli': str(root / 'missing-cli.exe'), 'cli_config': str(root / 'cli.yaml'),
                'packages_dir': str(root / 'packages'), 'flprog_libraries': str(root / 'libs'),
                'ide_libraries': str(root / 'ide-libs'), 'sketchbook_dir': str(root / 'sketchbook'),
                'integration_dir': str(root / 'integration'),
            }), encoding='utf-8')
            try:
                app = flprog_editor.Studio(config_path=settings, startup=False,
                                           appearance_root=root / 'appearance')
            except tk.TclError as exc:
                self.skipTest('Tk desktop is unavailable: %s' % exc)
            app.withdraw()
            app_closed = [False]
            project = root / 'Demo'
            project.mkdir()
            (project / 'Demo.ino').write_text('void setup() {}\n', encoding='utf-8')
            (project / 'large.cpp').write_bytes(b'code\n' * 120000)
            destination = root / 'Demo.zip'
            app.project = project
            app.main_file = project / 'Demo.ino'
            try:
                with patch.object(app, 'save_all', return_value=True), \
                        patch.object(flprog_editor.filedialog, 'asksaveasfilename', return_value=str(destination)), \
                        patch.object(flprog_editor.messagebox, 'showerror'):
                    returned = app.archive_project()
                    self.assertTrue(returned)
                    self.assertTrue(app.winfo_exists())
                    self.assertIsNotNone(app._archive_job)
                    deadline = time.monotonic() + 10
                    while app._archive_job is not None and time.monotonic() < deadline:
                        app.update()
                        time.sleep(0.01)
                    self.assertIsNone(app._archive_job)
                    self.assertTrue(destination.is_file())
                    with zipfile.ZipFile(destination) as archive:
                        self.assertIsNone(archive.testzip())
                        self.assertIn('Demo/Demo.ino', archive.namelist())
                    self.assertEqual(list(root.glob('.*.tmp')), [])
                    app.close_app()
                    app_closed[0] = True
            finally:
                if not app_closed[0]:
                    job = getattr(app, '_archive_job', None)
                    if job is not None:
                        job['cancel'].set()
                        job['thread'].join(timeout=10)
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
