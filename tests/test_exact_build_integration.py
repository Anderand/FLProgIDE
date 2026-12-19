"""Exercise the build-service cache path with an isolated fake CLI."""
import io
import queue
import sys
import tempfile
import threading
import unittest
from contextlib import nullcontext
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src' / 'editor'))
import build_service


class Process:
    def __init__(self, code=0):
        self.stdout = io.StringIO('')
        self.code = code

    def poll(self):
        return self.code

    def wait(self):
        return self.code


class Workspace:
    def __init__(self, sketch):
        self.sketch = sketch

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def sync(self, project):
        return {'changed': 0, 'unchanged': 1, 'removed': 0}

    def display_line(self, line):
        return line


class ExactBuildIntegrationTests(unittest.TestCase):
    def test_other_platforms_never_use_exact_cache(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            sketch = root / 'flp2_sketch'
            sketch.mkdir()
            (sketch / 'flp2_sketch.ino').write_text('void setup() {}\nvoid loop() {}\n')
            config = root / 'cli.json'
            config.write_text('{}')
            command = ['cli', 'compile', '--config-file', str(config), '--fqbn',
                       'rp2040:rp2040:rpipico', '--jobs', '1', str(sketch)]
            events = queue.Queue()
            service = build_service.BuildService(events, root / 'app/logs/studio')
            with mock.patch.object(build_service, 'configure_temporary_directory'), \
                 mock.patch.object(build_service, 'build_identity', return_value={}), \
                 mock.patch.object(build_service, 'BuildActivityLock', return_value=nullcontext()), \
                 mock.patch.object(build_service, 'SharedBuildWorkspace', return_value=Workspace(sketch)), \
                 mock.patch.object(build_service, 'build_input_key') as key, \
                 mock.patch.object(build_service, '_prepare_rp2040_link', side_effect=lambda cmd, *args: cmd), \
                 mock.patch.object(build_service.BuildService, '_spawn_upload_process', return_value=Process()), \
                 mock.patch.object(build_service, 'close_owned_tree'):
                service._run(command, sketch, 'compile', cache_root=root / 'cache',
                             cancel_event=threading.Event())
            key.assert_not_called()
            result = [value for kind, value in list(events.queue) if kind == 'done'][0]
            self.assertEqual(result['code'], 0)
            self.assertEqual(result['compile_attempts'], 1)

    def test_success_reuses_output_and_failure_never_stores(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            sketch = root / 'flp2_sketch'
            sketch.mkdir()
            (sketch / 'flp2_sketch.ino').write_text('void setup() {}\nvoid loop() {}\n')
            config = root / 'cli.json'
            config.write_text('{}')
            command = ['cli', 'compile', '--config-file', str(config), '--fqbn', 'esp32:esp32:esp32',
                       '--jobs', '1', str(sketch)]
            stored = {}
            calls = []
            codes = iter([1, 0])

            class Cache:
                def __init__(self, root, key):
                    self.key = key
                    self.size_report = None

                def restore(self, destination):
                    if self.key not in stored:
                        return False
                    payload, self.size_report = stored[self.key]
                    (destination / 'flp2_sketch.ino.bin').write_bytes(payload)
                    return True

                def store(self, source, size_report=None):
                    stored[self.key] = ((source / 'flp2_sketch.ino.bin').read_bytes(), size_report)
                    return True

            def spawn(args, **kwargs):
                calls.append(list(args))
                code = next(codes)
                if code == 0:
                    output = Path(args[args.index('--output-dir') + 1])
                    (output / 'flp2_sketch.ino.bin').write_bytes(b'firmware')
                return Process(code)

            def run():
                events = queue.Queue()
                service = build_service.BuildService(events, root / 'app/logs/studio')
                service._run(command[:], sketch, 'compile', cache_root=root / 'cache',
                             cancel_event=threading.Event())
                return [value for kind, value in list(events.queue) if kind == 'done'][0]

            with mock.patch.object(build_service, 'configure_temporary_directory'), \
                 mock.patch.object(build_service, 'build_identity', return_value={}), \
                 mock.patch.object(build_service, 'BuildActivityLock', return_value=nullcontext()), \
                 mock.patch.object(build_service, 'SharedBuildWorkspace', return_value=Workspace(sketch)), \
                 mock.patch.object(build_service, 'build_input_key', return_value='key'), \
                 mock.patch.object(build_service, 'ExactBuildCache', Cache), \
                 mock.patch.object(build_service.BuildService, '_spawn_upload_process', side_effect=spawn), \
                 mock.patch.object(build_service, 'close_owned_tree'):
                self.assertEqual(run()['code'], 1)
                self.assertFalse(stored)
                self.assertEqual(run()['code'], 0)
                result = run()
                self.assertEqual(result['code'], 0)
                self.assertTrue(result['exact_build_cache_hit'])
                self.assertFalse(result['size_report_available'])
                self.assertEqual(result['compile_attempts'], 0)
                self.assertEqual(len(calls), 2)
                self.assertTrue(all(call[1] == 'compile' for call in calls))
