"""Exercise USB upload routing with a fake compiler, image builder and uploader."""
import hashlib
import io
import json
import queue
import struct
import sys
import tempfile
import unittest
from contextlib import nullcontext
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src/editor'))
import build_service as build
import webui_fs_upload as fs


class FakeProcess:
    def __init__(self):
        self.stdout = io.StringIO('')

    def poll(self):
        return 0

    def wait(self):
        return 0


class ConfirmingQueue(queue.Queue):
    def __init__(self, approved):
        super().__init__()
        self.approved = approved

    def put(self, item, *args, **kwargs):
        if item[0] == 'webui_confirm':
            item[1]['approved'] = self.approved
            item[1]['ready'].set()
        super().put(item, *args, **kwargs)


class WebUiUploadTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.sketch = self.root / 'sketch'
        self.sketch.mkdir()
        self.ino = self.sketch / 'sketch.ino'
        self.digest = hashlib.sha256(b'payload').hexdigest()
        self.ino.write_text('/*FLPROG_WEBUI_EMBEDDED_PAYLOAD_V1:%s:7\nAAAA\n*/\n'
                            '#define FLPROG_WEBUI_FILESYSTEM_ASSETS 1\n' % self.digest, encoding='utf-8')
        self.csv = self.root / 'partitions.csv'
        self.csv.write_text('spiffs,data,spiffs,0x9000,0x2000\n', encoding='utf-8')
        self.table = (struct.pack('<HBBII16sI', 0x50aa, 1, 0x82, 0x9000, 0x2000, b'spiffs', 0)
                      + b'\xff' * 32)
        self.profile = {'memory': {'application': {'geometry_known': True},
                                   'partitions': {'csv': str(self.csv)}}}

    def test_opt_in_and_transport(self):
        self.assertEqual(fs.generated_webui_sketch(self.sketch), self.ino)
        for board, protocol in [('esp32c3_eis', 'network'), ('esp32', 'serial')]:
            self.assertFalse(fs.is_c3_usb('esp32:esp32:' + board, {'protocol': protocol}))
        self.ino.write_text('/*FLPROG_WEBUI_EMBEDDED_PAYLOAD_V1:%s:7\n*/\n'
                            '/*\n#define FLPROG_WEBUI_FILESYSTEM_ASSETS 1\n*/\n' % self.digest,
                            encoding='utf-8')
        self.assertIsNone(fs.generated_webui_sketch(self.sketch))

    def run_upload(self, approved=True, corrupt=False, flags=0):
        events = ConfirmingQueue(approved)
        service = build.BuildService(events, self.root / 'logs/studio')
        calls = []

        def spawn(args, **kwargs):
            calls.append(list(args))
            if args[1] == 'compile':
                output = Path(args[args.index('--output-dir') + 1])
                table = bytearray(self.table)
                struct.pack_into('<I', table, 28, flags)
                (output / 'sketch.ino.partitions.bin').write_bytes(table)
                (output / 'sketch.ino.bin').write_bytes(b'app')
            elif args[1] == '-B':
                output = Path(args[args.index('--output') + 1])
                output.mkdir()
                image = b'x' * 0x2000
                (output / 'littlefs.bin').write_bytes(image)
                manifest = {'formatVersion': 1, 'offset': 0x9000, 'size': len(image),
                            'sha256': hashlib.sha256(image).hexdigest(),
                            'payloadSha256': '0' * 64 if corrupt else self.digest, 'projectId': 'test'}
                (output / 'manifest.json').write_text(json.dumps(manifest), encoding='utf-8')
            return FakeProcess()

        command = ['cli', 'compile', '--config-file', 'config', '--fqbn',
                   'esp32:esp32:esp32c3_eis', '--jobs', '1', str(self.sketch)]
        target = {'protocol': 'serial', 'address': 'COM3', 'verify': False}
        with mock.patch.object(service, '_spawn_upload_process', side_effect=spawn), \
             mock.patch.object(build, 'BuildActivityLock', return_value=nullcontext()), \
             mock.patch.object(build, 'UploadPortLock', return_value=nullcontext()), \
             mock.patch.object(build, 'configure_temporary_directory'), \
             mock.patch.object(build, 'resolve_profile', return_value=self.profile), \
             mock.patch.object(build, 'memory_plan', return_value={}), \
             mock.patch.object(build, 'validate_build_output', return_value={'memory': {}}), \
             mock.patch.object(build, 'close_owned_tree'), \
             mock.patch.object(fs, 'tool_paths', return_value=('python', 'script', 'mklittlefs')): 
            service._run(command, self.sketch, 'upload', target=target)
        result = next(value for event, value in list(events.queue) if event == 'done')
        return calls, result, list(events.queue)

    def test_success_adds_only_selected_partition_to_upload(self):
        calls, result, events = self.run_upload()
        self.assertEqual(result['code'], 0, result)
        upload = next(args for args in calls if args[1] == 'upload')
        property_value = upload[upload.index('--upload-property') + 1]
        self.assertTrue(property_value.startswith('upload.extra_flags=0x9000 '))
        self.assertTrue(property_value.endswith('littlefs.bin"') or property_value.endswith('littlefs.bin'))
        self.assertEqual(sum(event == 'webui_confirm' for event, _ in events), 1)

    def test_decline_or_invalid_image_never_uploads(self):
        for approved, corrupt, flags in [(False, False, 0), (True, True, 0), (True, False, 1),
                                          (True, False, 2)]:
            with self.subTest(approved=approved, corrupt=corrupt, flags=flags):
                calls, result, _ = self.run_upload(approved, corrupt, flags)
                self.assertNotEqual(result['code'], 0)
                self.assertFalse(any(args[1] == 'upload' for args in calls))


if __name__ == '__main__':
    unittest.main()
