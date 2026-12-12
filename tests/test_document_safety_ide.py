import hashlib
import sys
import tempfile
import tkinter as tk
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
import zipfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src' / 'editor'))
import flprog_editor


class DocumentSafetyTests(unittest.TestCase):
    def test_archive_manifest_includes_nested_cache_logs_build_and_empty_folders(self):
        with tempfile.TemporaryDirectory() as folder:
            project = Path(folder) / 'Demo'
            (project / 'src' / 'cache').mkdir(parents=True)
            (project / 'libraries' / 'logs').mkdir(parents=True)
            (project / 'build').mkdir()
            (project / 'empty').mkdir()
            (project / 'src' / 'cache' / 'index.h').write_bytes(b'header')
            (project / 'libraries' / 'logs' / 'trace.cpp').write_bytes(b'source')
            (project / 'build' / 'ignored.bin').write_bytes(b'artifact')
            files, empty_dirs, omitted = flprog_editor._project_archive_entries(project)
            names = {item.relative_to(project).as_posix() for item in files}
            self.assertIn('src/cache/index.h', names)
            self.assertIn('libraries/logs/trace.cpp', names)
            self.assertNotIn('build/ignored.bin', names)
            self.assertEqual({item.name for item in omitted}, {'build'})
            self.assertEqual({item.relative_to(project).as_posix() for item in empty_dirs}, {'empty'})

    def test_archive_refuses_unreadable_tree_instead_of_skipping_it(self):
        with tempfile.TemporaryDirectory() as folder:
            project = Path(folder) / 'Demo'
            project.mkdir()
            def unreadable_walk(_path, **kwargs):
                kwargs['onerror'](PermissionError('denied'))
                return iter(())
            with patch.object(flprog_editor.os, 'walk', side_effect=unreadable_walk):
                with self.assertRaisesRegex(PermissionError, 'denied'):
                    flprog_editor._project_archive_entries(project)

    def test_zip_snapshot_compares_full_content_hash_and_empty_dir(self):
        with tempfile.TemporaryDirectory() as folder:
            project = Path(folder) / 'Demo'
            project.mkdir()
            (project / 'file.txt').write_text('source', encoding='utf-8')
            (project / 'empty').mkdir()
            files, empty_dirs, _omitted = flprog_editor._project_archive_entries(project)
            expected = (flprog_editor._project_file_snapshot(files, project),
                        sorted(path.relative_to(project).as_posix() for path in empty_dirs))
            archive_path = Path(folder) / 'demo.zip'
            with zipfile.ZipFile(archive_path, 'w', compression=zipfile.ZIP_DEFLATED) as archive:
                archive.write(project / 'file.txt', 'Demo/file.txt')
                archive.writestr('Demo/empty/', '')
            with zipfile.ZipFile(archive_path) as archive:
                self.assertIsNone(archive.testzip())
                self.assertEqual(flprog_editor._project_zip_snapshot(archive, 'Demo'), expected)
                self.assertEqual(expected[0]['file.txt'], hashlib.sha256(b'source').hexdigest())

    def test_atomic_save_preserves_bom_and_crlf(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'source.ino'
            original = b'\xef\xbb\xbfold\r\n'
            path.write_bytes(original)
            doc = SimpleNamespace(path=path, dirty=True, readonly=False, disk_bytes=original,
                                  bom=True, newline_style='\r\n', content=lambda: 'new\nline\n',
                                  mark_saved=lambda: setattr(doc, 'dirty', False))
            self.assertTrue(flprog_editor.Studio.save_doc(SimpleNamespace(language='ru'), doc))
            self.assertEqual(path.read_bytes(), b'\xef\xbb\xbfnew\r\nline\r\n')
            self.assertFalse(doc.dirty)

    def test_atomic_save_failure_keeps_original_and_dirty_state(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'source.ino'
            original = b'old\n'
            path.write_bytes(original)
            doc = SimpleNamespace(path=path, dirty=True, readonly=False, disk_bytes=original,
                                  bom=False, newline_style='\n', content=lambda: 'new\n',
                                  mark_saved=lambda: setattr(doc, 'dirty', False))
            with patch.object(flprog_editor.os, 'replace', side_effect=OSError('disk error')), \
                 patch.object(flprog_editor.messagebox, 'showerror'):
                self.assertFalse(flprog_editor.Studio.save_doc(SimpleNamespace(language='ru'), doc))
            self.assertEqual(path.read_bytes(), original)
            self.assertTrue(doc.dirty)

    def test_external_change_while_confirm_dialog_is_open_aborts_save(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'source.ino'
            original = b'old\n'
            path.write_bytes(b'external before prompt\n')
            doc = SimpleNamespace(path=path, dirty=True, readonly=False, disk_bytes=original,
                                  bom=False, newline_style='\n', content=lambda: 'new\n',
                                  mark_saved=lambda: setattr(doc, 'dirty', False))
            def concurrent_edit(*_args, **_kwargs):
                path.write_bytes(b'external\n')
                return True
            with patch.object(flprog_editor.messagebox, 'askyesno', side_effect=concurrent_edit), \
                 patch.object(flprog_editor.messagebox, 'showerror'):
                self.assertFalse(flprog_editor.Studio.save_doc(
                    SimpleNamespace(language='ru'), doc))
            self.assertEqual(path.read_bytes(), b'external\n')
            self.assertTrue(doc.dirty)

    def test_output_batch_is_capped_and_keeps_recent_tail(self):
        root = tk.Tk()
        root.withdraw()
        output = tk.Text(root)
        harness = SimpleNamespace(output=output)
        try:
            lines = [('x' * 100 + '\n', '') for _index in range(6100)]
            lines.append(('TAIL-UNIQUE', ''))
            flprog_editor.Studio.append_output_batch(harness, lines)
            root.update()
            count = int(output.count('1.0', 'end-1c', 'chars')[0])
            self.assertLess(count, 500000)
            self.assertTrue(output.get('end-20c', 'end-1c').endswith('TAIL-UNIQUE'))
        finally:
            root.destroy()

    def test_memory_percentages_accept_russian_and_english_compiler_lines(self):
        class _Label:
            text = ''
            def configure(self, **kwargs):
                self.text = kwargs.get('text', self.text)
        for language, line in (
                ('ru', 'Скетч использует 100 байт (23%) памяти программы.'),
                ('en', 'Sketch uses 100 bytes (23%) of program storage space.')):
            ram_line = ('Глобальные переменные используют 20 байт (7%) ОЗУ.' if language == 'ru'
                        else 'Global variables use 20 bytes (7%) of dynamic memory.')
            harness = SimpleNamespace(memory={}, language=language, memory_label=_Label())
            batch = []
            flprog_editor.Studio.process_line(
                harness, line, batch)
            flprog_editor.Studio.process_line(
                harness, ram_line, batch)
            self.assertEqual(harness.memory.get('Flash'), '23')
            self.assertEqual(harness.memory.get('RAM'), '7')
            self.assertIn('23%', harness.memory_label.text)
            self.assertIn('7%', harness.memory_label.text)


if __name__ == '__main__':
    unittest.main()
