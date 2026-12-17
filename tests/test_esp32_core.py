import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src/editor'))
from esp32_core import (DEFAULT_ESP32_CORE_VERSION, ESP32_INDEX_URL, esp32_core_config, esp32_core_status,
                        normalize_esp32_core_version, validate_esp32_board)


class Esp32CoreTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.config = self.root / 'config.json'
        self.data = self.root / 'portable'
        self.config.write_text(json.dumps({'directories': {'data': str(self.data),
            'user': str(self.root / 'sketchbook'), 'downloads': str(self.root / 'downloads')},
            'board_manager': {'additional_urls': ['https://example.org/index.json']}}), encoding='utf-8')

    def install_fixture(self, version):
        root = self.data if version == DEFAULT_ESP32_CORE_VERSION else self.data / 'core-data' / ('esp32-' + version)
        platform = root / 'packages/esp32/hardware/esp32' / version
        platform.mkdir(parents=True)
        (platform / 'platform.txt').write_text('name=ESP32\nversion=' + version, encoding='utf-8')
        (platform / 'boards.txt').write_text('esp32c3.name=ESP32-C3\nmenu.FlashSize=Flash Size\n'
            'esp32c3.menu.FlashSize.4M=4 MB\n', encoding='utf-8')
        return root

    def test_missing_version_defaults_and_unknown_is_rejected(self):
        self.assertEqual(normalize_esp32_core_version(None), '3.3.11')
        with self.assertRaises(ValueError):
            normalize_esp32_core_version('../../other')

    def test_isolated_config_preserves_default_and_other_settings(self):
        self.install_fixture('3.3.11')
        root = self.install_fixture('2.0.17')
        before = self.config.read_bytes()
        fqbn = 'esp32:esp32:esp32c3:FlashSize=4M'
        self.assertEqual(esp32_core_config(self.config, '3.3.11', fqbn=fqbn), self.config)
        selected = esp32_core_config(self.config, '2.0.17', fqbn=fqbn)
        self.assertEqual(selected, root / 'arduino-cli.json')
        settings = json.loads(selected.read_text(encoding='utf-8'))
        self.assertEqual(settings['directories']['data'], str(root))
        self.assertEqual(settings['board_manager']['additional_urls'], [ESP32_INDEX_URL])
        self.assertEqual(settings['directories']['downloads'], str(root / 'downloads'))
        self.assertEqual(self.config.read_bytes(), before)
        self.assertEqual(validate_esp32_board('', selected, fqbn)['version'], '2.0.17')

    def test_missing_core_board_and_options_fail_without_installing(self):
        self.assertFalse(esp32_core_status(self.config, '2.0.9')['available'])
        self.install_fixture('2.0.9')
        self.assertFalse(esp32_core_status(self.config, '2.0.9', 'esp32:esp32:missing')['available'])
        self.assertFalse(esp32_core_status(self.config, '2.0.9', 'esp32:esp32:esp32c3:FlashSize=8M')['available'])
        with self.assertRaises(ValueError):
            esp32_core_config(self.config, '2.0.9', fqbn='esp32:esp32:missing')
