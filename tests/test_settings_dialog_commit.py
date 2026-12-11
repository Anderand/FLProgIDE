"""Settings dialog path validation must not block appearance-only changes."""
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src' / 'editor'))
import flprog_editor
from appearance_profile import AppearanceProfile


class SettingsDialogCommitTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix='FLProg_Settings_Dialog_')
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.appdata = self.root / 'APPDATA'
        self.profile_root = self.appdata / 'flprog' / 'ide'
        self.appearance_path = self.profile_root / 'config' / 'appearance.json'
        self.environment = patch.dict(os.environ, {'APPDATA': str(self.appdata)})
        self.environment.start()
        self.addCleanup(self.environment.stop)
        self.appearance = AppearanceProfile.initialize(
            self.profile_root, config_path=self.appearance_path)
        self.initial_appearance = self.appearance_path.read_bytes()
        self.current_paths = {
            'arduino_cli': str(self.root / 'tools' / 'arduino-cli' / 'arduino-cli.exe'),
            'cli_config': str(self.root / 'config' / 'arduino-cli.yaml'),
            'packages_dir': str(self.root / 'data' / 'packages'),
            'flprog_libraries': str(self.root / 'libraries' / 'flprog'),
            'ide_libraries': str(self.root / 'libraries' / 'ide'),
            'sketchbook_dir': str(self.root / 'data' / 'sketchbook'),
            'integration_dir': str(self.root / 'bin' / 'FLProgIDE'),
            'flprog_root': '',
        }

    def test_appearance_change_skips_validation_of_unchanged_missing_paths(self):
        settings = {'theme': 'dark'}
        with patch.object(flprog_editor, 'save_path_settings',
                          side_effect=AssertionError('unchanged paths must not be validated')) as validate:
            updated = flprog_editor._save_dialog_paths_and_appearance(
                self.root, settings, self.current_paths, dict(self.current_paths),
                self.appearance, 'light', 12)

        self.assertEqual(updated, {})
        validate.assert_not_called()
        saved = json.loads(self.appearance_path.read_text(encoding='utf-8'))
        self.assertEqual(saved['theme'], 'light')
        self.assertEqual(saved['ui_font_size'], 12)

    def test_changed_missing_cli_path_is_rejected_before_appearance_save(self):
        settings = {'theme': 'dark'}
        proposed = dict(self.current_paths)
        proposed['arduino_cli'] = str(self.root / 'different' / 'missing.exe')
        with self.assertRaisesRegex(ValueError, 'Файл не найден'):
            flprog_editor._save_dialog_paths_and_appearance(
                self.root, settings, self.current_paths, proposed,
                self.appearance, 'light', 12)

        self.assertEqual(self.appearance.theme, 'dark')
        self.assertEqual(self.appearance_path.read_bytes(), self.initial_appearance)
        self.assertEqual(settings, {'theme': 'dark'})


if __name__ == '__main__':
    unittest.main(verbosity=2)
