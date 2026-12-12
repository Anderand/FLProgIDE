import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src' / 'editor'))

from board_manager import HardwareFeatures, grouped_board_rows


class BoardFilterTests(unittest.TestCase):
    def setUp(self):
        self.boards = [
            {'name': 'FLProg C3', 'fqbn': 'esp32:esp32:flp_c3'},
            {'name': 'Generic Dev Module', 'fqbn': 'esp32:esp32:esp32'},
            {'name': 'FLProg Nano', 'fqbn': 'arduino:avr:flp_nano'},
        ]

    def test_flprog_filter_and_case_insensitive_search(self):
        rows = grouped_board_rows(self.boards, True, 'C3')
        leaves = [board['fqbn'] for _maker, _family, members in rows for board in members]
        self.assertEqual(leaves, ['esp32:esp32:flp_c3'])

    def test_unfiltered_search_can_find_vendor_and_board_name(self):
        rows = grouped_board_rows(self.boards, False, 'generic')
        self.assertEqual([board['name'] for _, _, members in rows for board in members],
                         ['Generic Dev Module'])
        rows = grouped_board_rows(self.boards, False, 'arduino')
        self.assertEqual([board['fqbn'] for _, _, members in rows for board in members],
                         ['arduino:avr:flp_nano'])

    def test_results_are_grouped_and_sorted(self):
        rows = grouped_board_rows(self.boards, False)
        self.assertEqual([family for _, family, _ in rows], ['avr', 'esp32'])
        self.assertEqual(rows[1][1], 'esp32')

    def test_failed_persist_does_not_claim_board_settings_were_saved(self):
        class Variable:
            def set(self, _value):
                pass
        class App:
            config_data = {'fqbn': 'old:board:entry'}
            board_labels = {}
            project = None
            board_var = Variable()
            def board_name(self):
                return self.config_data['fqbn']
            def cancel_auto(self):
                pass
            def persist(self):
                return False
            def set_status(self, text):
                self.status_text = text
        app = App()
        self.assertFalse(HardwareFeatures.apply_board_profile(app, 'esp32:esp32:flp_c3', 'FLProg C3'))
        self.assertIn('текущем окне', app.status_text)


if __name__ == '__main__':
    unittest.main()
