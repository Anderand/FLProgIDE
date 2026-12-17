import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src' / 'editor'))
from classic_boards import resolve_classic_root


class ClassicRootTests(unittest.TestCase):
    def test_embedded_installation_takes_precedence(self):
        with tempfile.TemporaryDirectory() as temp:
            classic = Path(temp) / 'Classic'
            ide = classic / 'bin' / 'FLProgIDE'
            ide.mkdir(parents=True)
            (classic / 'flp.exe').touch()
            (classic / 'flp.im').touch()
            self.assertEqual(resolve_classic_root(ide, 'other-installation'), str(classic.resolve()))

    def test_standalone_uses_configured_root(self):
        with tempfile.TemporaryDirectory() as temp:
            ide = Path(temp) / 'FLProgIDE'
            ide.mkdir()
            self.assertEqual(resolve_classic_root(ide, 'configured'), 'configured')
            self.assertIsNone(resolve_classic_root(ide))

    def test_incomplete_installation_uses_configured_root(self):
        with tempfile.TemporaryDirectory() as temp:
            classic = Path(temp)
            ide = classic / 'bin' / 'FLProgIDE'
            ide.mkdir(parents=True)
            (classic / 'flp.im').touch()
            self.assertEqual(resolve_classic_root(ide, 'configured'), 'configured')


if __name__ == '__main__':
    unittest.main()
