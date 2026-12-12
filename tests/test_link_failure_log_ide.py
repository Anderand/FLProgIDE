"""End-to-end BuildService log test with a synthetic RP2040 compiler process."""
import io
import queue
import sys
import tempfile
import threading
import types
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src' / 'editor'))

import build_service
from build_service import BuildService


class FakeProcess:
    def __init__(self, output, returncode=1):
        self.stdout = io.StringIO(output)
        self.returncode = returncode

    def poll(self):
        return self.returncode

    def wait(self, timeout=None):
        return self.returncode


class LinkFailureLogTests(unittest.TestCase):
    def test_rp2040_linker_error_survives_noisy_build_log_without_upload(self):
        with tempfile.TemporaryDirectory(prefix='link-log-') as directory:
            root = Path(directory)
            app_root = root / 'isolated-ide'
            log_dir = app_root / 'logs' / 'studio'
            project = root / 'synthetic-project'
            project.mkdir()
            (project / 'synthetic.ino').write_text('void setup() {}\nvoid loop() {}\n', encoding='utf-8')
            config = root / 'arduino-cli.yaml'
            config.write_text('directories:\n  data: isolated-data\n', encoding='utf-8')
            cli = root / 'arduino-cli.exe'

            user_path = r'C:\Users\Имя Фамилия\AppData\Roaming\flprog\ide\cache\compiler\sketches\SYNTHETIC'
            linker_error = ('ld.exe: cannot open linker script file %s/memmap_default.ld: Invalid argument' % user_path)
            output = ''.join('warning: generic warning %d\n' % index for index in range(64))
            output += ''.join('note: generic note %d\n' % index for index in range(64))
            output += linker_error + '\n'
            output += 'collect2.exe: error: ld returned 1 exit status\n'
            process = FakeProcess(output, returncode=1)

            events = queue.Queue()
            service = BuildService(events, log_dir)
            command = [str(cli), 'compile', '--config-file', str(config), '--fqbn',
                       'rp2040:rp2040:rpipico', '--jobs', '1', str(project)]
            cancel_event = threading.Event()

            link_module = types.ModuleType('rp2040_link')
            def prepare_rp2040_link(actual, actual_app_root):
                self.assertEqual(Path(actual_app_root), app_root.resolve())
                return actual, 'RP2040 link preparation completed.\n'
            link_module.prepare_rp2040_link = prepare_rp2040_link

            with mock.patch.dict(sys.modules, {'rp2040_link': link_module}), \
                 mock.patch('build_service.configure_temporary_directory'), \
                 mock.patch.object(BuildService, '_spawn_upload_process', return_value=process) as spawn, \
                 mock.patch('build_service.close_owned_tree'):
                service._run(command, project, 'compile', cache_root=None, target=None,
                             memory_policy=None, firmware_package=None, cancel_event=cancel_event)

            self.assertEqual(spawn.call_count, 1)
            launched_arguments = spawn.call_args.args[0]
            self.assertEqual(launched_arguments[1], 'compile')
            self.assertNotIn('upload', launched_arguments)
            self.assertEqual(launched_arguments[-1], str(project))

            emitted = []
            while not events.empty():
                emitted.append(events.get_nowait())
            completed = [payload for kind, payload in emitted if kind == 'done']
            self.assertEqual(len(completed), 1)
            result = completed[0]
            self.assertEqual(result['code'], 1)
            self.assertEqual(result['failed_stage'], 'Компиляция')
            self.assertEqual(result['source_diagnostics']['status'], 'успешно')
            self.assertGreaterEqual(result['stage_seconds']['preparation'], 0)
            self.assertIn('Компоновщик не смог открыть memmap_default.ld', result['failure_reason'])
            self.assertIn(linker_error, result['failure_reason'])
            self.assertNotIn('warning: generic warning', result['failure_reason'])
            self.assertNotIn('note: generic note', result['failure_reason'])
            self.assertNotIn('collect2.exe', result['failure_reason'])

            log_text = Path(result['log']).read_text(encoding='utf-8')
            self.assertIn('RP2040 link preparation completed.', log_text)
            self.assertIn(linker_error, log_text)
            self.assertIn('collect2.exe: error: ld returned 1 exit status', log_text)
            self.assertEqual(log_text.count('warning: generic warning'), 64)
            self.assertEqual(log_text.count('note: generic note'), 64)


if __name__ == '__main__':
    unittest.main()
