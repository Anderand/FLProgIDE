import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src/editor'))
from esp32_flprog_boards import repair_flprog_boards


class LegacyBoardOverlayTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.source, self.target = root / '3.3.11', root / '2.0.17'
        self.source.mkdir()
        self.target.mkdir()
        (self.target / 'variants/esp32c3').mkdir(parents=True)
        (self.source / 'boards.txt').write_text(
            'esp32c3_eis.name=FLProg C3\nesp32c3_eis.build.mcu=esp32c3\n'
            'esp32c3_eis.build.variant=esp32c3\nesp32c3_eis.build.board=FLP_C3\n'
            'esp32c3_eis.compiler.sdk.path=unsafe\nesp32c5_eis.name=C5\n', encoding='utf-8')
        (self.source / 'boards.local.txt').write_text(
            'esp32c3_eis.compiler.sdk.path=unsafe\n', encoding='utf-8')
        (self.target / 'boards.txt').write_text(
            'esp32c3.name=ESP32 C3\nesp32c3.build.mcu=esp32c3\n'
            'esp32c3.build.variant=esp32c3\nesp32c3.menu.FlashSize.4M=4 MB\n',
            encoding='utf-8')
        (self.target / 'platform.txt').write_text('version=2.0.17\n', encoding='utf-8')

    def test_preserves_stock_recipes_and_unrelated_local_settings(self):
        local = self.target / 'boards.local.txt'
        local.write_text('other.name=Other\n', encoding='utf-8')
        self.assertEqual(repair_flprog_boards(self.source, self.target), ('esp32c3_eis',))
        result = local.read_text(encoding='utf-8')
        self.assertIn('other.name=Other', result)
        self.assertIn('esp32c3_eis.build.board=FLP_C3', result)
        self.assertIn('esp32c3_eis.menu.FlashSize.4M=4 MB', result)
        self.assertNotIn('unsafe', result)
        self.assertNotIn('esp32c5_eis', result)
        self.assertEqual(len(list(self.target.glob('*.bak'))), 1)
        repair_flprog_boards(self.source, self.target)
        self.assertEqual(len(list(self.target.glob('*.bak'))), 1)

    def test_conflicts_and_missing_variants_do_not_modify_target(self):
        local = self.target / 'boards.local.txt'
        local.write_text('esp32c3_eis.name=User board\n', encoding='utf-8')
        with self.assertRaises(ValueError):
            repair_flprog_boards(self.source, self.target)
        self.assertEqual(local.read_text(encoding='utf-8'), 'esp32c3_eis.name=User board\n')
        (self.target / 'variants/esp32c3').rmdir()
        with self.assertRaises(ValueError):
            repair_flprog_boards(self.source, self.target)
        self.assertFalse(list(self.target.glob('*.bak')))

    def test_rejects_wrong_mcu_and_same_platform(self):
        board = self.target / 'boards.txt'
        board.write_text('esp32c3.name=Wrong\nesp32c3.build.mcu=esp32\n', encoding='utf-8')
        with self.assertRaises(ValueError):
            repair_flprog_boards(self.source, self.target)
        with self.assertRaises(ValueError):
            repair_flprog_boards(self.source, self.source)
        self.assertFalse((self.target / 'boards.local.txt').exists())

    def test_pico_fallback_requires_matching_variant_and_reports_skips(self):
        with (self.source / 'boards.txt').open('a', encoding='utf-8') as stream:
            stream.write('esp32_pico_eis.name=FLProg Pico\nesp32_pico_eis.build.mcu=esp32\n'
                         'esp32_pico_eis.build.variant=m5stack_atom\n'
                         'esp32_pico_eis.build.board=FLP_PICO\n'
                         'esp32c5_eis.name=FLProg: C5\n')
        with (self.target / 'boards.txt').open('a', encoding='utf-8') as stream:
            stream.write('m5stack-atom.name=ATOM\nm5stack-atom.build.mcu=esp32\n'
                         'm5stack-atom.build.variant=m5stack_atom\n')
        (self.target / 'variants/m5stack_atom').mkdir()
        result = repair_flprog_boards(self.source, self.target)
        self.assertIn('esp32_pico_eis', result)
        self.assertEqual(result.skipped[0][0], 'esp32c5_eis')
        self.assertIn('esp32_pico_eis.build.board=FLP_PICO',
                      (self.target / 'boards.local.txt').read_text(encoding='utf-8'))
        (self.target / 'boards.txt').write_text(
            'esp32c3.name=C3\nesp32c3.build.mcu=esp32c3\n'
            'm5stack-atom.name=ATOM\nm5stack-atom.build.mcu=esp32\n'
            'm5stack-atom.build.variant=wrong\n', encoding='utf-8')
        result = repair_flprog_boards(self.source, self.target)
        self.assertNotIn('esp32_pico_eis', result)
        self.assertIn('esp32_pico_eis', dict(result.skipped))
