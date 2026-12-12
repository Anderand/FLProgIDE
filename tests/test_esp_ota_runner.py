import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src' / 'editor'))

import build_service
import port_service
from build_service import BuildService


PASSWORD = 'Секрет! \"; & $(echo nope) | 你好'


class EspOtaRunnerTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.platform = self.root / 'portable' / 'packages' / 'esp32' / 'hardware' / 'esp32' / '3.3.11'
        self.tools = self.platform / 'tools'
        self.tools.mkdir(parents=True)
        self.script = self.tools / 'espota.py'
        self.esp8266_script = (self.root / 'portable' / 'packages' / 'esp8266' / 'hardware' /
                               'esp8266' / '3.1.2' / 'tools' / 'espota.py')
        self.esp8266_script.parent.mkdir(parents=True)
        self.helper = Path(port_service.__file__).with_name('esp_ota_runner.py')
        self.artifacts = self.root / 'artifacts'
        self.artifacts.mkdir()
        (self.artifacts / 'sketch.ino.ino.bin').write_bytes(b'fake firmware')

    def tearDown(self):
        self.temp.cleanup()

    def fake_script(self, body="import sys\nprint('FAKE ARGV:', repr(sys.argv))\n"):
        self.script.write_text(body, encoding='utf-8')

    def target(self, password=PASSWORD):
        return {'protocol': 'network', 'address': '127.0.0.1', 'ota_port': 3232,
                'verify': False, 'password': password}

    def command(self, target):
        if not self.script.exists():
            self.fake_script()
        with mock.patch('port_service.BoardService.installed_platforms',
                        return_value={'esp32:esp32': {'folder': self.platform}}):
            return port_service.upload_command('unused-cli', 'config', 'esp32:esp32:board',
                self.root / 'sketch.ino', self.artifacts, target)

    def test_system_command_line_contains_no_unicode_password(self):
        command = self.command(self.target())
        flattened = subprocess.list2cmdline(command)
        self.assertIn(str(self.helper), command)
        self.assertIn('-I', command)
        self.assertIn('-B', command)
        self.assertNotIn(PASSWORD, command)
        self.assertNotIn(PASSWORD, flattened)
        self.assertFalse(any(argument.startswith('--auth=') for argument in command))

    def test_real_local_child_gets_password_on_stdin_and_redacts_output(self):
        command = self.command(self.target())
        process = BuildService._spawn_upload_process(command, password=PASSWORD,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, encoding='utf-8',
            errors='replace', creationflags=0)
        self.assertTrue(process.stdin.closed)
        output, _ = process.communicate(timeout=10)
        self.assertEqual(process.returncode, 0)
        self.assertIn('FAKE ARGV:', output)
        self.assertIn('--auth=***', output)
        self.assertNotIn(PASSWORD, output)

    def test_vendor_progress_is_forwarded_before_child_finishes(self):
        self.fake_script("import sys, time\nprint('OTA-LIVE-START', flush=True)\ntime.sleep(.6)\nprint(repr(sys.argv), flush=True)\n")
        command = self.command(self.target())
        process = BuildService._spawn_upload_process(command, password=PASSWORD,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, encoding='utf-8',
            errors='replace', creationflags=0)
        seen = []
        ready = threading.Event()
        def read_lines():
            for line in process.stdout:
                seen.append(line)
                ready.set()
        reader = threading.Thread(target=read_lines, daemon=True)
        reader.start()
        self.assertTrue(ready.wait(3), 'vendor progress should be forwarded while the child is alive')
        self.assertIsNone(process.poll())
        self.assertIn('OTA-LIVE-START', ''.join(seen))
        process.wait(timeout=10)
        reader.join(2)
        process.stdout.close()
        self.assertNotIn(PASSWORD, ''.join(seen))

    def test_runner_failure_keeps_secret_out_of_diagnostics_and_logs(self):
        self.fake_script("import sys\nraise RuntimeError('failed '+sys.argv[-1])\n")
        command = self.command(self.target())
        process = BuildService._spawn_upload_process(command, password=PASSWORD,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, encoding='utf-8',
            errors='replace', creationflags=0)
        output, _ = process.communicate(timeout=10)
        self.assertEqual(process.returncode, 1)
        self.assertIn('RuntimeError', output)
        self.assertNotIn(PASSWORD, output)
        self.assertNotIn('--auth=', output)

    def test_password_refuses_exe_only_but_passwordless_keeps_old_exe_path(self):
        self.script.unlink(missing_ok=True)
        executable = self.tools / 'espota.exe'
        executable.write_bytes(b'fake executable marker')
        with mock.patch('port_service.BoardService.installed_platforms',
                        return_value={'esp32:esp32': {'folder': self.platform}}):
            with self.assertRaisesRegex(ValueError, 'требуется espota.py'):
                port_service.upload_command('cli', 'config', 'esp32:esp32:board',
                    self.root / 'sketch.ino', self.artifacts, self.target())
            command = port_service.upload_command('cli', 'config', 'esp32:esp32:board',
                self.root / 'sketch.ino', self.artifacts, self.target(''))
        self.assertEqual(command[0], str(executable))
        self.assertIn('--auth=', command)

    def test_passwordless_python_script_keeps_direct_vendor_invocation(self):
        self.fake_script()
        with mock.patch('port_service.BoardService.installed_platforms',
                        return_value={'esp32:esp32': {'folder': self.platform}}):
            command = port_service.upload_command('cli', 'config', 'esp32:esp32:board',
                self.root / 'sketch.ino', self.artifacts, self.target(''))
        self.assertEqual(command[0], sys.executable)
        self.assertIn(str(self.script), command)
        self.assertNotIn(str(self.helper), command)

    def test_esp8266_style_main_receives_script_in_argv_and_private_auth(self):
        self.esp8266_script.write_text(
            'import optparse, sys\n'
            'def main(args):\n'
            ' parser=optparse.OptionParser()\n'
            ' parser.add_option("-i", "--ip", dest="ip")\n'
            ' parser.add_option("-p", "--port", dest="port")\n'
            ' parser.add_option("-f", "--file", dest="image")\n'
            ' parser.add_option("-a", "--auth", dest="auth")\n'
            ' options, rest=parser.parse_args(args[1:])\n'
            ' print("ESP8266 AUTH:", options.auth)\n'
            ' return 0\n'
            'if __name__ == "__main__": sys.exit(main(sys.argv))\n', encoding='utf-8')
        command = [sys.executable, '-I', '-B', str(self.helper), str(self.esp8266_script),
                   '-i', '127.0.0.1', '-p', '3232', '-f', str(self.artifacts / 'sketch.ino.ino.bin')]
        process = BuildService._spawn_upload_process(command, password=PASSWORD,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, encoding='utf-8',
            errors='replace', creationflags=0)
        output, _ = process.communicate(timeout=10)
        self.assertEqual(process.returncode, 0)
        self.assertIn('ESP8266 AUTH: ***', output)
        self.assertNotIn(PASSWORD, output)

    def test_oversized_password_is_rejected_by_utf8_byte_limit(self):
        with self.assertRaisesRegex(ValueError, '4096 байт'):
            port_service.upload_target(dict(self.target('я' * 3000)))

    def test_stdin_write_failure_closes_pipe_and_owned_process(self):
        class Pipe:
            closed = False
            def write(self, _data):
                raise OSError('simulated broken pipe')
            def close(self):
                self.closed = True
        class Process:
            def __init__(self):
                self.stdin = Pipe()
                self.waited = False
            def wait(self, timeout=None):
                self.waited = True
        process = Process()
        with mock.patch('build_service.spawn_owned_process', return_value=process), \
             mock.patch('build_service.terminate_owned_tree') as terminate, \
             mock.patch('build_service.close_owned_tree') as close:
            with self.assertRaisesRegex(RuntimeError, 'безопасно передать пароль') as raised:
                build_service.spawn_upload_process(['python.exe', 'esp_ota_runner.py'], PASSWORD)
        self.assertNotIn(PASSWORD, str(raised.exception))
        self.assertTrue(process.stdin.closed)
        self.assertTrue(process.waited)
        terminate.assert_called_once_with(process)
        close.assert_called_once_with(process)


if __name__ == '__main__':
    unittest.main()
