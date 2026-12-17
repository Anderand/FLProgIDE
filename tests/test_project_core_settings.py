import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src' / 'editor'))
from project_core_settings import PROJECT_CORE_FILE, load_project_core, save_project_core, project_build_core


class ProjectCoreSettingsTests(unittest.TestCase):
    def test_default_and_portable_round_trip(self):
        with tempfile.TemporaryDirectory() as directory:
            project = Path(directory)
            self.assertEqual(load_project_core(project), '3.3.11')
            self.assertFalse((project / PROJECT_CORE_FILE).exists())
            save_project_core(project, '2.0.17')
            self.assertEqual(load_project_core(project), '2.0.17')
            save_project_core(project, '2.0.9')
            self.assertEqual(load_project_core(project), '2.0.9')

    def test_preserves_other_settings_and_rejects_invalid_version(self):
        with tempfile.TemporaryDirectory() as directory:
            project = Path(directory)
            path = project / PROJECT_CORE_FILE
            path.write_text('{"other": 42}', encoding='utf-8')
            save_project_core(project, '2.0.9')
            self.assertEqual(json.loads(path.read_text(encoding='utf-8'))['other'], 42)
            with self.assertRaises(ValueError):
                save_project_core(project, 'bad')
            self.assertEqual(load_project_core(project), '2.0.9')

    def test_unrelated_build_and_package_ignore_corrupt_core_settings(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / PROJECT_CORE_FILE
            path.write_text('{', encoding='utf-8')
            self.assertEqual(project_build_core(directory, 'arduino:avr:uno'), '3.3.11')
            self.assertEqual(project_build_core(directory, 'esp32:esp32:esp32', object()), '3.3.11')
            with self.assertRaises(ValueError):
                project_build_core(directory, 'esp32:esp32:esp32')

    def test_corrupt_file_is_not_overwritten(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / PROJECT_CORE_FILE
            path.write_text('{', encoding='utf-8')
            with self.assertRaises(ValueError):
                save_project_core(directory, '2.0.9')
            self.assertEqual(path.read_text(encoding='utf-8'), '{')


if __name__ == '__main__':
    unittest.main()
