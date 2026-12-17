import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src' / 'editor'))
from board_service import BoardService
from classic_boards import _valid_rows, classic_options, load_classic_catalog


class ClassicBoardTests(unittest.TestCase):
    def test_options_are_checked_against_installed_board(self):
        profile = {'board': 'test', 'options': [
            ['CPUFreq', 'test_240'], ['FlashSize', 'other_4M'], ['Unknown', 'test_x']]}
        details = {'config_options': [
            {'option': 'CPUFreq', 'values': [{'value': '240'}]},
            {'option': 'FlashSize', 'values': [{'value': '4M'}]}]}
        self.assertEqual(classic_options(profile, details), ({'CPUFreq': '240'}, ['FlashSize', 'Unknown']))

    def test_catalog_rejects_invalid_and_duplicate_ids(self):
        rows = _valid_rows([{'id': 1, 'name': 'Board', 'package': 'esp32', 'platform': 'esp32',
                             'board': '../bad', 'options': [['CPU', 'x'], ['bad']]},
                            {'id': 1, 'name': 'Duplicate'}, {'id': True, 'name': 'Bad'}])
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]['board'], '')
        self.assertEqual(rows[0]['options'], [['CPU', 'x']])

    def test_service_matches_only_installed_targets(self):
        with tempfile.TemporaryDirectory() as temp:
            service = BoardService('cli', Path(temp) / 'config' / 'settings.json', temp, 'classic')
            rows = [{'id': 1, 'name': 'New', 'package': 'esp32', 'platform': 'esp32', 'board': 's3', 'options': []},
                    {'id': 2, 'name': 'Missing', 'package': '', 'platform': '', 'board': '', 'options': []}]
            with patch('classic_boards.load_classic_catalog', return_value=(rows, '')):
                result = service._with_classic({'boards': [{'fqbn': 'esp32:esp32:s3', 'name': 'S3'}]}, True)
            profiles = {p['id']: p for p in result['classic_profiles']}
            self.assertEqual(profiles[1]['fqbn'], 'esp32:esp32:s3')
            self.assertEqual(profiles[2]['fqbn'], '')

    def test_matching_respects_identifier_case(self):
        with tempfile.TemporaryDirectory() as temp:
            service = BoardService('cli', Path(temp) / 'config' / 'settings.json', temp, 'classic')
            rows = [{'id': 1, 'name': 'Board', 'package': 'vendor', 'platform': 'arch',
                     'board': 'Board', 'options': []}]
            with patch('classic_boards.load_classic_catalog', return_value=(rows, '')):
                result = service._with_classic({'boards': [{'fqbn': 'vendor:arch:board'}]}, True)
            self.assertEqual(result['classic_profiles'][0]['fqbn'], '')

    def test_rejects_dot_identifiers(self):
        row = _valid_rows([{'id': 1, 'name': 'Board', 'package': '..', 'platform': '.', 'board': 'ok'}])[0]
        self.assertEqual((row['package'], row['platform'], row['board']), ('', '', 'ok'))

    @unittest.skipUnless(os.name == 'nt', 'VisualWorks runs on Windows')
    def test_cache_refreshes_when_image_changes(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / 'flp.exe').touch()
            image = root / 'flp.im'
            image.write_bytes(b'one')
            cache = root / 'cache'
            def export(_args, **kwargs):
                output = Path(kwargs['cwd']) / 'catalog.json'
                output.write_text(json.dumps([{'id': 1, 'name': 'Board', 'package': 'esp32',
                    'platform': 'esp32', 'board': 's3', 'options': []}]), encoding='utf-8')
                return SimpleNamespace(returncode=0)
            with patch('classic_boards.subprocess.run', side_effect=export) as run:
                first, message = load_classic_catalog(root, cache)
                self.assertFalse(message)
                self.assertEqual(load_classic_catalog(root, cache)[0], first)
                self.assertEqual(run.call_count, 1)
                image.write_bytes(b'changed')
                self.assertFalse(load_classic_catalog(root, cache, allow_refresh=False)[0])
                self.assertEqual(load_classic_catalog(root, cache)[0], first)
                self.assertEqual(run.call_count, 2)
                (root / 'flp.exe').write_bytes(b'changed engine')
                self.assertFalse(load_classic_catalog(root, cache, allow_refresh=False)[0])
                self.assertEqual(load_classic_catalog(root, cache)[0], first)
                self.assertEqual(run.call_count, 3)
