import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src' / 'editor'))
from flprog_editor import Studio
from board_manager import HardwareFeatures
from board_service import CliError


class LegacyBoardUXTests(unittest.TestCase):
    def setUp(self):
        self.studio = Studio.__new__(Studio)
        self.studio._unresolved_board_warning = None
        self.studio._pending_legacy_confirmation = {'skipped_keys': ['dbg', 'opt']}
        self.studio.busy = False
        self.studio.service = Mock(running=False)
        self.studio.config_data = {'fqbn': 'rp2040:rp2040:rpipico'}
        self.studio.append_output = Mock()
        self.studio.set_status = Mock()
        self.studio.boards_dialog = Mock()

    def test_defaults_warn_without_modal_or_changing_board(self):
        self.studio.config_data = {'fqbn': 'esp32:esp32:esp32s3_eis'}
        with patch('flprog_editor.messagebox.askyesno') as modal:
            self.studio.warn_board_defaults('old warning')
        modal.assert_not_called()
        self.assertIsNone(self.studio._unresolved_board_warning)
        self.assertIn('dbg, opt', self.studio._legacy_defaults_warning)
        self.assertEqual(self.studio.config_data['fqbn'], 'esp32:esp32:esp32s3_eis')
        self.studio.boards_dialog.assert_not_called()

    def test_build_and_export_reach_save_step(self):
        self.studio.warn_board_defaults('legacy')
        self.studio.busy = False
        self.studio.service = Mock(running=False)
        self.studio.upload_dialog = None
        self.studio.hardware_dialog = None
        self.studio.hardware_busy = False
        self.studio.project = Path('project.ino')
        self.studio.cancel_auto = Mock()
        self.studio.save_all = Mock(return_value=False)
        for kind in ('build', 'export'):
            self.studio.start_build(kind)
        self.assertEqual(self.studio.save_all.call_count, 2)
        self.studio.boards_dialog.assert_not_called()

    def test_upload_and_uf2_require_confirmation(self):
        self.studio.warn_board_defaults('legacy')
        with patch('flprog_editor.messagebox.askyesno', return_value=False):
            for kind in ('upload', 'uf2'):
                self.studio.start_build(kind)
            self.studio.start_upload()
            self.studio.start_ota_upload()
        self.studio.boards_dialog.assert_not_called()

    def test_busy_operations_never_prompt(self):
        self.studio.warn_board_defaults('legacy')
        self.studio.service.running = True
        with patch.object(self.studio, 'require_legacy_board_confirmation') as confirm:
            self.studio.start_build('upload')
            self.studio.start_build('uf2')
            self.studio.start_upload()
            self.studio.start_ota_upload()
        confirm.assert_not_called()

    def test_wrong_uf2_family_never_prompts(self):
        self.studio.warn_board_defaults('legacy')
        self.studio.config_data['fqbn'] = 'esp32:esp32:esp32s3_eis'
        with patch.object(self.studio, 'require_legacy_board_confirmation') as confirm, \
             patch('flprog_editor.messagebox.showerror') as error:
            self.studio.start_build('uf2')
        confirm.assert_not_called()
        error.assert_called_once()

    def test_confirm_once_and_reuse(self):
        self.studio.warn_board_defaults('legacy')
        self.studio.config_data = {'fqbn': 'v:a:b', 'arduino_cli': 'cli', 'cli_config': 'config'}
        self.studio.board_labels = {'v:a:b': 'Board'}
        self.studio.service = Mock(log_dir='logs')
        self.studio.persist = Mock(return_value=True)
        with patch('flprog_editor.messagebox.askyesno', return_value=True) as prompt, \
             patch('flprog_editor.BoardService'), \
             patch('flprog_editor.confirmed_legacy_fqbn', return_value='v:a:b'), \
             patch.object(HardwareFeatures, 'apply_board_profile', return_value=True):
            self.assertTrue(self.studio.require_legacy_board_confirmation())
            self.assertTrue(self.studio.require_legacy_board_confirmation())
        prompt.assert_called_once()

    def test_unresolved_board_still_blocks_build(self):
        self.studio._unresolved_board_warning = 'unknown board'
        self.studio.start_build()
        self.studio.set_status.assert_called_once()

    def test_applied_profile_clears_defaults_warning(self):
        self.studio.warn_board_defaults('legacy')
        self.studio.config_data = {'arduino_cli': 'cli', 'cli_config': 'config'}
        self.studio.service = Mock(log_dir='logs')
        self.studio.persist = Mock(return_value=True)
        with patch.object(HardwareFeatures, 'apply_board_profile', return_value=True), \
             patch('flprog_editor.confirmed_legacy_fqbn', return_value='v:a:b'):
            self.studio.apply_board_profile('v:a:b', 'Board')
        self.assertIsNone(self.studio._legacy_defaults_warning)
        self.assertTrue(self.studio.config_data['legacy_board_approvals'])

    def test_invalid_same_board_keeps_warning(self):
        self.studio.warn_board_defaults('legacy')
        self.studio._pending_legacy_confirmation['source_fqbn'] = 'v:a:b'
        self.studio.config_data = {'arduino_cli': 'cli', 'cli_config': 'config'}
        self.studio.service = Mock(log_dir='logs')
        with patch('flprog_editor.BoardService'), \
             patch('flprog_editor.confirmed_legacy_fqbn', return_value=None), \
             patch.object(HardwareFeatures, 'apply_board_profile') as apply:
            self.assertFalse(self.studio.apply_board_profile('v:a:b', 'Board'))
        apply.assert_not_called()
        self.assertTrue(self.studio._legacy_defaults_warning)

    def test_cli_error_keeps_confirmation_pending(self):
        self.studio.warn_board_defaults('legacy')
        self.studio._pending_legacy_confirmation['source_fqbn'] = 'v:a:b'
        self.studio.config_data = {'fqbn': 'v:a:b', 'arduino_cli': 'cli', 'cli_config': 'config'}
        self.studio.service = Mock(log_dir='logs')
        with patch('flprog_editor.BoardService'), \
             patch('flprog_editor.confirmed_legacy_fqbn', side_effect=CliError('CLI failed')), \
             patch('flprog_editor.messagebox.askyesno', return_value=True), \
             patch.object(HardwareFeatures, 'apply_board_profile') as apply:
            self.assertFalse(self.studio.apply_board_profile('v:a:b', 'Board'))
            self.assertFalse(self.studio.require_legacy_board_confirmation())
        apply.assert_not_called()
        self.assertTrue(self.studio._legacy_defaults_warning)

    def test_switch_project_clears_legacy_state(self):
        self.studio.warn_board_defaults('legacy')
        self.studio.project = Path('old')
        self.studio.docs = {}
        self.studio.workspace_lease = None
        self.studio.ensure_idle = Mock(return_value=True)
        self.studio.confirm_documents = Mock(return_value=True)
        self.studio.open_doc = Mock(return_value=object())
        for method in ('cancel_auto', 'load_project_board', 'refresh_project', 'persist', 'title'):
            setattr(self.studio, method, Mock())
        self.studio.project_name = Mock()
        self.studio.work_root = Path('.')
        self.studio.app_title = 'IDE'
        with tempfile.TemporaryDirectory() as temp:
            folder = Path(temp) / 'new'
            folder.mkdir()
            sketch = folder / 'new.ino'
            sketch.touch()
            with patch('flprog_editor.WorkspaceLease'), \
                 patch('flprog_editor.project_display_name', return_value='new'):
                self.assertTrue(self.studio.set_project(sketch))
        self.assertIsNone(self.studio._legacy_defaults_warning)
        self.assertIsNone(self.studio._pending_legacy_confirmation)


if __name__ == '__main__':
    unittest.main()
