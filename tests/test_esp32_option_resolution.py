import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src/editor'))
from esp32_core import esp32_core_status


class Esp32OptionResolutionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        self.config = root / 'cli.json'
        data = root / 'portable'
        self.config.write_text(json.dumps({'directories': {'data': str(data), 'user': str(root / 'user')}}))
        for version, directory in [('3.3.11', data), ('2.0.17', data / 'core-data/esp32-2.0.17')]:
            platform = directory / 'packages/esp32/hardware/esp32' / version
            platform.mkdir(parents=True)
            (platform / 'platform.txt').write_text('name=ESP32\nversion=' + version)
            menus = 'menu.FlashSize=Flash Size\ns3.menu.FlashSize.8M=8 MB\n'
            if version == '3.3.11':
                menus += 'menu.JTAGAdapter=JTAG\ns3.menu.JTAGAdapter.default=Disabled\n'
            (platform / 'boards.txt').write_text('s3.name=S3\n' + menus)

    def test_only_neutral_absent_option_is_reported(self):
        status = esp32_core_status(self.config, '2.0.17',
            'esp32:esp32:s3:FlashSize=8M,JTAGAdapter=default')
        self.assertTrue(status['available'], status['reason'])
        self.assertEqual(status['effective_fqbn'], 'esp32:esp32:s3:FlashSize=8M')
        self.assertEqual(len(status['option_notes']), 1)

    def test_nondefault_and_unknown_options_fail(self):
        for option in ('JTAGAdapter=builtin', 'FlashSize=16M', 'Unknown=default'):
            with self.subTest(option=option):
                self.assertFalse(esp32_core_status(self.config, '2.0.17', 'esp32:esp32:s3:' + option)['available'])

    def test_current_core_does_not_drop_options(self):
        status = esp32_core_status(self.config, '3.3.11', 'esp32:esp32:s3:JTAGAdapter=default')
        self.assertEqual(status['effective_fqbn'], 'esp32:esp32:s3:JTAGAdapter=default')
        self.assertEqual(status['option_notes'], [])
