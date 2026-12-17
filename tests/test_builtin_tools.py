import hashlib
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'src' / 'editor'))
from builtin_tools import BUNDLED_TOOLS, prepare_builtin_tools


class BuiltinToolsTests(unittest.TestCase):
    def test_ctags12_overlay_is_present_and_matches_archive_binary(self):
        executable = (ROOT / 'packaging/portable/tools/arduino-builtin/tools'
                      / 'ctags/5.8-arduino12/ctags.exe')
        self.assertIn(('ctags', '5.8-arduino12'), BUNDLED_TOOLS)
        self.assertEqual(hashlib.sha256(executable.read_bytes()).hexdigest(),
                         '477fd2f9fd5502b1e558aa3dd0464730885a42d0a763db68facdb3d47b25652b')

    def test_installs_missing_versions_without_overwriting_existing(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            bundle = root / 'tools/arduino-builtin/tools'
            packages = root / 'packages'
            for name, version in BUNDLED_TOOLS:
                source = bundle / name / version / (name + '.exe')
                source.parent.mkdir(parents=True, exist_ok=True)
                source.write_bytes(version.encode())
            existing = packages / 'builtin/tools/ctags/5.8-arduino11/ctags.exe'
            existing.parent.mkdir(parents=True)
            existing.write_bytes(b'existing')
            prepare_builtin_tools(root, packages)
            prepare_builtin_tools(root, packages)
            self.assertEqual(existing.read_bytes(), b'existing')
            installed = packages / 'builtin/tools/ctags/5.8-arduino12/ctags.exe'
            self.assertEqual(installed.read_bytes(), b'5.8-arduino12')
