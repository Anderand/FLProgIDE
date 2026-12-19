"""Exercise portable startup through cmd.exe using an isolated fake installation."""
import os
import shutil
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

PORTABLE = Path(__file__).resolve().parents[1] / 'packaging' / 'portable'


@unittest.skipUnless(os.name == 'nt', 'Windows batch launchers require Windows')
class StartupIntegrityTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tools = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.tools.cleanup)
        folder = Path(cls.tools.name)
        source = folder / 'stub.cs'
        source.write_text('using System; using System.IO; class Stub { static void Main() {'
                          'File.WriteAllText(Environment.GetEnvironmentVariable("STUB_MARKER"), "launched"); } }',
                          encoding='utf-8')
        cls.stub = folder / 'stub.exe'
        env = dict(os.environ, STUB_SOURCE=str(source), STUB_EXE=str(cls.stub))
        subprocess.run(['powershell.exe', '-NoProfile', '-NonInteractive', '-Command',
                        'Add-Type -Path $env:STUB_SOURCE -OutputAssembly $env:STUB_EXE -OutputType ConsoleApplication'],
                       env=env, check=True, capture_output=True, timeout=30)

    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix='FLProg test ')
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        for name in ('FLP2-Editor.bat', 'FLP2.bat', 'start.bat', 'check-startup.ps1'):
            shutil.copy2(PORTABLE / name, self.root / name)
        (self.root / 'runtime').mkdir()
        for name in ('python.exe', 'pythonw.exe'):
            shutil.copy2(self.stub, self.root / 'runtime' / name)
        editor = self.root / 'src' / 'editor'
        editor.mkdir(parents=True)
        for name in ('launcher.py', 'flprog_bridge.py', 'flprog_editor.py'):
            (editor / name).write_text('# stub', encoding='utf-8')
        self.extra = editor / 'dependency.py'
        self.extra.write_text('# stub', encoding='utf-8')
        files = ['runtime/python.exe', 'runtime/pythonw.exe', 'src/editor/launcher.py',
                 'src/editor/flprog_bridge.py', 'src/editor/flprog_editor.py', 'src/editor/dependency.py']
        self.manifest = self.root / 'SHA256SUMS.txt'
        self.manifest.write_text(''.join('0' * 64 + '  ' + name + '\n' for name in files), encoding='utf-8')
        self.marker = self.root / 'launched.txt'

    def launch(self, name='FLP2-Editor.bat'):
        return subprocess.run(['cmd.exe', '/d', '/c', 'call ' + name], cwd=self.root,
                              env=dict(os.environ, STUB_MARKER=str(self.marker)), input='\n',
                              text=True, capture_output=True, timeout=30)

    def check(self):
        return subprocess.run(['powershell.exe', '-NoProfile', '-NonInteractive', '-ExecutionPolicy', 'Bypass',
                               '-File', str(self.root / 'check-startup.ps1'), '-Root', str(self.root), '-NoDialog'],
                              text=True, capture_output=True, timeout=30)

    def test_missing_runtime_blocks_check(self):
        (self.root / 'runtime' / 'python.exe').unlink()
        result = self.check()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('python.exe', result.stdout)

    def test_missing_inventory_file_blocks_launch(self):
        self.extra.unlink()
        result = self.check()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('dependency.py', result.stdout)
        self.assertFalse(self.marker.exists())

    def test_missing_manifest_blocks_launch(self):
        self.manifest.unlink()
        self.assertNotEqual(self.check().returncode, 0)
        self.assertFalse(self.marker.exists())

    def test_complete_install_launches_stub(self):
        result = self.launch()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        deadline = time.monotonic() + 10
        while not self.marker.exists() and time.monotonic() < deadline:
            time.sleep(.05)
        self.assertTrue(self.marker.exists())

    def test_all_entries_check_before_python(self):
        for name in ('FLP2-Editor.bat', 'FLP2.bat', 'start.bat'):
            script = (self.root / name).read_text(encoding='utf-8').lower()
            with self.subTest(name=name):
                self.assertLess(script.index('check-startup.ps1'), script.index('runtime\\python'))
