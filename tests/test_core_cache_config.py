import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src/editor'))
from core_cache_config import prepare_core_cache_config


class CoreCacheConfigTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.config = self.root / 'cli.json'
        self.config.write_text(json.dumps({'directories': {'data': 'portable'},
            'build_cache': {'path': str(self.root / 'compiler'),
                            'extra_paths': ['shared'], 'compilations_before_purge': 10}}), encoding='utf-8')
        self.command = ['cli', '--config-file', str(self.config), 'compile', '--fqbn', 'esp32:esp32:esp32', 'a.ino']

    def prepare(self, properties):
        command = self.command[:-1] + properties + self.command[-1:]
        return prepare_core_cache_config(command, self.root / 'profiles')

    def test_no_properties_preserves_default(self):
        self.assertEqual(self.prepare([]), self.command)
        self.assertFalse((self.root / 'profiles').exists())

    def test_stable_isolation_and_no_shared_fallback(self):
        first = self.prepare(['--build-property', 'build.extra_flags=-DA'])
        second = self.prepare(['--build-property', 'build.extra_flags=-DB'])
        repeat = self.prepare(['--build-property', 'build.extra_flags=-DA'])
        self.assertEqual(first[2], repeat[2])
        self.assertNotEqual(first[2], second[2])
        config = json.loads(Path(first[2]).read_text(encoding='utf-8'))
        cache = config['build_cache']
        self.assertNotIn('extra_paths', cache)
        self.assertEqual(cache['compilations_before_purge'], 0)
        self.assertEqual(Path(cache['path']).parent, self.root / 'compiler/variants')
        self.assertEqual(config['directories']['data'], 'portable')
        self.assertIn('extra_paths', json.loads(self.config.read_text())['build_cache'])

    def test_property_order_and_platform_config_change_identity(self):
        a = ['--build-property', 'x=1', '--build-property', 'x=2']
        b = ['--build-property', 'x=2', '--build-property', 'x=1']
        first = self.prepare(a)
        self.assertNotEqual(first[2], self.prepare(b)[2])
        data = json.loads(self.config.read_text())
        data['directories']['data'] = 'another-platform'
        self.config.write_text(json.dumps(data), encoding='utf-8')
        self.assertNotEqual(first[2], self.prepare(a)[2])

    def test_missing_configuration_fails_closed(self):
        self.config.unlink()
        with self.assertRaises(ValueError):
            self.prepare(['--build-property', 'x=1'])


if __name__ == '__main__':
    unittest.main()
