"""Regression tests for build progress and diagnostic navigation without hardware."""
import io
import hashlib
import gc
import queue
import sys
import tempfile
import threading
import unittest
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src' / 'editor'))

import build_service
from flprog_editor import Studio
from shared_build_cache import SharedBuildWorkspace, SKETCH_NAME


class Compiler:
    def __init__(self, output='', code=0):
        self.stdout = io.StringIO(output)
        self.code = code

    def poll(self):
        return self.code

    def wait(self, timeout=None):
        return self.code


class DiagnosticsProgressIntegrationTests(unittest.TestCase):
    def setUp(self):
        # Previous Tk tests may leave unreachable widget cycles. Compiler
        # reader threads must not be the first to collect Tcl interpreters.
        gc.collect()

    def run_compile(self, root, compiler, cancel_on_spawn=False):
        project = root / 'Скетч с пробелом'
        project.mkdir()
        (project / (project.name + '.ino')).write_text(
            'void setup() {}\nvoid loop() {}\n', encoding='utf-8')
        events = queue.Queue()
        service = build_service.BuildService(events, root / 'app' / 'logs' / 'studio')
        cancel = threading.Event()
        command = [str(root / 'arduino-cli.exe'), 'compile', '--config-file',
                   str(root / 'cli.yaml'), '--fqbn', 'esp32:esp32:esp32', '--jobs', '1', str(project)]

        def spawn(*args, **kwargs):
            if cancel_on_spawn:
                cancel.set()
            return compiler

        with mock.patch.object(build_service, 'configure_temporary_directory'), \
             mock.patch.object(service, '_spawn_upload_process', side_effect=spawn) as spawn_mock, \
             mock.patch.object(build_service, 'close_owned_tree'), \
             mock.patch.object(service, '_terminate_owned_tree'):
            service._run(command, project, 'compile', cancel_event=cancel)
        emitted = list(events.queue)
        done = [payload for kind, payload in emitted if kind == 'done']
        self.assertEqual(len(done), 1)
        self.assertEqual(spawn_mock.call_count, 1)
        return done[0], emitted

    def test_success_failure_and_cancellation_have_terminal_progress(self):
        for code, cancel, outcome in ((0, False, 'success'), (1, False, 'failed'),
                                      (1, True, 'cancelled')):
            with self.subTest(outcome=outcome), tempfile.TemporaryDirectory() as directory:
                result, events = self.run_compile(
                    Path(directory), Compiler('example.ino:4:2: error: bad source\n' if code else '', code), cancel)
                self.assertEqual(result['status'], outcome)
                progress = [payload for kind, payload in events if kind == 'build_progress']
                compile_events = [item for item in progress if item['stage'] == 'compile']
                self.assertTrue(compile_events)
                self.assertEqual(compile_events[0]['status'], 'running')
                self.assertEqual(compile_events[-1]['status'], outcome)
                self.assertGreaterEqual(result['total_seconds'], 0)
                self.assertEqual(result['stage_status']['compile'], outcome)
                self.assertEqual(events[-1][0], 'done')
                self.assertTrue(all(0 <= item['progress'] <= 100 for item in progress))
                if outcome == 'success':
                    self.assertEqual(progress[-1]['progress'], 100)
                else:
                    self.assertLess(progress[-1]['progress'], 100)

    def test_cached_sketch_diagnostic_maps_to_unicode_original(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            project = root / 'Проект с пробелом'
            project.mkdir()
            original = project / (project.name + '.ino')
            original.write_text('void setup() {}\n', encoding='utf-8')
            with SharedBuildWorkspace(root / 'cache', {}) as workspace:
                workspace.sync(project)
                staged = workspace.sketch / (SKETCH_NAME + '.ino')
                line = workspace.display_line(str(staged) + ':12:7: error: ошибка')
                issue = build_service.diagnostic(line)
            self.assertEqual(issue, {'path': str(original), 'line': 12, 'column': 7,
                                     'level': 'error', 'message': 'ошибка'})

    def test_compiler_output_and_error_result_use_original_project_path(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            project = root / 'Проект с пробелом'
            project.mkdir()
            original = project / (project.name + '.ino')
            original.write_text('void setup() {}\n', encoding='utf-8')
            events = queue.Queue()
            service = build_service.BuildService(events, root / 'app' / 'logs' / 'studio')
            command = [str(root / 'cli.exe'), 'compile', '--config-file', str(root / 'cli.yaml'),
                       '--fqbn', 'esp32:esp32:esp32', '--jobs', '1', str(project)]

            def spawn(arguments, **kwargs):
                staged = Path(arguments[-1]) / (SKETCH_NAME + '.ino')
                return Compiler(str(staged) + ':8:3: error: ошибка\n', 1)

            with mock.patch.object(build_service, 'configure_temporary_directory'), \
                 mock.patch.object(build_service, 'build_identity', return_value={}), \
                 mock.patch.object(build_service, '_optional_build_input_key', return_value=None), \
                 mock.patch.object(service, '_spawn_upload_process', side_effect=spawn), \
                 mock.patch.object(build_service, 'close_owned_tree'):
                service._run(command, project, 'compile', cache_root=root / 'cache')
            emitted = list(events.queue)
            result = [payload for kind, payload in emitted if kind == 'done'][0]
            self.assertEqual(result['code'], 1)
            expected = str(original) + ':8:3: error: ошибка'
            self.assertIn(expected, result['compiler_errors'])
            self.assertTrue(any(expected in payload for kind, payload in emitted if kind == 'output'))
            self.assertEqual(result['stage_status']['synchronization'], 'success')

    def test_windows_path_and_ansi_are_parsed(self):
        issue = build_service.diagnostic(
            '\x1b[31mC:\\Users\\Имя Фамилия\\проект\\скетч.ino:12:7: error: ошибка\x1b[0m')
        self.assertEqual(issue, {'path': r'C:\Users\Имя Фамилия\проект\скетч.ino',
                                 'line': 12, 'column': 7, 'level': 'error', 'message': 'ошибка'})

    def test_output_and_problem_clicks_open_the_reported_location(self):
        with tempfile.TemporaryDirectory() as directory:
            project = Path(directory) / 'Проект с пробелом'
            project.mkdir()
            source = project / 'скетч.ino'
            source.write_text('void setup() {}\n', encoding='utf-8')
            issue = build_service.diagnostic(str(source) + ':12:7: error: ошибка')
            doc = mock.Mock()
            ui = SimpleNamespace(project=project, open_doc=mock.Mock(return_value=doc),
                                 set_status=mock.Mock(), output=mock.Mock(), issues=mock.Mock(),
                                 diagnostics={'row1': issue})
            ui._open_issue = lambda item: Studio._open_issue(ui, item)
            ui.output.index.return_value = '3.5'
            ui.output.get.return_value = str(source) + ':12:7: error: ошибка'
            self.assertEqual(Studio.open_output_diagnostic(ui, SimpleNamespace(x=10, y=20)), 'break')
            ui.open_doc.assert_called_once_with(source)
            doc.navigate.assert_called_once_with('12.6')
            ui.open_doc.reset_mock()
            doc.navigate.reset_mock()
            ui.issues.identify_row.return_value = 'row1'
            self.assertEqual(Studio.open_diagnostic(ui, SimpleNamespace(num=1, y=20)), 'break')
            ui.issues.selection_set.assert_called_once_with('row1')
            ui.open_doc.assert_called_once_with(source)
            doc.navigate.assert_called_once_with('12.6')

    def test_relative_and_missing_sources_do_not_open_wrong_file(self):
        with tempfile.TemporaryDirectory() as directory:
            project = Path(directory)
            source = project / 'local.h'
            source.write_text('// header', encoding='utf-8')
            doc = mock.Mock()
            ui = SimpleNamespace(project=project, open_doc=mock.Mock(return_value=doc),
                                 set_status=mock.Mock())
            Studio._open_issue(ui, {'path': 'local.h', 'line': 1, 'column': 1})
            ui.open_doc.assert_called_once_with(source)
            doc.navigate.assert_called_once_with('1.0')
            ui.open_doc.reset_mock()
            Studio._open_issue(ui, {'path': 'missing.h', 'line': 1, 'column': 1})
            ui.open_doc.assert_not_called()
            ui.set_status.assert_called_once()

    def test_upload_stage_timings_and_package_skips_compilation(self):
        for package_mode, upload_code in ((False, 0), (False, 7), (True, 0)):
            with self.subTest(package=package_mode, upload_code=upload_code), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                project = root / 'sketch'
                project.mkdir()
                (project / 'sketch.ino').write_text('void setup() {}\n', encoding='utf-8')
                package = root / 'package'
                package.mkdir()
                (package / 'flp2-export.json').write_text('{}', encoding='utf-8')
                (package / 'sketch.ino.bin').write_bytes(b'firmware')
                events = queue.Queue()
                service = build_service.BuildService(events, root / 'app' / 'logs' / 'studio')
                command = [str(root / 'cli.exe'), 'compile', '--config-file', str(root / 'cli.yaml'),
                           '--fqbn', 'esp32:esp32:esp32', '--jobs', '1', str(project)]
                calls = []

                def spawn(arguments, **kwargs):
                    calls.append(arguments[1])
                    if arguments[1] == 'compile':
                        output = Path(arguments[arguments.index('--output-dir') + 1])
                        (output / 'sketch.ino.bin').write_bytes(b'firmware')
                        return Compiler()
                    return Compiler(code=upload_code)

                def inspect(folder, *args):
                    binary = Path(folder).resolve() / 'sketch.ino.bin'
                    data = binary.read_bytes()
                    item = {'path': str(binary), 'size': len(data), 'sha256': hashlib.sha256(data).hexdigest()}
                    return {'manifest': {}, 'files': [item], 'application': item}

                profile = {'memory': {'application': {'geometry_known': True}}}
                with mock.patch.object(build_service, 'configure_temporary_directory'), \
                     mock.patch.object(build_service, 'prepare_core_cache_config', side_effect=lambda cmd: cmd), \
                     mock.patch.object(build_service, 'UploadPortLock', return_value=nullcontext()), \
                     mock.patch.object(build_service, 'resolve_profile', return_value=profile), \
                     mock.patch.object(build_service, 'memory_plan', return_value={}), \
                     mock.patch.object(build_service, 'validate_build_output', return_value={'memory': {}}) as validate, \
                     mock.patch.object(build_service, 'inspect_package', side_effect=inspect), \
                     mock.patch.object(build_service, 'upload_command', return_value=['cli', 'upload']), \
                     mock.patch('webui_fs_upload.prepare_webui_upload', return_value=None), \
                     mock.patch.object(service, '_spawn_upload_process', side_effect=spawn), \
                     mock.patch.object(build_service, 'close_owned_tree'):
                    service._run(command, project, 'upload',
                                 target={'protocol': 'serial', 'address': 'COM3', 'verify': False},
                                 firmware_package=package if package_mode else None)
                emitted = list(events.queue)
                result = [value for kind, value in emitted if kind == 'done'][0]
                expected = 'success' if upload_code == 0 else 'failed'
                self.assertEqual(result['status'], expected, result.get('failure_reason'))
                self.assertEqual(calls, ['upload'] if package_mode else ['compile', 'upload'])
                self.assertEqual(result['stage_status']['validation'], 'success')
                self.assertEqual(result['stage_status']['upload'], expected)
                self.assertEqual(result['stage_status']['compile'], 'skipped' if package_mode else 'success')
                self.assertEqual(validate.call_count, 0 if package_mode else 1)
                self.assertIsNotNone(result['upload_seconds'])
                if package_mode:
                    self.assertIsNone(result['compile_seconds'])
                    self.assertNotIn('compile', result['stage_seconds'])
                else:
                    self.assertIsNotNone(result['compile_seconds'])
                self.assertEqual(result['upload_seconds'], result['stage_seconds']['upload'])
                self.assertGreaterEqual(result['total_seconds'], 0)
                progress = [value for kind, value in emitted if kind == 'build_progress']
                ended = [item['stage'] for item in progress if item['status'] == 'success']
                self.assertLess(ended.index('validation'), len(ended) if upload_code else ended.index('upload'))


if __name__ == '__main__':
    unittest.main()
