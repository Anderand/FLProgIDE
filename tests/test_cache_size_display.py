import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src' / 'editor'))
from flprog_editor import _cache_size_values


class CacheSizeDisplayTests(unittest.TestCase):
    def test_total_includes_built_firmware(self):
        sizes = _cache_size_values({'caches': {
            'shared_inputs': {'bytes': 10}, 'compiler': {'bytes': 20},
            'exact_artifacts': {'bytes': 30},
        }})
        self.assertEqual(sizes['exact_artifacts'], 30)
        self.assertEqual(sum(sizes.values()), 60)

    def test_missing_categories_are_zero(self):
        self.assertEqual(sum(_cache_size_values({}).values()), 0)
