import sys
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src' / 'editor'))
from flprog_editor import Studio
from flprog_transfer import confirmation_key
from board_manager import HardwareFeatures


class LegacyBoardCoreUITests(unittest.TestCase):
    def setUp(self):
        self.studio = Studio.__new__(Studio)
        self.studio.project = Path('example-project')
        self.fqbn = 'esp32:esp32:esp32c3_eis:CPUFreq=160'
        self.identity = {'source_fqbn': self.fqbn, 'core_version': '3.3.11',
                         'skipped_keys': ['PSRAM']}
        self.studio._pending_legacy_confirmation = self.identity
        self.studio.config_data = {'fqbn': self.fqbn, 'arduino_cli': 'cli', 'cli_config': 'base'}
        self.studio.service = Mock(log_dir='logs')
        self.studio.append_output = Mock()
        self.studio.set_status = Mock()
        self.studio.persist = Mock(return_value=True)

    def test_warning_shows_original_values_at_confirmation(self):
        warning = 'Параметры Classic: PSRAM=esp32s2_eis_disabled'
        self.studio.warn_board_defaults(warning)
        with patch('flprog_editor.messagebox.askyesno', return_value=False) as prompt:
            self.assertFalse(self.studio.require_legacy_board_confirmation())
        self.assertIn('PSRAM=esp32s2_eis_disabled', prompt.call_args.args[1])

    def test_confirmation_uses_project_core_and_scopes_approval(self):
        with patch('project_core_settings.load_project_core', return_value='2.0.17'), \
             patch('esp32_core.esp32_core_config', return_value='core-config') as config, \
             patch('flprog_editor.BoardService') as service, \
             patch('flprog_editor.confirmed_legacy_fqbn', return_value=self.fqbn) as validate, \
             patch.object(HardwareFeatures, 'apply_board_profile', return_value=True):
            self.assertTrue(self.studio.apply_board_profile(self.fqbn, 'C3'))
        config.assert_called_once_with('base', '2.0.17', cli='cli', fqbn=self.fqbn)
        service.assert_called_once_with('cli', 'core-config', 'logs')
        current = dict(self.identity, core_version='2.0.17')
        self.assertEqual(validate.call_args.args[0], current)
        self.assertEqual(self.studio.config_data['legacy_board_approvals'][confirmation_key(current)], self.fqbn)
        self.assertNotIn(confirmation_key(self.identity), self.studio.config_data['legacy_board_approvals'])

    def test_unavailable_core_keeps_confirmation_pending(self):
        with patch('project_core_settings.load_project_core', return_value='2.0.17'), \
             patch('esp32_core.esp32_core_config', side_effect=ValueError('core unavailable')), \
             patch.object(HardwareFeatures, 'apply_board_profile') as apply:
            self.assertFalse(self.studio.apply_board_profile(self.fqbn, 'C3'))
        apply.assert_not_called()
        self.assertEqual(self.studio._pending_legacy_confirmation, self.identity)


if __name__ == '__main__':
    unittest.main()
