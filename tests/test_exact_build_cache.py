import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src' / 'editor'))
from exact_build_cache import ExactBuildCache, build_input_key


class ExactBuildCacheTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.project = self.root / 'Sketch'
        self.project.mkdir()
        self.source = self.project / 'Sketch.ino'
        self.source.write_text('#include <nested/header.h>\n#pragma once\nvoid setup() {}\n', encoding='utf-8')
        self.cli = self.root / 'cli.exe'
        self.cli.write_bytes(b'cli')
        self.config = self.root / 'config.json'
        self.config.write_text('{}', encoding='utf-8')
        self.data = self.root / 'data'
        self.user = self.root / 'user'
        self.platform = self.data / 'packages/vendor/hardware/arch/1.0'
        self.platform.mkdir(parents=True)
        (self.platform / 'boards.txt').write_text('board.name=Board', encoding='utf-8')
        (self.platform / 'platform.txt').write_text('name=Platform', encoding='utf-8')
        self.user.mkdir()
        self.collection = self.root / 'libraries'
        self.collection.mkdir()
        self.header = self.collection / 'header.h'
        self.header.write_bytes(b'123')
        self.settings = {'directories': {'data': str(self.data), 'user': str(self.user)}}
        self.command = [str(self.cli), 'compile', '--config-file', str(self.config),
                        '--fqbn', 'vendor:arch:board', '--jobs', '4', '--libraries',
                        str(self.collection), str(self.project)]

    def key(self):
        return build_input_key(self.command, self.project, config_data=self.settings)

    def test_source_platform_config_and_library_changes(self):
        first = self.key()
        self.assertIsNotNone(first)
        self.assertEqual(first, self.key())
        old = self.source.stat()
        self.source.write_text('#include <nested/header.h>\n#pragma once\nvoid setup() {1;}\n', encoding='utf-8')
        os.utime(self.source, ns=(old.st_atime_ns, old.st_mtime_ns))
        second = self.key()
        self.assertNotEqual(first, second)
        (self.platform / 'boards.txt').write_text('board.name=Changed', encoding='utf-8')
        third = self.key()
        self.assertNotEqual(second, third)
        self.config.write_text('{"changed":true}', encoding='utf-8')
        fourth = self.key()
        self.assertNotEqual(third, fourth)
        self.header.write_bytes(b'longer')
        self.assertNotEqual(fourth, self.key())

    def test_unsupported_includes_and_options(self):
        for source in ('#include "../outside.h"', '#include SOME_HEADER',
                       '#include "C:/outside.h"', 'int x = __TIME__;'):
            self.source.write_text(source, encoding='utf-8')
            self.assertIsNone(self.key(), source)
        self.source.write_text('#include <freertos/FreeRTOS.h>\n#pragma once\n', encoding='utf-8')
        self.assertIsNotNone(self.key())
        self.command[-1:-1] = ['--profile', 'external']
        self.assertIsNone(self.key())

    def test_flprog_optional_hook(self):
        self.source.write_text('#ifdef RT_HW_SPECIAL_INCLUDE\n#include RT_HW_SPECIAL_INCLUDE\n#endif\n',
                               encoding='utf-8')
        self.assertIsNotNone(self.key())
        self.source.write_text('#define RT_HW_SPECIAL_INCLUDE "external.h"\n'
                               '#ifdef RT_HW_SPECIAL_INCLUDE\n#include RT_HW_SPECIAL_INCLUDE\n#endif\n',
                               encoding='utf-8')
        self.assertIsNone(self.key())

    def test_store_restore_and_corruption(self):
        cache = ExactBuildCache(self.root / 'cache', self.key())
        output = self.root / 'output'
        output.mkdir()
        (output / 'firmware.bin').write_bytes(b'firmware')
        self.assertTrue(cache.store(output))
        destination = self.root / 'destination'
        destination.mkdir()
        self.assertTrue(cache.restore(destination))
        self.assertEqual((destination / 'firmware.bin').read_bytes(), b'firmware')
        (destination / 'firmware.bin').unlink()
        (cache.entry / 'payload/firmware.bin').write_bytes(b'corrupt')
        self.assertFalse(cache.restore(destination))
        self.assertEqual(list(destination.iterdir()), [])

    def test_nonempty_destination_is_untouched(self):
        cache = ExactBuildCache(self.root / 'cache', self.key())
        destination = self.root / 'destination'
        destination.mkdir()
        (destination / 'existing').write_bytes(b'keep')
        self.assertFalse(cache.restore(destination))
        self.assertEqual((destination / 'existing').read_bytes(), b'keep')

    def test_explicit_library_is_content_hashed_and_checked(self):
        self.command[-3] = '--library'
        first = self.key()
        old = self.header.stat()
        self.header.write_bytes(b'456')
        os.utime(self.header, ns=(old.st_atime_ns, old.st_mtime_ns))
        self.assertNotEqual(first, self.key())
        self.header.write_text('#include "../outside.h"', encoding='utf-8')
        self.assertIsNone(self.key())

    def test_prune_only_owned_entries(self):
        output = self.root / 'output'
        output.mkdir()
        (output / 'firmware.bin').write_bytes(b'firmware')
        root = self.root / 'cache'
        unrelated = root / 'unrelated'
        unrelated.mkdir(parents=True)
        first = ExactBuildCache(root, 'a' * 64)
        second = ExactBuildCache(root, 'b' * 64)
        first.MAX_ENTRIES = second.MAX_ENTRIES = 1
        self.assertTrue(first.store(output))
        self.assertTrue(second.store(output))
        self.assertFalse(first.entry.exists())
        self.assertTrue(second.entry.exists())
        self.assertTrue(unrelated.exists())


if __name__ == '__main__':
    unittest.main()
