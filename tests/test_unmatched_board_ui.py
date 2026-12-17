import sys
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src' / 'editor'))
from flprog_editor import Studio, acknowledged_board_fqbn
from board_manager import HardwareFeatures
from flprog_transfer import confirmation_key


class UnmatchedBoardUITests(unittest.TestCase):
    def test_acknowledgement_does_not_report_previous_board(self):
        self.assertEqual(acknowledged_board_fqbn('opened', 'old:arch:board',
                         {'board_warning': 'Плата не найдена'}), '')
        self.assertEqual(acknowledged_board_fqbn('opened', 'new:arch:board', {}), 'new:arch:board')
        self.assertEqual(acknowledged_board_fqbn('error', 'old:arch:board', None), '')

    def test_warning_offers_board_manager_without_building(self):
        studio = Mock()
        with patch('flprog_editor.messagebox.askyesno', return_value=True):
            Studio.warn_unmatched_board(studio, 'Плата не найдена')
        self.assertEqual(studio._unresolved_board_warning, 'Плата не найдена')
        studio.cancel_auto.assert_called_once()
        studio.boards_dialog.assert_called_once()
        studio.start_build.assert_not_called()

    def test_declining_manager_keeps_build_blocked(self):
        studio = Mock()
        with patch('flprog_editor.messagebox.askyesno', return_value=False):
            Studio.warn_unmatched_board(studio, 'Плата не найдена')
        studio.boards_dialog.assert_not_called()
        Studio.start_build(studio)
        studio.set_status.assert_called()
        studio.service.start.assert_not_called()

    def test_auto_build_is_not_scheduled_with_warning(self):
        studio = Mock()
        studio._unresolved_board_warning = 'Плата не найдена'
        studio.config_data = {'auto_build': True}
        studio.project = Path('project')
        Studio.schedule_auto(studio)
        studio.after.assert_not_called()

    def test_defaults_warning_allows_auto_build_until_profile_applied(self):
        studio = Studio.__new__(Studio)
        studio._unresolved_board_warning = None
        studio.cancel_auto = Mock()
        studio.append_output = Mock()
        studio.set_status = Mock()
        studio.boards_dialog = Mock()
        with patch('flprog_editor.messagebox.askyesno', return_value=False):
            studio.warn_board_defaults('Проверьте параметры платы')
        studio.cancel_auto.assert_not_called()
        studio.config_data = {'auto_build': True}
        studio.project = Path('project')
        studio.after = Mock()
        Studio.schedule_auto(studio)
        studio.after.assert_called_once()
        self.assertIsNone(studio._unresolved_board_warning)
        self.assertTrue(studio._legacy_defaults_warning)
        with patch.object(HardwareFeatures, 'apply_board_profile', return_value=True):
            studio.apply_board_profile('vendor:arch:board', 'Board')
        self.assertIsNone(studio._unresolved_board_warning)

    def test_failed_profile_keeps_warning(self):
        studio = Studio.__new__(Studio)
        studio._unresolved_board_warning = 'Плата не найдена'
        with patch.object(HardwareFeatures, 'apply_board_profile', return_value=False):
            self.assertIs(studio.apply_board_profile('vendor:arch:board', 'Board'), False)
        self.assertEqual(studio._unresolved_board_warning, 'Плата не найдена')

    def test_confirmation_saved_only_after_success_for_same_board(self):
        identity = {'source_fqbn': 'v:a:b:legacy=default', 'core_version': '1', 'skipped_keys': ['legacy']}
        studio = Studio.__new__(Studio)
        studio._pending_legacy_confirmation = identity
        studio.config_data = {'arduino_cli': 'cli', 'cli_config': 'config'}
        studio.service = Mock(log_dir='logs')
        studio.persist = Mock(return_value=False)
        chosen = 'v:a:b:opt=chosen'
        with patch.object(HardwareFeatures, 'apply_board_profile', return_value=True), \
             patch('flprog_editor.confirmed_legacy_fqbn', return_value=chosen):
            studio.apply_board_profile(chosen, 'Board')
        self.assertNotIn(confirmation_key(identity), studio.config_data['legacy_board_approvals'])

        studio._pending_legacy_confirmation = identity
        studio.persist.return_value = True
        with patch.object(HardwareFeatures, 'apply_board_profile', return_value=True), \
             patch('flprog_editor.confirmed_legacy_fqbn', return_value=chosen):
            studio.apply_board_profile(chosen, 'Board')
        self.assertEqual(studio.config_data['legacy_board_approvals'][confirmation_key(identity)], chosen)

    def test_successful_profile_clears_warning(self):
        studio = Studio.__new__(Studio)
        studio._unresolved_board_warning = 'Плата не найдена'
        with patch.object(HardwareFeatures, 'apply_board_profile', return_value=True):
            self.assertTrue(studio.apply_board_profile('vendor:arch:board', 'Board'))
        self.assertIsNone(studio._unresolved_board_warning)


if __name__ == '__main__':
    unittest.main()
