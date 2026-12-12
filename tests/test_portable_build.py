import hashlib
import importlib.util
import json
import re
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / 'packaging' / 'build_portable.py'
spec = importlib.util.spec_from_file_location('build_portable', SCRIPT)
build_portable_module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(build_portable_module)


class PortableBuildTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name) / 'repo with spaces'
        (self.root / 'src' / 'editor').mkdir(parents=True)
        (self.root / 'resources' / 'config').mkdir(parents=True)
        (self.root / 'packaging' / 'portable').mkdir(parents=True)
        (self.root / 'src' / 'editor' / 'flprog_editor.py').write_text(
            "APP_TITLE = 'FLProg IDE 0.18.1'\n", encoding='utf-8')
        (self.root / 'src' / 'editor' / 'app.py').write_text('print(1)\n', encoding='utf-8')
        (self.root / 'src' / 'editor' / 'README.md').write_text('developer notes\n', encoding='utf-8')
        (self.root / 'src' / 'editor' / 'flprog_editor_legacy.py').write_text('legacy\n', encoding='utf-8')
        (self.root / 'resources' / 'config' / 'default.json').write_text('{}\n', encoding='utf-8')
        (self.root / 'packaging' / 'portable' / 'FLP2-Editor.bat').write_text('@echo off\n', encoding='utf-8')
        (self.root / 'packaging' / 'portable' / 'FOR_SERGEY_RU.txt').write_text(
            'Public integration instructions.\n', encoding='utf-8')
        (self.root / 'src' / 'editor' / 'vendor.pem').write_text('test certificate', encoding='ascii')
        self.base = Path(self.temp.name) / 'base archive.zip'
        self.make_base()
        self.manifest_path = self.root / 'packaging' / 'portable' / 'package-manifest.json'
        self.write_manifest(hashlib.sha256(self.base.read_bytes()).hexdigest().upper())

    def tearDown(self):
        self.temp.cleanup()

    def write_manifest(self, base_hash):
        data = {'version': '0.18.1', 'base_archive_sha256': base_hash,
                'source_manifest': 'SHA256SUMS.txt'}
        self.manifest_path.write_text(json.dumps(data), encoding='utf-8')

    def make_base(self, entries=None):
        default = {
            'FLProgIDE/runtime/python.exe': b'python-runtime',
            'FLProgIDE/runtime/__pycache__/bad.pyc': b'pyc',
            'FLProgIDE/tools/arduino-cli.exe': b'cli',
            'FLProgIDE/security/trust.dat': b'public-pinned-data',
            'FLProgIDE/runtime/old.log': b'old log',
            'FLProgIDE/README.txt': b'not copied',
        }
        with zipfile.ZipFile(self.base, 'w', compression=zipfile.ZIP_DEFLATED) as archive:
            for name, data in (default if entries is None else entries).items():
                archive.writestr(name, data)

    def build(self, name='Версия для Сергея.zip'):
        return build_portable_module.build_portable(self.base, self.root.parent / name, self.root)

    def test_builds_safe_archive_checksums_crc_and_sidecar(self):
        result = self.build()
        archive_path = result['archive']
        self.assertTrue(archive_path.is_file())
        self.assertTrue(result['sha256_file'].is_file())
        self.assertEqual(result['sha256'], hashlib.sha256(archive_path.read_bytes()).hexdigest().upper())
        self.assertEqual(result['sha256_file'].read_text(encoding='utf-8'),
                         '%s  %s\n' % (result['sha256'], archive_path.name))
        with zipfile.ZipFile(archive_path) as archive:
            self.assertIsNone(archive.testzip())
            names = archive.namelist()
            self.assertTrue(all(name.startswith('FLProgIDE/') for name in names))
            self.assertIn('FLProgIDE/runtime/python.exe', names)
            self.assertIn('FLProgIDE/tools/arduino-cli.exe', names)
            self.assertIn('FLProgIDE/security/trust.dat', names)
            self.assertIn('FLProgIDE/resources/config/default.json', names)
            self.assertIn('FLProgIDE/FLP2-Editor.bat', names)
            self.assertIn('FLProgIDE/FOR_SERGEY_RU.txt', names)
            self.assertNotIn('FLProgIDE/runtime/__pycache__/bad.pyc', names)
            self.assertNotIn('FLProgIDE/runtime/old.log', names)
            self.assertNotIn('FLProgIDE/README.txt', names)
            self.assertNotIn('FLProgIDE/src/editor/vendor.pem', names)
            self.assertNotIn('FLProgIDE/src/editor/README.md', names)
            self.assertNotIn('FLProgIDE/src/editor/flprog_editor_legacy.py', names)
            self.assertIn('FLProgIDE/SHA256SUMS.txt', names)
            manifest = archive.read('FLProgIDE/SHA256SUMS.txt').decode('utf-8')
            for line in manifest.splitlines():
                self.assertRegex(line, r'^[0-9A-F]{64}  [^\\]+$')
                digest, name = line.split('  ', 1)
                self.assertFalse(name.startswith(('runtime/', 'tools/', 'security/')))
                self.assertEqual(hashlib.sha256(archive.read('FLProgIDE/' + name)).hexdigest().upper(), digest)
            checksummed = set(line.split('  ', 1)[1] for line in manifest.splitlines())
            self.assertEqual(checksummed, {name[len('FLProgIDE/'):] for name in names
                                           if name.startswith('FLProgIDE/') and
                                           not name.startswith(('FLProgIDE/runtime/', 'FLProgIDE/tools/',
                                                                'FLProgIDE/security/')) and
                                           name != 'FLProgIDE/SHA256SUMS.txt'})

    def test_build_is_deterministic_and_never_overwrites_existing_output(self):
        first = self.build('first.zip')
        second = self.build('second.zip')
        self.assertEqual(first['archive'].read_bytes(), second['archive'].read_bytes())
        occupied = self.root.parent / 'occupied.zip'
        occupied.write_bytes(b'keep')
        with self.assertRaises(FileExistsError):
            self.build('occupied.zip')
        self.assertEqual(occupied.read_bytes(), b'keep')

    def test_bad_base_hash_is_rejected_before_output_creation(self):
        self.write_manifest('0' * 64)
        output = self.root.parent / 'must-not-exist.zip'
        with self.assertRaisesRegex(build_portable_module.PackageError, 'SHA-256 mismatch'):
            build_portable_module.build_portable(self.base, output, self.root)
        self.assertFalse(output.exists())

    def test_archive_path_traversal_and_private_projects_are_rejected(self):
        for malicious, expected in (
                ({'FLProgIDE/runtime/../../escape.txt': b'x',
                  'FLProgIDE/tools/cli': b'x', 'FLProgIDE/security/data': b'x'}, 'traversal'),
                ({'FLProgIDE/runtime/projects/private.ino': b'x',
                  'FLProgIDE/tools/cli': b'x', 'FLProgIDE/security/data': b'x'}, 'private')):
            self.make_base(malicious)
            self.write_manifest(hashlib.sha256(self.base.read_bytes()).hexdigest().upper())
            output = self.root.parent / ('bad-%s.zip' % expected)
            with self.assertRaises(build_portable_module.PackageError):
                build_portable_module.build_portable(self.base, output, self.root)
            self.assertFalse(output.exists())

    def test_version_must_match_editor_title_and_manifest(self):
        (self.root / 'src' / 'editor' / 'flprog_editor.py').write_text(
            "APP_TITLE = 'FLProg IDE 0.18.0'\n", encoding='utf-8')
        with self.assertRaisesRegex(build_portable_module.PackageError, 'does not match'):
            self.build('wrong-version.zip')

    def test_checksum_member_collision_is_case_insensitive_with_or_without_prefix(self):
        for filename in ('SHA256SUMS.txt', 'sha256sums.TXT'):
            path = self.root / 'packaging' / 'portable' / filename
            path.write_text('conflicting file', encoding='utf-8')
            try:
                with self.assertRaisesRegex(build_portable_module.PackageError, 'may not supply'):
                    self.build('collision.zip')
            finally:
                path.unlink()
        for name in ('sha256sums.txt', 'FLProgIDE/SHA256SUMS.TXT'):
            with self.assertRaisesRegex(build_portable_module.PackageError, 'may not supply'):
                build_portable_module._validate_checksum_member_names({name: None})


if __name__ == '__main__':
    unittest.main()
