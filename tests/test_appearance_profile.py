import json
import tempfile
import unittest
from pathlib import Path

from src.editor import appearance_profile


class AppearanceProfileDefaultsTests(unittest.TestCase):
    def _write_defaults(self, path, palettes, theme='dark'):
        value = {
            'schema_version': 1,
            'defaults_revision': 1,
            'theme': theme,
            'ui_font_size': 10,
            'fonts': {
                'ui_family': 'Arial', 'code_family': 'Consolas',
                'ui_size': 10, 'code_size': 10,
            },
            'palettes': palettes,
        }
        path.write_text(json.dumps(value), encoding='utf-8')

    def test_old_common_defaults_fall_back_to_shipped_light_palette(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            common = root / 'common.json'
            shipped = root / 'shipped.json'
            app = root / 'app'
            old_palettes = {
                name: dict(appearance_profile._PALETTES[name])
                for name in ('dark', 'night')
            }
            shipped_palettes = {
                name: dict(palette)
                for name, palette in appearance_profile._PALETTES.items()
            }
            shipped_palettes['light']['accent'] = '#285f9e'
            self._write_defaults(common, old_palettes)
            self._write_defaults(shipped, shipped_palettes)

            profile = appearance_profile.AppearanceProfile.initialize(
                app, common_defaults_path=common, shipped_defaults_path=shipped,
            )
            profile.save(theme='light')

            self.assertEqual(profile.theme, 'light')
            self.assertEqual(profile.palette['accent'], '#285f9e')

    def test_dark_and_night_snapshots_remain_valid(self):
        for theme in ('dark', 'night'):
            with self.subTest(theme=theme):
                payload = {
                    'schema_version': 1,
                    'defaults_revision': 1,
                    'theme': theme,
                    'ui_font_size': 10,
                    'palette': dict(appearance_profile._PALETTES[theme]),
                    'fonts': dict(appearance_profile._FONTS),
                }
                self.assertEqual(appearance_profile._validated_payload(payload)['theme'], theme)

    def test_white_and_black_round_trip_with_older_defaults(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            common = root / 'common.json'
            self._write_defaults(common, {name: dict(appearance_profile._PALETTES[name])
                                         for name in ('dark', 'night', 'light')})
            profile = appearance_profile.AppearanceProfile.initialize(root / 'app', common_defaults_path=common)
            for theme, background, foreground in (('white', '#ffffff', '#000000'),
                                                   ('black', '#000000', '#ffffff')):
                with self.subTest(theme=theme):
                    profile.save(theme=theme)
                    restored = appearance_profile.AppearanceProfile.initialize(root / 'app', common_defaults_path=common)
                    self.assertEqual(restored.theme, theme)
                    self.assertEqual(restored.palette['bg'], background)
                    self.assertEqual(restored.palette['fg'], foreground)

    def test_light_is_available_in_shipped_defaults(self):
        defaults = appearance_profile._defaults(appearance_profile._module_defaults_path())
        self.assertEqual(defaults['light']['theme'], 'light')
        self.assertEqual(defaults['light']['palette']['bg'], '#e8edf3')
        self.assertEqual(defaults['light']['palette']['fg'], '#202b38')


if __name__ == '__main__':
    unittest.main()
