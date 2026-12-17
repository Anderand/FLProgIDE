"""Isolated BuildService tests for effective jobs and host OOM retry."""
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
from build_service import BuildService


class FakeProcess:
    def __init__(self, output='', returncode=0):
        self.stdout = io.StringIO(output)
        self.returncode = returncode

    def poll(self):
        return self.returncode

    def wait(self, timeout=None):
        return self.returncode


class Plan:
    def __init__(self, jobs):
        self.jobs = jobs
        self.requested = 0
        self.cpu_count = 8
        self.available_mib = 4096
        self.commit_mib = None


class BuildJobsServiceTests(unittest.TestCase):
    OOM = 'cc1plus.exe: out of memory allocating 65536 bytes\n'

    def run_build(self, jobs_arg, processes, plans=(4, 2), cancel_on_spawn=False):
        with tempfile.TemporaryDirectory(prefix='build-jobs-') as directory:
            root = Path(directory)
            project = root / 'sketch'
            project.mkdir()
            (project / 'sketch.ino').write_text('void setup() {}\nvoid loop() {}\n', encoding='utf-8')
            config = root / 'cli.yaml'
            config.write_text('directories: {}\n', encoding='utf-8')
            command = [str(root / 'arduino-cli.exe'), 'compile', '--config-file', str(config),
                       '--fqbn', 'arduino:avr:uno']
            if jobs_arg is not None:
                command += ['--jobs', str(jobs_arg)]
            command.append(str(project))
            events = queue.Queue()
            service = BuildService(events, root / 'app' / 'logs' / 'studio')
            service.language = 'en'
            cancel_event = threading.Event()
            spawned = []
            plan_requests = []

            def spawn(args, **kwargs):
                spawned.append(list(args))
                if cancel_on_spawn:
                    cancel_event.set()
                return processes.pop(0)

            plan_iter = iter(plans)
            def make_plan(request):
                plan_requests.append(request)
                return Plan(next(plan_iter))
            with mock.patch('build_service.configure_temporary_directory'), \
                 mock.patch.object(build_service, 'plan_jobs', side_effect=make_plan), \
                 mock.patch.object(BuildService, '_spawn_upload_process', side_effect=spawn), \
                 mock.patch('build_service.close_owned_tree'):
                service._run(command, project, 'compile', cancel_event=cancel_event)
            results = [payload for kind, payload in list(events.queue) if kind == 'done']
            self.assertEqual(len(results), 1)
            result = results[0]
            result['_log_contents'] = Path(result['log']).read_text(encoding='utf-8') if result['log'] else ''
            return result, spawned, plan_requests

    def test_auto_jobs_and_retry_only_on_host_oom(self):
        result, commands, _plan_requests = self.run_build(0, [FakeProcess(self.OOM, 1), FakeProcess('', 0)])
        self.assertEqual(result['requested_jobs'], 0)
        self.assertEqual(result['jobs'], 2)
        self.assertEqual(result['compile_attempts'], 2)
        self.assertEqual(result['job_attempts'], [4, 2])
        self.assertEqual([command[command.index('--jobs') + 1] for command in commands], ['4', '2'])
        self.assertEqual(result['compiler_errors'], [])
        self.assertEqual(result['code'], 0)
        log = result['_log_contents']
        self.assertIn('--jobs 2', log)
        self.assertIn('Retrying compilation with 2 jobs', log)

    def test_manual_jobs_do_not_retry(self):
        result, commands, plan_requests = self.run_build(3, [FakeProcess(self.OOM, 1)])
        self.assertEqual(result['requested_jobs'], 3)
        self.assertEqual(result['jobs'], 3)
        self.assertEqual(result['compile_attempts'], 1)
        self.assertEqual(result['job_attempts'], [3])
        self.assertEqual(len(commands), 1)
        self.assertEqual(plan_requests, [])
        self.assertIn('reducing the number of build jobs', result['failure_reason'])

    def test_ordinary_error_does_not_retry(self):
        result, commands, _plan_requests = self.run_build(0, [FakeProcess('sketch.ino:1: error: bad source\n', 1)])
        self.assertEqual(result['compile_attempts'], 1)
        self.assertEqual(len(commands), 1)
        self.assertEqual(result['code'], 1)

    def test_retry_does_not_keep_first_attempt_oom_after_code_error(self):
        result, commands, _plan_requests = self.run_build(0, [FakeProcess(self.OOM, 1),
                                                              FakeProcess('sketch.ino:2: error: syntax\n', 1)])
        self.assertEqual(result['compile_attempts'], 2)
        self.assertEqual(len(commands), 2)
        self.assertEqual(result['code'], 1)
        self.assertEqual(result['compiler_errors'], ['sketch.ino:2: error: syntax'])
        self.assertNotIn('memory', result['failure_reason'].lower())

    def test_retry_is_capped_by_a_fresh_auto_plan(self):
        result, commands, plan_requests = self.run_build(0, [FakeProcess(self.OOM, 1), FakeProcess('', 0)],
                                                         plans=(8, 1))
        self.assertEqual(plan_requests, [0, 0])
        self.assertEqual([command[command.index('--jobs') + 1] for command in commands], ['8', '1'])
        self.assertEqual(result['jobs'], 1)
        self.assertEqual(result['compile_attempts'], 2)

    def test_repeated_oom_stops_after_two_compile_attempts(self):
        result, commands, plan_requests = self.run_build(0, [FakeProcess(self.OOM, 1), FakeProcess(self.OOM, 1),
                                                             FakeProcess('', 0)], plans=(8, 4))
        self.assertEqual(plan_requests, [0, 0])
        self.assertEqual(len(commands), 2)
        self.assertEqual(result['compile_attempts'], 2)
        self.assertEqual(result['code'], 1)

    def test_export_retry_uses_a_fresh_output_directory_and_only_compiles(self):
        with tempfile.TemporaryDirectory(prefix='build-export-retry-') as directory:
            root = Path(directory)
            project = root / 'sketch'
            project.mkdir()
            (project / 'sketch.ino').write_text('void setup() {}\nvoid loop() {}\n', encoding='utf-8')
            config = root / 'cli.yaml'
            config.write_text('directories: {}\n', encoding='utf-8')
            command = [str(root / 'arduino-cli.exe'), 'compile', '--config-file', str(config),
                       '--fqbn', 'arduino:avr:uno', '--jobs', '0', str(project)]
            events = queue.Queue()
            service = BuildService(events, root / 'app' / 'logs' / 'studio')
            cancel_event = threading.Event()
            output_dirs = []
            processes = [FakeProcess(self.OOM, 1), FakeProcess('', 0)]

            def spawn(args, **kwargs):
                self.assertEqual(args[1], 'compile')  # retry cannot invoke an upload step
                output_dir = Path(args[args.index('--output-dir') + 1])
                output_dirs.append(output_dir)
                if len(output_dirs) == 1:
                    (output_dir / 'stale-first-attempt.bin').write_bytes(b'old')
                else:
                    self.assertNotIn('stale-first-attempt.bin', [path.name for path in output_dir.iterdir()])
                return processes.pop(0)

            profile = {'memory': {'application': {'geometry_known': True}}}
            with mock.patch('build_service.configure_temporary_directory'), \
                 mock.patch.object(build_service, 'plan_jobs', side_effect=[Plan(4), Plan(2)]), \
                 mock.patch.object(BuildService, '_spawn_upload_process', side_effect=spawn), \
                 mock.patch('build_service.close_owned_tree'), \
                 mock.patch('build_service.resolve_profile', return_value=profile), \
                 mock.patch('build_service.memory_plan', return_value={}), \
                 mock.patch('build_service.validate_build_output', return_value={'memory': {}}), \
                 mock.patch('build_service.publish_payload', return_value=(str(root / 'exported'), [])):
                service._run(command, project, 'export', cancel_event=cancel_event)
            result = [payload for kind, payload in list(events.queue) if kind == 'done'][0]
            self.assertEqual(result['code'], 0)
            self.assertEqual(result['compile_attempts'], 2)
            self.assertEqual(len(output_dirs), 2)
            self.assertNotEqual(output_dirs[0], output_dirs[1])

    def test_cancellation_does_not_retry(self):
        result, commands, _plan_requests = self.run_build(0, [FakeProcess(self.OOM, 1)], cancel_on_spawn=True)
        self.assertTrue(result['cancelled'])
        self.assertEqual(result['compile_attempts'], 1)
        self.assertEqual(len(commands), 1)

    def test_command_without_jobs_is_supported(self):
        result, commands, plan_requests = self.run_build(None, [FakeProcess('', 0)], plans=())
        self.assertIsNone(result['requested_jobs'])
        self.assertIsNone(result['jobs'])
        self.assertEqual(result['compile_attempts'], 1)
        self.assertEqual(plan_requests, [])
        self.assertNotIn('--jobs', commands[0])


if __name__ == '__main__':
    unittest.main()
