import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src/editor'))
from board_service import BoardService
from esp32_core import esp32_core_status
from firmware_manager import _board_properties


class LegacyEsp32BoardTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        self.config = root / 'config.json'
        self.config.write_text(json.dumps({'directories': {'data': str(root / 'data'),
                               'user': str(root / 'user')}}), encoding='utf-8')
        self.platform = root / 'data/packages/esp32/hardware/esp32/3.3.11'
        self.platform.mkdir(parents=True)
        (self.platform / 'platform.txt').write_text('name=ESP32\n', encoding='utf-8')
        self.write_boards('ESP32C6_DEV_EIS')
        self.service = BoardService('', self.config, root / 'logs')

    def write_boards(self, macro):
        (self.platform / 'boards.txt').write_text(
            'esp32c6_eis.name=FLProg: ESP32C6 Dev Module\n'
            'esp32c6_eis.build.board=' + macro + '\n'
            'menu.FlashSize=Flash Size\nesp32c6_eis.menu.FlashSize.4M=4 MB\n', encoding='utf-8')

    def test_legacy_id_resolves_for_build_and_firmware(self):
        old = 'esp32:esp32:esp32c6_dev_eis:FlashSize=4M'
        canonical = 'esp32:esp32:esp32c6_eis:FlashSize=4M'
        self.assertEqual(self.service.details(old)['fqbn'], canonical)
        self.assertEqual(esp32_core_status(self.config, '3.3.11', old)['effective_fqbn'], canonical)
        _, props, details = _board_properties('', self.config, old)
        self.assertEqual(props['build.board'], 'ESP32C6_DEV_EIS')
        self.assertEqual(details['fqbn'], canonical)
        with self.assertRaises(ValueError):
            self.service.details(old.replace('4M', '8M'))

    def test_alias_requires_matching_installed_macro(self):
        self.write_boards('OTHER_BOARD')
        with self.assertRaisesRegex(ValueError, 'Плата не найдена'):
            self.service.details('esp32:esp32:esp32c6_dev_eis')

    def test_real_board_id_takes_precedence(self):
        with (self.platform / 'boards.local.txt').open('w', encoding='utf-8') as file:
            file.write('esp32c6_dev_eis.name=Existing board\n')
        fqbn = 'esp32:esp32:esp32c6_dev_eis'
        self.assertEqual(self.service.details(fqbn)['fqbn'], fqbn)
