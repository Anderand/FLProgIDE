import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src' / 'editor'))
import flprog_bridge
from flprog_transfer import menu_input, optional_preferences_file


class UnmatchedBoardTests(unittest.TestCase):
    def test_menu_accepts_project_without_preferences(self):
        with tempfile.TemporaryDirectory() as temp:
            incoming = Path(temp)
            folder = incoming / 'prj_42'
            folder.mkdir()
            sketch = folder / 'prj_42.ino'
            sketch.write_text('void setup() {}', encoding='utf-8')
            self.assertEqual(menu_input(None, incoming), sketch)
            self.assertEqual(menu_input(str(sketch), incoming), sketch)
            self.assertIsNone(optional_preferences_file(folder, incoming / 'missing'))

    def test_preferences_symlink_is_rejected(self):
        with tempfile.TemporaryDirectory() as temp:
            folder = Path(temp)
            target = folder / 'target.txt'
            target.write_text('board=uno', encoding='utf-8')
            try:
                (folder / 'preferences.txt').symlink_to(target)
            except OSError as exc:
                self.skipTest('Создание символических ссылок недоступно: ' + str(exc))
            with self.assertRaises(ValueError):
                optional_preferences_file(folder)

    def test_explicit_board_overrides_missing_classic_profile(self):
        self.assertEqual(flprog_bridge.resolve_launch_fqbn('arduino:avr:uno', None, '', 'missing'),
                         ('arduino:avr:uno', ''))
        self.assertEqual(flprog_bridge.resolve_launch_fqbn(None, None, 'arduino:avr:uno', 'missing'),
                         ('', 'missing'))

    def test_explicit_board_rejects_unsafe_or_incomplete_identifiers(self):
        for fqbn in ('', 'uno', 'arduino:avr:../../uno', 'arduino:avr:uno:bad',
                     'arduino:avr:uno:Menu=../bad'):
            with self.subTest(fqbn=fqbn), self.assertRaises(ValueError):
                flprog_bridge.resolve_launch_fqbn(fqbn, None, '', 'missing')

    def test_missing_board_or_package_allows_manual_selection(self):
        with tempfile.TemporaryDirectory() as temp:
            preferences = Path(temp) / 'preferences.txt'
            preferences.write_text('target_package=arduino\ntarget_platform=avr\nboard=unknown\n', encoding='utf-8')
            for error in ('Пакет платы не установлен: arduino:avr:unknown',
                          'Плата не найдена в установленном пакете: arduino:avr:unknown'):
                with self.subTest(error=error):
                    service = Mock()
                    service.details.side_effect = ValueError(error)
                    profile, warning = flprog_bridge.optional_compilation_profile(preferences, service)
                    self.assertIsNone(profile)
                    self.assertEqual(warning, error)

    def test_missing_description_allows_manual_selection(self):
        with tempfile.TemporaryDirectory() as temp:
            preferences = Path(temp) / 'preferences.txt'
            preferences.write_text('board=unknown\n', encoding='utf-8')
            service = Mock()
            profile, warning = flprog_bridge.optional_compilation_profile(preferences, service)
            self.assertIsNone(profile)
            self.assertTrue(warning)
            service.details.assert_not_called()

    def test_stale_options_allow_manual_selection(self):
        with tempfile.TemporaryDirectory() as temp:
            preferences = Path(temp) / 'preferences.txt'
            preferences.write_text('target_package=esp32\ntarget_platform=esp32\nboard=test\n'
                                   'custom_CPUFreq=test_240\n', encoding='utf-8')
            service = Mock()
            service.details.return_value = {'name': 'Test', 'config_options': []}
            profile, warning = flprog_bridge.optional_compilation_profile(preferences, service)
            self.assertIsNone(profile)
            self.assertIn('не поддерживает', warning)

    def test_unsafe_identifiers_are_rejected_even_when_incomplete(self):
        with tempfile.TemporaryDirectory() as temp:
            preferences = Path(temp) / 'preferences.txt'
            for content in ('board=../../outside\n', 'target_package=esp32\ncustom_CPU=test_../x\n',
                            'board=bad:name\n'):
                with self.subTest(content=content):
                    preferences.write_text(content, encoding='utf-8')
                    with self.assertRaises(ValueError):
                        flprog_bridge.optional_compilation_profile(preferences, Mock())


if __name__ == '__main__':
    unittest.main()
