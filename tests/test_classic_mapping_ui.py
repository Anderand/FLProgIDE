import sys
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src' / 'editor'))
from board_manager import BoardManager, classic_profile_options, matching_installed_boards


class ClassicMappingUITests(unittest.TestCase):
    def setUp(self):
        self.manager = Mock()
        self.manager.mutations_blocked.return_value = False
        self.manager.metadata_working = False
        self.manager.boards = [{'name': 'Uno', 'fqbn': 'arduino:avr:uno'},
                               {'name': 'Nano', 'fqbn': 'arduino:avr:nano'}]
        self.manager.app.config_data = {'classic_board_mappings': {'root:1': 'arduino:avr:uno'}}
        self.manager.app.persist.return_value = True

    def test_search_never_selects_a_board(self):
        self.assertEqual(matching_installed_boards(self.manager.boards, 'NANO'), [self.manager.boards[1]])
        self.assertEqual(matching_installed_boards(self.manager.boards, 'missing'), [])

    def test_manual_mapping_does_not_transfer_options(self):
        with patch('board_manager.classic_options') as translate:
            self.assertEqual(classic_profile_options({'manual_mapping': True}, {}), ({}, []))
            translate.assert_not_called()

    def test_save_only_installed_board_and_remove(self):
        save = lambda fqbn: BoardManager.save_classic_mapping(self.manager, 'root:1', fqbn)
        self.assertFalse(save('missing:arch:board'))
        self.assertTrue(save('arduino:avr:nano'))
        self.assertEqual(self.manager.app.config_data['classic_board_mappings']['root:1'], 'arduino:avr:nano')
        self.assertTrue(save(None))
        self.assertEqual(self.manager.app.config_data['classic_board_mappings'], {})

    def test_failed_persistence_rolls_back(self):
        self.manager.app.persist.return_value = False
        self.assertFalse(BoardManager.save_classic_mapping(self.manager, 'root:1', 'arduino:avr:nano'))
        self.assertEqual(self.manager.app.config_data['classic_board_mappings']['root:1'], 'arduino:avr:uno')
        self.manager.refresh_classic_boards.assert_not_called()


if __name__ == '__main__':
    unittest.main()
