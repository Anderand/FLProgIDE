import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src' / 'editor'))
from board_service import BoardService
from classic_boards import classic_mapping_key, classic_options


class ClassicMappingTests(unittest.TestCase):
    def test_key_includes_installation_id_and_name(self):
        with tempfile.TemporaryDirectory() as folder:
            key = classic_mapping_key(folder, 7, 'A')
            self.assertEqual(key, classic_mapping_key(Path(folder) / '.', 7, 'A'))
            self.assertNotEqual(key, classic_mapping_key(folder, 7, 'B'))
            self.assertNotEqual(key, classic_mapping_key(folder, 8, 'A'))
            self.assertNotEqual(key, classic_mapping_key(Path(folder) / 'other', 7, 'A'))

    def test_mapping_is_validated_and_native_target_wins(self):
        with tempfile.TemporaryDirectory() as folder:
            key = classic_mapping_key(folder, 7, 'A')
            mappings = {key: 'vendor:arch:new'}
            service = BoardService('cli', Path(folder) / 'config' / 'settings.json', folder,
                                   folder, classic_mappings=mappings)
            row = {'id': 7, 'name': 'A', 'package': 'vendor', 'platform': 'arch',
                   'board': 'old', 'options': [['CPU', 'old_240']]}
            def profile(boards):
                with patch('classic_boards.load_classic_catalog', return_value=([row], '')):
                    return service._with_classic({'boards': [{'fqbn': b} for b in boards]}, True)['classic_profiles'][0]
            manual = profile(['vendor:arch:new'])
            self.assertEqual(manual['fqbn'], 'vendor:arch:new')
            self.assertTrue(manual['manual_mapping'])
            self.assertEqual(classic_options(manual, {'config_options': []}), ({}, []))
            self.assertEqual(profile(['vendor:arch:old', 'vendor:arch:new'])['fqbn'], 'vendor:arch:old')
            self.assertFalse(profile(['vendor:arch:old'])['manual_mapping'])
            mappings[key] = 'vendor:arch:missing'
            self.assertEqual(profile(['vendor:arch:new'])['fqbn'], '')
            self.assertTrue(profile(['vendor:arch:new'])['manual_mapping'])
            mappings.clear()
            self.assertFalse(profile(['vendor:arch:new'])['manual_mapping'])


if __name__ == '__main__':
    unittest.main()
