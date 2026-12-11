"""Regression tests for the shipped settings store; use only temporary profiles."""
import copy
import json
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src' / 'editor'))
import settings_store as store
import deployment


def write_changes(path, key):
    state = store.load_settings(path)
    baseline = copy.deepcopy(state)
    path.with_name(key + '.ready').touch()
    deadline = time.monotonic() + 15
    while not path.with_name('run').exists():
        if time.monotonic() >= deadline:
            raise TimeoutError('Parent did not release concurrent writers')
        time.sleep(0.01)
    state['profiles'][key] = key
    store.save_settings(path, state, baseline)


class StorageTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix='0100_FLProg_Settings_Test_')
        self.addCleanup(temporary.cleanup)
        self.path = Path(temporary.name) / 'settings.json'
        self.backup = self.path.with_suffix('.json.bak')

    def test_seed_and_recover_exact_corrupt_file(self):
        data = {'jobs': 7}
        store.load_settings(self.path, data, seed=True)
        self.assertEqual(self.path.read_bytes(), self.backup.read_bytes())
        corrupt = self.path.read_bytes() + b'unexpected tail'
        self.path.write_bytes(corrupt)
        self.assertEqual(store.load_settings(self.path, on_recovery=lambda _: None), data)
        self.assertEqual(self.path.read_bytes(), self.backup.read_bytes())
        quarantined = self.path.parent.glob('settings.json.corrupt.*')
        self.assertEqual([p.read_bytes() for p in quarantined], [corrupt])

    def test_stale_window_snapshots(self):
        baseline = {'jobs': 0, 'auto_build': False, 'profiles': {'old': 1}}
        store.save_settings(self.path, baseline)
        window_a = copy.deepcopy(baseline)
        window_b = copy.deepcopy(baseline)
        window_a['jobs'] = 7
        window_a['profiles']['added'] = 2
        store.save_settings(self.path, window_a, baseline)
        window_b['auto_build'] = True
        del window_b['profiles']['old']
        store.save_settings(self.path, window_b, baseline)
        self.assertEqual(
            store.load_settings(self.path),
            {'jobs': 7, 'auto_build': True, 'profiles': {'added': 2}},
        )

    def test_concurrent_processes(self):
        store.save_settings(self.path, {'profiles': {}})
        writers = [
            subprocess.Popen([sys.executable, '-B', __file__, '--writer', str(self.path), key])
            for key in ('A', 'B')
        ]
        try:
            deadline = time.monotonic() + 15
            while not all(self.path.with_name(key + '.ready').exists() for key in ('A', 'B')):
                self.assertLess(time.monotonic(), deadline, 'Writers did not reach baseline')
                time.sleep(0.01)
            self.path.with_name('run').touch()
            for writer in writers:
                self.assertEqual(writer.wait(timeout=15), 0)
            self.assertEqual(store.load_settings(self.path), {'profiles': {'A': 'A', 'B': 'B'}})
            self.assertEqual(self.path.read_bytes(), self.backup.read_bytes())
        finally:
            for writer in writers:
                if writer.poll() is None:
                    writer.kill()
                    writer.wait()

    def test_failed_replace_preserves_primary(self):
        baseline = {'jobs': 0}
        store.save_settings(self.path, baseline)
        original = self.path.read_bytes()
        replace = store.os.replace

        def fail_primary(source, target):
            if Path(target) == self.path:
                raise OSError('injected primary replacement failure')
            return replace(source, target)

        with patch.object(store.os, 'replace', fail_primary):
            with self.assertRaises(OSError):
                store.save_settings(self.path, {'jobs': 7}, baseline)
        self.assertEqual(self.path.read_bytes(), original)
        self.assertEqual(json.loads(self.backup.read_bytes()), baseline)
        self.assertEqual(list(self.path.parent.glob('*.tmp')), [])

    def test_user_settings_seed_in_isolated_appdata(self):
        with tempfile.TemporaryDirectory(prefix='0100_FLProg_Settings_APPDATA_') as directory:
            appdata = Path(directory) / 'APPDATA'
            installed = Path(directory) / 'installation'
            (installed / 'config').mkdir(parents=True)
            (installed / 'config' / 'settings.json').write_text(
                json.dumps({'jobs': 3, 'auto_build': False}), encoding='utf-8')
            with patch.dict('os.environ', {'APPDATA': str(appdata)}):
                loaded = deployment.load_user_settings(installed)
                target = appdata / 'flprog' / 'ide' / 'config' / 'settings.json'
                backup = target.with_name(target.name + '.bak')
                self.assertEqual(loaded, {'jobs': 3, 'auto_build': False})
                self.assertEqual(target.read_bytes(), backup.read_bytes())


if __name__ == '__main__':
    if len(sys.argv) > 1 and sys.argv[1] == '--writer':
        write_changes(Path(sys.argv[2]), sys.argv[3])
    else:
        unittest.main(verbosity=2)
