import sys
import unittest
from pathlib import Path

EDITOR_SOURCE = Path(__file__).resolve().parents[1] / 'src' / 'editor'
sys.path.insert(0, str(EDITOR_SOURCE))

import editor_widgets
from editor_theme import FONT_LOG
from appearance_profile import _PALETTES


def _linear_channel(value):
    value /= 255
    return value / 12.92 if value <= 0.04045 else ((value + 0.055) / 1.055) ** 2.4


def _contrast(foreground, background):
    def luminance(color):
        channels = [_linear_channel(int(color[index:index + 2], 16)) for index in (1, 3, 5)]
        return sum(channel * weight for channel, weight in zip(channels, (0.2126, 0.7152, 0.0722)))

    high, low = sorted((luminance(foreground), luminance(background)), reverse=True)
    return (high + 0.05) / (low + 0.05)


class LightEditorReadabilityTests(unittest.TestCase):
    def test_each_light_syntax_color_is_contrastive_on_light_editor_background(self):
        self.assertEqual(set(editor_widgets.LIGHT_SYNTAX_COLORS), {
            'comment', 'string', 'number', 'keyword', 'preproc',
        })
        for tag, foreground in editor_widgets.LIGHT_SYNTAX_COLORS.items():
            with self.subTest(tag=tag):
                self.assertGreaterEqual(_contrast(foreground, '#e8edf3'), 4.5)

    def test_light_base_text_gutter_and_current_line_keep_contrast(self):
        light = _PALETTES['light']
        for label, foreground in (('base', light['fg']), ('gutter', light['muted']),
                                  ('active gutter', light['accent'])):
            with self.subTest(label=label):
                self.assertGreaterEqual(_contrast(foreground, light['bg']), 4.5)
        self.assertGreaterEqual(_contrast(light['fg'], light['surface']), 4.5)

    def test_light_profile_selects_light_syntax_colors(self):
        light_background = '#e8edf3'
        self.assertIs(editor_widgets._syntax_colors_for_background(light_background),
                      editor_widgets.LIGHT_SYNTAX_COLORS)
        self.assertIs(editor_widgets._syntax_colors_for_background('#0b1d31'),
                      editor_widgets.DARK_SYNTAX_COLORS)

    def test_code_font_uses_profile_family_and_readable_base_size(self):
        self.assertEqual(editor_widgets.EDITOR_FONT_FAMILY, FONT_LOG[0])
        self.assertEqual(editor_widgets.EDITOR_BASE_FONT_SIZE, max(11, int(FONT_LOG[1])))


if __name__ == '__main__':
    unittest.main()
