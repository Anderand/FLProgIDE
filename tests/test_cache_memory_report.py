"""Exact cache size-report persistence and backward compatibility."""
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src' / 'editor'))
from exact_build_cache import ExactBuildCache


REPORT = [
    'Sketch uses 123456 bytes (12%) of program storage space. Maximum is 1048576 bytes.',
    'Global variables use 23456 bytes (7%) of dynamic memory, leaving 304224 bytes for local variables. Maximum is 327680 bytes.',
]


class CacheMemoryReportTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.source = self.root / 'output'
        self.source.mkdir()
        (self.source / 'sketch.bin').write_bytes(b'firmware')
        self.destination = self.root / 'restored'
        self.destination.mkdir()
        self.cache = ExactBuildCache(self.root / 'cache', 'a' * 64)

    def test_report_survives_new_cache_instance(self):
        self.assertTrue(self.cache.store(self.source, size_report=REPORT))
        reader = ExactBuildCache(self.root / 'cache', 'a' * 64)
        self.assertTrue(reader.restore(self.destination, require_size_report=True))
        self.assertEqual(reader.size_report, REPORT)
        self.assertEqual((self.destination / 'sketch.bin').read_bytes(), b'firmware')

    def test_legacy_manifest_can_restore_without_report(self):
        self.assertTrue(self.cache.store(self.source))
        manifest_path = self.cache.entry / 'manifest.json'
        manifest = json.loads(manifest_path.read_text(encoding='utf-8'))
        if 'files' in manifest:
            manifest_path.write_text(json.dumps(manifest['files']), encoding='utf-8')
        self.assertFalse(self.cache.restore(self.destination, require_size_report=True))
        self.assertEqual(list(self.destination.iterdir()), [])
        self.assertTrue(self.cache.restore(self.destination))

    def test_legacy_upgrade_only_for_identical_payload(self):
        self.assertTrue(self.cache.store(self.source))
        manifest_path = self.cache.entry / 'manifest.json'
        manifest = json.loads(manifest_path.read_text(encoding='utf-8'))
        if 'files' in manifest:
            manifest_path.write_text(json.dumps(manifest['files']), encoding='utf-8')
        (self.source / 'sketch.bin').write_bytes(b'different')
        self.cache.store(self.source, size_report=REPORT)
        self.assertFalse(self.cache.restore(self.destination, require_size_report=True))
        (self.source / 'sketch.bin').write_bytes(b'firmware')
        self.cache.store(self.source, size_report=REPORT)
        self.assertTrue(self.cache.restore(self.destination, require_size_report=True))
        self.assertEqual(self.cache.size_report, REPORT)
    def test_legacy_enrichment_requires_valid_payload_and_report(self):
        self.assertTrue(self.cache.store(self.source))
        self.assertFalse(self.cache.add_size_report(['invalid']))
        payload = self.cache.entry / 'payload/sketch.bin'
        payload.write_bytes(b'corrupt')
        self.assertFalse(self.cache.add_size_report(REPORT))
        payload.write_bytes(b'firmware')
        self.assertTrue(self.cache.add_size_report(REPORT))
        self.assertFalse(self.cache.add_size_report(REPORT))
        self.assertTrue(self.cache.restore(self.destination, require_size_report=True))
        self.assertEqual(self.cache.size_report, REPORT)
    def test_corrupt_payload_never_restores_report_or_files(self):
        self.assertTrue(self.cache.store(self.source, size_report=REPORT))
        (self.cache.entry / 'payload/sketch.bin').write_bytes(b'broken')
        self.assertFalse(self.cache.restore(self.destination, require_size_report=True))
        self.assertEqual(list(self.destination.iterdir()), [])
        self.assertIsNone(self.cache.size_report)

    def test_invalid_manifest_rejected(self):
        self.assertTrue(self.cache.store(self.source, size_report=REPORT))
        manifest_path = self.cache.entry / 'manifest.json'
        original = manifest_path.read_text(encoding='utf-8')
        for invalid in ('{', 'null', '{"files": {}, "size_report": 123}'):
            with self.subTest(invalid=invalid):
                manifest_path.write_text(invalid, encoding='utf-8')
                self.assertFalse(self.cache.restore(self.destination, require_size_report=True))
                self.assertEqual(list(self.destination.iterdir()), [])
        manifest_path.write_text(original, encoding='utf-8')

    def test_invalid_report_rejected_when_required(self):
        self.assertTrue(self.cache.store(self.source, size_report=REPORT))
        manifest_path = self.cache.entry / 'manifest.json'
        manifest = json.loads(manifest_path.read_text(encoding='utf-8'))
        for invalid in (None, [], 123, {'text': 'bad'}, [None]):
            with self.subTest(invalid=invalid):
                manifest['size_report'] = invalid
                manifest_path.write_text(json.dumps(manifest), encoding='utf-8')
                self.assertFalse(self.cache.restore(self.destination, require_size_report=True))
                self.assertEqual(list(self.destination.iterdir()), [])




class CacheReportIntegrationTests(unittest.TestCase):
    def test_successful_compile_then_hit_replays_summary(self):
        import io
        import queue
        import threading
        from contextlib import nullcontext
        from unittest import mock
        import build_service

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            sketch = root / 'sketch'
            sketch.mkdir()
            (sketch / 'sketch.ino').write_text('void setup() {}', encoding='utf-8')
            config = root / 'cli.json'
            config.write_text('{}', encoding='utf-8')
            command = ['cli', 'compile', '--config-file', str(config), '--fqbn',
                       'esp32:esp32:esp32', str(sketch)]

            class Workspace:
                def __init__(self):
                    self.sketch = sketch

                def __enter__(self):
                    return self

                def __exit__(self, *args):
                    return False

                def sync(self, project):
                    return {'changed': 0, 'unchanged': 1, 'removed': 0}

                def display_line(self, line):
                    return line

            class Process:
                def __init__(self):
                    self.stdout = io.StringIO(''.join(line + '\n' for line in REPORT))

                def poll(self):
                    return 0

                def wait(self):
                    return 0

            def spawn(args, **kwargs):
                output = Path(args[args.index('--output-dir') + 1])
                (output / 'sketch.bin').write_bytes(b'firmware')
                return Process()

            def run():
                events = queue.Queue()
                service = build_service.BuildService(events, root / 'app/logs/studio')
                service._run(command[:], sketch, 'compile', cache_root=root / 'cache',
                             cancel_event=threading.Event())
                items = list(events.queue)
                return next(value for kind, value in items if kind == 'done'), items

            with mock.patch.object(build_service, 'configure_temporary_directory'), \
                 mock.patch.object(build_service, 'build_identity', return_value={}), \
                 mock.patch.object(build_service, 'BuildActivityLock', return_value=nullcontext()), \
                 mock.patch.object(build_service, 'SharedBuildWorkspace', return_value=Workspace()), \
                 mock.patch.object(build_service, 'build_input_key', return_value='a' * 64), \
                 mock.patch.object(build_service.BuildService, '_spawn_upload_process', side_effect=spawn) as process, \
                 mock.patch.object(build_service, 'close_owned_tree'):
                first, _ = run()
                second, events = run()
                self.assertEqual(first['code'], 0, first.get('failure_reason'))
                self.assertEqual(second['code'], 0)
                self.assertTrue(second['exact_build_cache_hit'])
                self.assertTrue(second['size_report_available'])
                self.assertEqual(second['size_report'], REPORT)
                self.assertEqual(process.call_count, 1)
                output = ''.join(value for kind, value in events if kind == 'output')
                for line in REPORT:
                    self.assertIn(line, output)






class RecoverSizeReportTests(unittest.TestCase):
    def setUp(self):
        import os
        from exact_build_cache import recover_esp32_size_report
        self.recover = recover_esp32_size_report
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.elf = self.root / 'sketch.elf'
        self.elf.write_bytes(b'elf')
        self.tool = self.root / ('riscv32-esp-elf-size.exe' if os.name == 'nt' else 'riscv32-esp-elf-size')
        self.tool.write_bytes(b'tool')
        self.command = ['arduino-cli', 'compile', '--config-file', 'config.yaml',
                        '--fqbn', 'esp32:esp32:esp32c3', 'sketch']
        self.properties = {
            'upload.maximum_size': '1000',
            'upload.maximum_data_size': '500',
            'compiler.size.cmd': 'riscv32-esp-elf-size',
            'compiler.path': str(self.root),
            'recipe.size.regex': r'^flash\s+(\d+)',
            'recipe.size.regex.data': r'^ram\s+(\d+)',
        }

    def details(self):
        from types import SimpleNamespace
        return SimpleNamespace(stdout='\n'.join(k + '=' + v for k, v in self.properties.items()))

    def test_measures_with_fixed_arguments_and_selected_config(self):
        from types import SimpleNamespace
        from unittest.mock import patch
        with patch('exact_build_cache.subprocess.run', side_effect=[
                self.details(), SimpleNamespace(stdout='flash 123\nram 45\n')]) as run:
            report = self.recover(self.command, self.root)
        self.assertIn('123 bytes (12%)', report[0])
        self.assertIn('45 bytes (9%)', report[1])
        self.assertEqual(run.call_args_list[0].args[0], [
            'arduino-cli', 'board', 'details', '--config-file', 'config.yaml',
            '--fqbn', 'esp32:esp32:esp32c3', '--show-properties=expanded'])
        self.assertEqual(run.call_args_list[1].args[0], [str(self.tool), '-A', str(self.elf)])
        for call in run.call_args_list:
            self.assertNotIn('shell', call.kwargs)
            self.assertTrue(call.kwargs['check'])

    def test_invalid_properties_never_execute_size_tool(self):
        from unittest.mock import patch
        for key, value in [('compiler.size.cmd', 'cmd.exe /c anything'),
                           ('compiler.size.cmd', '../riscv32-esp-elf-size'),
                           ('compiler.path', 'relative'),
                           ('upload.maximum_size', '0'),
                           ('upload.maximum_data_size', 'bad'),
                           ('recipe.size.regex', '(')]:
            with self.subTest(key=key, value=value):
                original = self.properties[key]
                self.properties[key] = value
                with patch('exact_build_cache.subprocess.run', return_value=self.details()) as run:
                    self.assertIsNone(self.recover(self.command, self.root))
                    self.assertEqual(run.call_count, 1)
                self.properties[key] = original
        del self.properties['compiler.path']
        with patch('exact_build_cache.subprocess.run', return_value=self.details()) as run:
            self.assertIsNone(self.recover(self.command, self.root))
            self.assertEqual(run.call_count, 1)

    def test_failed_tool_or_unusable_output_returns_no_report(self):
        import subprocess
        from types import SimpleNamespace
        from unittest.mock import patch
        for result in (subprocess.CalledProcessError(1, 'size'),
                       subprocess.TimeoutExpired('size', 15),
                       SimpleNamespace(stdout='flash 123'),
                       SimpleNamespace(stdout='flash 1001\nram 45')):
            with self.subTest(result=result):
                with patch('exact_build_cache.subprocess.run', side_effect=[self.details(), result]):
                    self.assertIsNone(self.recover(self.command, self.root))

    def test_ambiguous_elf_and_other_platform_skip_subprocess(self):
        from unittest.mock import patch
        (self.root / 'second.elf').write_bytes(b'elf')
        with patch('exact_build_cache.subprocess.run') as run:
            self.assertIsNone(self.recover(self.command, self.root))
            (self.root / 'second.elf').unlink()
            self.assertIsNone(self.recover(['cli', '--fqbn', 'arduino:avr:uno',
                                           '--config-file', 'config'], self.root))
            run.assert_not_called()



if __name__ == '__main__':
    unittest.main()





