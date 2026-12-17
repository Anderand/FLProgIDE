"""Total cache soft quota only removes recognized, disposable compiler objects."""
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src' / 'editor'))
import cache_maintenance


class TotalCacheLimitTests(unittest.TestCase):
    def object(self, root, category, number, now):
        path = Path(root) / 'cache' / 'compiler' / category / ('%032x' % number)
        path.mkdir(parents=True)
        payload = path / 'object.bin'
        with payload.open('wb') as stream:
            stream.truncate(10 * 1024 * 1024)
        stamp = now - number
        os.utime(payload, (stamp, stamp))
        os.utime(path, (stamp, stamp))
        return path

    def make_objects(self, root):
        now = time.time()
        sketches = [self.object(root, 'sketches', index + 1, now) for index in range(4)]
        cores = [self.object(root, 'cores', index + 11, now) for index in range(4)]
        unknown = Path(root) / 'cache' / 'compiler' / 'sketches' / 'not-a-hash'
        unknown.mkdir(parents=True)
        with (unknown / 'keep.bin').open('wb') as stream:
            stream.truncate(20 * 1024 * 1024)
        return sketches, cores, unknown

    def test_total_limit_prunes_sketches_but_preserves_all_cores(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            sketches, cores, unknown = self.make_objects(root)
            with patch.object(cache_maintenance, '_arduino_cli_running', return_value=False), \
                    patch.object(cache_maintenance, '_active_builds', return_value=[]), \
                    patch.object(cache_maintenance, '_profile_locked', return_value=False):
                result = cache_maintenance.prune_cache(root, profile_limit_mib=1024,
                                                       total_cache_limit_mib=80)
            self.assertTrue(result['ok'])
            removed = result['details']['total_cache']['removed']
            self.assertEqual([Path(item['path']).parent.name for item in removed], ['sketches'])
            self.assertFalse(sketches[-1].exists())
            self.assertTrue(all(path.exists() for path in sketches[:-1]))
            self.assertTrue(all(path.exists() for path in cores))
            self.assertTrue((unknown / 'keep.bin').exists())
            details = result['details']['total_cache']
            self.assertEqual(details['bytes_after'], 90 * 1024 * 1024)
            self.assertTrue(any(item['reason'] == 'soft_limit_unmet' for item in details['skipped']))

    def test_explicit_clear_removes_cores(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            sketches, cores, _unknown = self.make_objects(root)
            with patch.object(cache_maintenance, '_arduino_cli_running', return_value=False), \
                    patch.object(cache_maintenance, '_active_builds', return_value=[]):
                result = cache_maintenance.clear_caches(root)
            self.assertTrue(result['ok'])
            self.assertTrue(all(not path.exists() for path in sketches + cores))

    def test_variant_sketches_are_pruned_but_variant_cores_are_retained(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            sketches, cores, _unknown = self.make_objects(root)
            variant_root = root / 'cache/compiler/variants' / ('a' * 64)
            variant_sketches = []
            for index in range(4):
                source = self.object(root / 'variant-staging', 'sketches', index + 21, time.time())
                target = variant_root / 'sketches' / source.name
                target.parent.mkdir(parents=True, exist_ok=True)
                source.rename(target)
                variant_sketches.append(target)
            source = self.object(root / 'variant-staging', 'cores', 31, time.time())
            variant_core = variant_root / 'cores' / source.name
            variant_core.parent.mkdir(parents=True)
            source.rename(variant_core)
            with patch.object(cache_maintenance, '_arduino_cli_running', return_value=False), \
                    patch.object(cache_maintenance, '_active_builds', return_value=[]), \
                    patch.object(cache_maintenance, '_profile_locked', return_value=False):
                result = cache_maintenance.prune_cache(root, total_cache_limit_mib=64)
            self.assertTrue(result['ok'])
            self.assertTrue(variant_core.exists())
            self.assertTrue(all(path.exists() for path in cores))
            self.assertTrue(any(not path.exists() for path in variant_sketches))
            self.assertTrue(any(not path.exists() for path in sketches))

    def test_zero_and_invalid_limits_do_not_enable_compiler_pruning(self):
        for limit in (0, 63, True):
            with self.subTest(limit=limit), tempfile.TemporaryDirectory() as folder:
                root = Path(folder)
                sketches, cores, _unknown = self.make_objects(root)
                with patch.object(cache_maintenance, '_arduino_cli_running',
                                  side_effect=AssertionError('disabled limit must not inspect CLI')):
                    result = cache_maintenance.prune_cache(root, total_cache_limit_mib=limit)
                self.assertTrue(all(path.exists() for path in sketches + cores))
                self.assertNotIn('total_cache', result['details'])

    def test_under_limit_skips_object_enumeration_and_reports_measured_size(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            compiler = root / 'cache' / 'compiler'
            compiler.mkdir(parents=True)
            (compiler / 'unrecognized.bin').write_bytes(b'abc')
            with patch.object(cache_maintenance, '_arduino_cli_running', return_value=False), \
                    patch.object(cache_maintenance, '_active_builds', return_value=[]), \
                    patch.object(cache_maintenance, '_compiler_objects',
                                 side_effect=AssertionError('under-limit cache must not enumerate objects')):
                result = cache_maintenance.prune_cache(root, total_cache_limit_mib=64)
            details = result['details']['total_cache']
            self.assertEqual(details['bytes_before'], 3)
            self.assertEqual(details['bytes_after'], 3)
            self.assertEqual(details['bytes_removed'], 0)

    def test_core_category_is_not_enumerated_after_sketch_cleanup_meets_limit(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            sketches, cores, _unknown = self.make_objects(root)
            original = cache_maintenance._compiler_objects
            called = []

            def record_objects(storage, compiler, category):
                called.append(category)
                return original(storage, compiler, category)

            with patch.object(cache_maintenance, '_arduino_cli_running', return_value=False), \
                    patch.object(cache_maintenance, '_active_builds', return_value=[]), \
                    patch.object(cache_maintenance, '_profile_locked', return_value=False), \
                    patch.object(cache_maintenance, '_compiler_objects',
                                 side_effect=record_objects):
                result = cache_maintenance.prune_cache(root, total_cache_limit_mib=90)
            details = result['details']['total_cache']
            self.assertEqual(called, ['sketches'])
            self.assertFalse(sketches[-1].exists())
            self.assertTrue(all(path.exists() for path in cores))
            self.assertEqual(details['bytes_after'], 90 * 1024 * 1024)

    def test_active_build_cli_and_locked_profiles_gate_global_pruning(self):
        for gate in ('active', 'cli', 'profile'):
            with self.subTest(gate=gate), tempfile.TemporaryDirectory() as folder:
                root = Path(folder)
                sketches, cores, _unknown = self.make_objects(root)
                active_patch = patch.object(cache_maintenance, '_active_builds',
                    return_value=['active'] if gate == 'active' else [])
                cli_patch = patch.object(cache_maintenance, '_arduino_cli_running',
                    return_value=gate == 'cli')
                lock_patch = patch.object(cache_maintenance, '_profile_locked',
                    return_value=gate == 'profile')
                with active_patch, cli_patch, lock_patch:
                    result = cache_maintenance.prune_cache(root, total_cache_limit_mib=64)
                self.assertTrue(all(path.exists() for path in sketches + cores))
                if gate == 'active':
                    self.assertFalse(result['details'])
                    self.assertTrue(any(item['reason'] == 'active_build' for item in result['skipped']))
                else:
                    self.assertEqual(result['details']['total_cache']['bytes_removed'], 0)
                    self.assertTrue(result['details']['total_cache']['skipped'])


if __name__ == '__main__':
    unittest.main()
