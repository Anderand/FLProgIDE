"""The build progress contract is exercised without a compiler or device."""
import io
import queue
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src' / 'editor'))
import build_service


class Process:
    def __init__(self, code):
        self.stdout = io.StringIO('example.ino:4:2: error: example\n' if code else '')
        self.code = code

    def poll(self):
        return self.code

    def wait(self):
        return self.code


class BuildProgressTests(unittest.TestCase):
    def run_build(self, code=0, cancel=False):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            sketch = root / 'sketch'
            sketch.mkdir()
            (sketch / 'sketch.ino').write_text('void setup() {}\n', encoding='utf-8')
            events = queue.Queue()
            service = build_service.BuildService(events, root / 'logs' / 'studio')
            cancel_event = threading.Event()
            if cancel:
                cancel_event.set()
            command = ['fake-cli', 'compile', '--config-file', str(root / 'cli.yaml'),
                       '--fqbn', 'arduino:avr:uno', '--jobs', '1', str(sketch)]
            with mock.patch.object(build_service, 'configure_temporary_directory'), \
                 mock.patch.object(build_service, 'spawn_owned_process', return_value=Process(code)) as spawn:
                service._run(command, sketch, 'compile', cancel_event=cancel_event)
            messages = list(events.queue)
            return ([payload for kind, payload in messages if kind == 'build_progress'],
                    [payload for kind, payload in messages if kind == 'done'][0], spawn.call_count)

    def test_success_reports_actual_stages_and_separate_times(self):
        events, result, calls = self.run_build()
        self.assertEqual(calls, 1)
        self.assertEqual([(e['stage'], e['status']) for e in events], [
            ('preparation', 'running'), ('preparation', 'success'),
            ('source_diagnostics', 'running'), ('source_diagnostics', 'success'),
            ('compile', 'running'), ('compile', 'success')])
        self.assertEqual([e['progress'] for e in events], sorted(e['progress'] for e in events))
        self.assertEqual(events[-1]['progress'], 100)
        self.assertEqual(result['status'], 'success')
        self.assertEqual(result['stage_status']['upload'], 'skipped')
        self.assertIsNone(result['upload_seconds'])
        self.assertEqual(result['compile_seconds'], result['stage_seconds']['compile'])
        self.assertEqual(result['total_seconds'], result['seconds'])

    def test_compiler_failure_keeps_diagnostic_and_stage(self):
        events, result, _ = self.run_build(code=1)
        self.assertEqual(events[-1]['status'], 'failed')
        self.assertEqual(result['status'], 'failed')
        self.assertEqual(result['stage_status']['compile'], 'failed')
        self.assertIn('example.ino:4:2', result['compiler_errors'][0])

    def test_cancelled_preparation_does_not_start_compiler(self):
        events, result, calls = self.run_build(cancel=True)
        self.assertEqual(calls, 0)
        self.assertEqual(events[-1]['status'], 'cancelled')
        self.assertEqual(result['status'], 'cancelled')
        self.assertEqual(result['stage_status']['compile'], 'not_started')
        self.assertIsNone(result['compile_seconds'])


if __name__ == '__main__':
    unittest.main()
