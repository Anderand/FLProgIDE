"""Shared compiler workspace synchronization regressions on temporary trees."""
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src' / 'editor'))
import shared_build_cache
from shared_build_cache import SharedBuildWorkspace, regular_files


class SharedWorkspaceSyncTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.project = self.root / 'Project'
        self.project.mkdir()
        (self.project / 'Project.ino').write_text('void setup() {}\n', encoding='utf-8')

    def workspace(self, label='profile'):
        return SharedBuildWorkspace(self.root / 'app-data' / 'build' / 'shared-inputs',
                                    {'profile': label})

    def test_excludes_only_project_root_build_and_includes_library_build_sources(self):
        root_build = self.project / 'build'
        root_build.mkdir()
        (root_build / 'generated.bin').write_bytes(b'project output')
        library = self.project / 'libraries' / 'Local'
        (library / 'build').mkdir(parents=True)
        (library / 'build' / 'generated.cpp').write_bytes(b'library build source')
        (library / 'src').mkdir()
        (library / 'src' / 'local.h').write_bytes(b'#pragma once\n')

        files = regular_files(self.project, exclude_build=True)
        self.assertNotIn('build/generated.bin', files)
        self.assertIn('libraries/Local/build/generated.cpp', files)
        self.assertIn('libraries/Local/src/local.h', files)

        workspace = self.workspace('root-build-exclusion')
        with workspace:
            result = workspace.sync(self.project)
            self.assertEqual(result['changed'], 3)
            self.assertFalse((workspace.sketch / 'build' / 'generated.bin').exists())
            self.assertEqual((workspace.sketch / 'libraries/Local/build/generated.cpp').read_bytes(),
                             b'library build source')

    def test_root_compiler_build_is_neither_walked_nor_cleaned(self):
        workspace = self.workspace('preserve-private-build')
        with workspace:
            workspace.sync(self.project)
            compiler_build = workspace.sketch / 'build'
            empty_cache = compiler_build / 'compiler' / 'empty'
            empty_cache.mkdir(parents=True)
            expected_files = []
            for index in range(25):
                shard = compiler_build / 'compiler' / ('shard-%02d' % index)
                shard.mkdir()
                file = shard / 'object.bin'
                file.write_bytes(('object-%02d' % index).encode('ascii'))
                expected_files.append((file, file.read_bytes()))
            expected_dirs = [compiler_build, empty_cache]
            walked = []
            original_walk = os.walk

            def recording_walk(path, *args, **kwargs):
                for current, directories, files in original_walk(path, *args, **kwargs):
                    walked.append(Path(current).resolve())
                    yield current, directories, files

            with patch.object(shared_build_cache.os, 'walk', side_effect=recording_walk):
                workspace.sync(self.project)
            for path, data in expected_files:
                self.assertEqual(path.read_bytes(), data)
            self.assertTrue(all(path.is_dir() for path in expected_dirs))
            self.assertFalse(any(compiler_build.resolve() == path or
                                 compiler_build.resolve() in path.parents for path in walked))

    def test_content_change_with_same_length_and_mtime_is_copied_but_unchanged_mtime_is_kept(self):
        source = self.project / 'same.txt'
        source.write_bytes(b'AAAA')
        fixed_ns = 1_700_000_000_123_456_700
        os.utime(str(source), ns=(fixed_ns, fixed_ns))
        workspace = self.workspace('exact-content-check')
        with workspace:
            workspace.sync(self.project)
            target = workspace.sketch / 'same.txt'
            first_target_mtime = target.stat().st_mtime_ns
            unchanged = workspace.sync(self.project)
            self.assertEqual(unchanged['unchanged'], 2)
            self.assertEqual(target.stat().st_mtime_ns, first_target_mtime)

            source.write_bytes(b'BBBB')
            os.utime(str(source), ns=(fixed_ns, fixed_ns))
            changed = workspace.sync(self.project)
            self.assertEqual(changed['changed'], 1)
            self.assertEqual(target.read_bytes(), b'BBBB')

    def test_file_and_directory_links_are_rejected_without_touching_target(self):
        outside_file = self.root / 'outside.txt'
        outside_file.write_bytes(b'keep')
        outside_dir = self.root / 'outside-dir'
        outside_dir.mkdir()
        try:
            (self.project / 'linked-file.txt').symlink_to(outside_file)
            (self.project / 'linked-dir').symlink_to(outside_dir, target_is_directory=True)
        except (OSError, NotImplementedError) as exc:
            self.skipTest('Symlink creation is unavailable: %s' % exc)
        with self.assertRaisesRegex(ValueError, 'Ссылка'):
            regular_files(self.project, exclude_build=True)
        self.assertEqual(outside_file.read_bytes(), b'keep')


if __name__ == '__main__':
    unittest.main()
