import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src' / 'editor'))
from flprog_transfer import compilation_profile, confirmation_key, confirmed_legacy_fqbn


def menu(key, *values):
    return {'option': key, 'values': [{'value': v, 'selected': i == 0}
                                      for i, v in enumerate(values)]}


class InheritedClassicOptionsTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / 'preferences.txt'
        self.service = Mock()
        self.service.boards.return_value = [{'fqbn': 'esp32:esp32:esp32s2_eis'},
                                            {'fqbn': 'esp32:esp32:esp32s_dev_eis'}]
        details = {
            'esp32c3_eis': [menu('FlashSize', '4M', '8M')],
            'esp32s2_eis': [menu('DFUOnBoot', 'default', 'dfu'),
                           menu('MSCOnBoot', 'default', 'msc'),
                           menu('PSRAM', 'disabled', 'enabled'),
                           menu('UploadMode', 'default', 'cdc'),
                           menu('FlashSize', '8M', '4M')],
            'esp32s_dev_eis': [menu('EventsCore', '1', '0'), menu('LoopCore', '1', '0')],
        }
        self.service.details.side_effect = lambda fqbn: {
            'name': fqbn, 'version': '3.3.11', 'config_options': details[fqbn.split(':')[2]]}

    def preferences(self, custom):
        self.path.write_text('target_package=esp32\ntarget_platform=esp32\nboard=esp32c3_eis\n'
                             + custom, encoding='utf-8')

    def test_inherited_defaults_require_explicit_approval(self):
        self.preferences('custom_DFUOnBoot=esp32s2_eis_default\n'
                         'custom_EventsCore=esp32s_dev_eis_1\n'
                         'custom_LoopCore=esp32s_dev_eis_1\n'
                         'custom_MSCOnBoot=esp32s2_eis_default\n'
                         'custom_PSRAM=esp32s2_eis_disabled\n'
                         'custom_UploadMode=esp32s2_eis_default\n'
                         'custom_FlashSize=esp32c3_eis_8M\n')
        profile = compilation_profile(self.path, self.service)
        self.assertEqual(profile['fqbn'], 'esp32:esp32:esp32c3_eis:FlashSize=8M')
        self.assertEqual(profile['legacy_confirmation']['skipped_keys'],
                         ['DFUOnBoot', 'EventsCore', 'LoopCore', 'MSCOnBoot', 'PSRAM', 'UploadMode'])
        self.assertIn('PSRAM=esp32s2_eis_disabled', profile['board_defaults_warning'])
        self.assertIsNone(confirmed_legacy_fqbn(profile['legacy_confirmation'], {}, self.service))

    def test_supported_inherited_default_uses_target_default_pending_review(self):
        self.preferences('custom_FlashSize=esp32s2_eis_8M\n')
        profile = compilation_profile(self.path, self.service)
        self.assertEqual(profile['fqbn'], 'esp32:esp32:esp32c3_eis:FlashSize=4M')
        self.assertEqual(profile['legacy_confirmation']['skipped_keys'], ['FlashSize'])
        self.assertIn('FlashSize=esp32s2_eis_8M', profile['board_defaults_warning'])
        approved = 'esp32:esp32:esp32c3_eis:FlashSize=8M'
        identity = profile['legacy_confirmation']
        self.assertEqual(confirmed_legacy_fqbn(identity, {confirmation_key(identity): approved}, self.service),
                         approved)

    def test_unsupported_nondefault_and_unknown_values_are_rejected(self):
        for custom in ('custom_PSRAM=esp32s2_eis_enabled\n',
                       'custom_FlashSize=esp32s2_eis_4M\n',
                       'custom_PSRAM=unknown_board_disabled\n',
                       'custom_PSRAM=esp32s2_eis_invalid\n'):
            with self.subTest(custom=custom):
                self.preferences(custom)
                with self.assertRaises(ValueError):
                    compilation_profile(self.path, self.service)
