import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src' / 'editor'))
from flprog_transfer import compilation_profile, confirmation_key, confirmed_legacy_fqbn
from flprog_bridge import optional_compilation_profile


class LegacyBoardOptionsTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / 'preferences.txt'
        self.service = Mock()
        self.service.details.return_value = {'name': 'ESP32 S3', 'config_options': [
            {'option': 'FlashSize', 'values': [{'value': '4M', 'selected': True}, {'value': '8M'}]}]}
        self.service.details.return_value['version'] = '3.3.11'

    def preferences(self, extra):
        self.path.write_text('target_package=esp32\ntarget_platform=esp32\nboard=esp32s3_eis\n' + extra,
                             encoding='utf-8')

    def test_legacy_defaults_preserve_supported_values_and_warn(self):
        keys = 'dbg opt pnum rtlib upload_method usb xserial xusb'.split()
        self.preferences('custom_FlashSize=esp32s3_eis_8M\n' + ''.join(
            'custom_%s=esp32s3_eis_default\n' % key for key in keys))
        profile, warning = optional_compilation_profile(self.path, self.service)
        self.assertFalse(warning)
        self.assertEqual(profile['fqbn'], 'esp32:esp32:esp32s3_eis:FlashSize=8M')
        self.assertIn('значения по умолчанию пакета', profile['board_defaults_warning'])
        for key in keys:
            self.assertIn(key, profile['board_defaults_warning'])

    def test_unknown_nondefault_blocks_profile(self):
        self.preferences('custom_dbg=esp32s3_eis_custom\n')
        profile, warning = optional_compilation_profile(self.path, self.service)
        self.assertIsNone(profile)
        self.assertIn('dbg=custom', warning)

    def test_invalid_supported_value_blocks_profile(self):
        self.preferences('custom_FlashSize=esp32s3_eis_default\n')
        with self.assertRaises(ValueError):
            compilation_profile(self.path, self.service)

    def test_supported_profile_has_no_warning(self):
        self.preferences('custom_FlashSize=esp32s3_eis_8M\n')
        self.assertNotIn('board_defaults_warning', compilation_profile(self.path, self.service))

    def test_foreign_prefix_blocks_profile(self):
        self.preferences('custom_dbg=otherboard_default\n')
        profile, warning = optional_compilation_profile(self.path, self.service)
        self.assertIsNone(profile)
        self.assertIn('dbg', warning)

    def test_approved_options_reused_only_for_same_source_and_core(self):
        self.preferences('custom_dbg=esp32s3_eis_default\n')
        profile = compilation_profile(self.path, self.service)
        identity = profile['legacy_confirmation']
        chosen = 'esp32:esp32:esp32s3_eis:FlashSize=8M'
        approvals = {confirmation_key(identity): chosen}
        accepted, warning = optional_compilation_profile(self.path, self.service, approvals)
        self.assertFalse(warning)
        self.assertEqual(accepted['fqbn'], chosen)
        self.assertNotIn('board_defaults_warning', accepted)
        self.preferences('custom_dbg=esp32s3_eis_default\ncustom_opt=esp32s3_eis_default\n')
        changed, _ = optional_compilation_profile(self.path, self.service, approvals)
        self.assertIn('board_defaults_warning', changed)
        self.service.details.return_value['version'] = '3.3.12'
        self.assertIsNone(confirmed_legacy_fqbn(identity, approvals, self.service))

    def test_wrong_board_and_invalid_options_cannot_be_approved(self):
        self.preferences('custom_dbg=esp32s3_eis_default\n')
        identity = compilation_profile(self.path, self.service)['legacy_confirmation']
        for fqbn in ('esp32:esp32:other:FlashSize=8M', 'esp32:esp32:esp32s3_eis:FlashSize=bad'):
            self.assertIsNone(confirmed_legacy_fqbn(identity, {confirmation_key(identity): fqbn}, self.service))
