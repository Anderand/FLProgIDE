import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src' / 'editor'))
import cache_maintenance as maintenance


class ExactMaintenanceTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.exact = self.root / 'build' / 'exact-artifacts'
        self.exact.mkdir(parents=True)

    def entry(self, key, stamp):
        path = self.exact / (key * 64)
        payload = path / 'payload'
        payload.mkdir(parents=True)
        (payload / 'firmware.bin').write_bytes(b'firmware')
        manifest = path / 'manifest.json'
        manifest.write_text(json.dumps({'firmware.bin': [8, 'a' * 64]}), encoding='utf-8')
        os.utime(manifest, (stamp, stamp))
        return path

    def test_inspection_and_clear(self):
        entry = self.entry('a', time.time())
        report = maintenance.inspect_cache(self.root)
        self.assertGreater(report['caches']['exact_artifacts']['bytes'], 0)
        with patch.object(maintenance, '_arduino_cli_running', return_value=False), \
                patch.object(maintenance, '_active_builds', return_value=[]):
            result = maintenance.clear_caches(self.root)
        self.assertTrue(result['ok'])
        self.assertFalse(entry.exists())

    def test_active_build_prevents_clear_and_prune(self):
        entry = self.entry('a', time.time() - maintenance.PROFILE_MAX_AGE_SECONDS - 1)
        with patch.object(maintenance, '_active_builds', return_value=['busy']):
            self.assertFalse(maintenance.clear_caches(self.root)['ok'])
            self.assertTrue(maintenance.prune_cache(self.root)['skipped'])
        self.assertTrue(entry.exists())

    def test_prunes_only_recognized_entries(self):
        now = time.time()
        old = self.entry('a', now - maintenance.PROFILE_MAX_AGE_SECONDS - 1)
        recent = self.entry('b', now)
        unknown = self.exact / ('c' * 64)
        unknown.mkdir()
        (unknown / 'user-file').write_bytes(b'keep')
        result = maintenance.prune_cache(self.root, now=now)
        self.assertTrue(result['ok'])
        self.assertFalse(old.exists())
        self.assertTrue(recent.exists())
        self.assertTrue(unknown.exists())


if __name__ == '__main__':
    unittest.main()
