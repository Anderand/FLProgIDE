"""Retention-limit tests for cache pruning, using only temporary cache trees."""
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path

EDITOR_SRC = Path(__file__).resolve().parents[1] / "src" / "editor"
if str(EDITOR_SRC) not in sys.path:
    sys.path.insert(0, str(EDITOR_SRC))

from cache_maintenance import prune_cache


class CacheMaintenancePruneLimitTests(unittest.TestCase):
    def make_profiles(self, root):
        profile_root = root / "build" / "shared-inputs"
        profile_root.mkdir(parents=True)
        names = []
        now = time.time()
        for index in range(4):
            folder = profile_root / ("profile-%d" % index)
            folder.mkdir()
            with (folder / "payload.bin").open("wb") as stream:
                stream.truncate(20 * 1024 * 1024)
            os.utime(folder, (now - (4 - index), now - (4 - index)))
            names.append(folder)
        return names

    def test_custom_limit_prunes_oldest_and_preserves_three_newest(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            profiles = self.make_profiles(root)
            result = prune_cache(root, profile_limit_mib=64)
            self.assertTrue(result["ok"])
            self.assertFalse(profiles[0].exists())
            self.assertTrue(all(path.exists() for path in profiles[1:]))

    def test_invalid_limit_uses_safe_default(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            profiles = self.make_profiles(root)
            result = prune_cache(root, profile_limit_mib=63)
            self.assertTrue(result["ok"])
            self.assertTrue(all(path.exists() for path in profiles))
            self.assertEqual(result["bytes_removed"], 0)

    def test_boolean_limit_is_not_accepted_as_integer(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            profiles = self.make_profiles(root)
            prune_cache(root, profile_limit_mib=True)
            self.assertTrue(all(path.exists() for path in profiles))


if __name__ == "__main__":
    unittest.main()
