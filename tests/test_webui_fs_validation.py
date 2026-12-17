"""Fail-closed checks for the USB LittleFS pre-upload boundary."""
import hashlib
import io
import json
from pathlib import Path
import queue
import struct
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch
from contextlib import nullcontext

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src/editor"))
import webui_fs_upload as fs
import build_service as build


def table(offset=0x150000, size=0x10000, app_size=0x140000):
    def entry(name, kind, subtype, start, length):
        return struct.pack("<HBBII16sI", 0x50AA, kind, subtype, start, length, name.encode(), 0)
    return (entry("nvs", 1, 2, 0x9000, 0x5000)
            + entry("app0", 0, 0x10, 0x10000, app_size)
            + entry("spiffs", 1, 0x82, offset, size) + b"\xff" * 32)


class UploadValidationTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.artifacts = self.root / "build"
        self.artifacts.mkdir()
        self.binary = self.artifacts / "sketch.ino.partitions.bin"
        self.binary.write_bytes(table())
        self.layout = self.root / "selected.bin"
        self.layout.write_bytes(table())
        self.output = self.artifacts / "webui-littlefs"
        self.output.mkdir()
        self.image = self.output / "littlefs.bin"
        self.image.write_bytes(b"x" * 0x10000)
        self.manifest = {"formatVersion": 1, "offset": 0x150000, "size": 0x10000,
                         "sha256": hashlib.sha256(self.image.read_bytes()).hexdigest(),
                         "payloadSha256": "a" * 64, "projectId": "test"}
        self.write_manifest()

    def write_manifest(self):
        (self.output / "manifest.json").write_text(json.dumps(self.manifest), encoding="utf-8")

    def test_valid_compiled_partition(self):
        image, manifest = fs.validate_image(self.output, self.layout, self.artifacts)
        self.assertEqual(image, self.image)
        self.assertEqual(manifest, self.manifest)

    def test_offset_size_hash_and_whole_table_must_match(self):
        original = dict(self.manifest)
        for key, value in (("offset", 0x160000), ("size", 0x8000), ("sha256", "0" * 64)):
            with self.subTest(key=key):
                self.manifest = {**original, key: value}
                self.write_manifest()
                with self.assertRaises(ValueError):
                    fs.validate_image(self.output, self.layout, self.artifacts)
        self.manifest = original
        self.write_manifest()
        # Even if the filesystem range matches, a different app partition is evidence
        # that the chosen layout belongs to a different build.
        self.layout.write_bytes(table(app_size=0x130000))
        with self.assertRaises(ValueError):
            fs.validate_image(self.output, self.layout, self.artifacts)

    def test_missing_and_ambiguous_compiled_tables(self):
        self.binary.unlink()
        with self.assertRaises(ValueError):
            fs.validate_image(self.output, self.layout, self.artifacts)
        self.binary.write_bytes(table())
        (self.artifacts / "other.partitions.bin").write_bytes(table())
        with self.assertRaises(ValueError):
            fs.validate_image(self.output, self.layout, self.artifacts)

    def test_opted_in_wrong_target_never_runs_builder(self):
        sketch = self.root / "sketch.ino"
        sketch.write_text("/*FLPROG_WEBUI_EMBEDDED_PAYLOAD_V1:" + "a" * 64 +
                          ":7\nAAAA\n*/\n#define FLPROG_WEBUI_FILESYSTEM_ASSETS 1\n",
                          encoding="utf-8")
        run = Mock()
        for board, protocol in (("esp32:esp32:esp32", "serial"),
                                ("esp32:esp32:esp32c3", "network"),
                                ("esp8266:esp8266:generic", "serial")):
            with self.subTest(board=board, protocol=protocol), self.assertRaises(ValueError):
                fs.prepare_webui_upload(board, {"protocol": protocol}, sketch, {}, self.artifacts,
                                       "cli", "config", run, Mock())
        run.assert_not_called()

    def test_ordinary_sketch_is_unaffected(self):
        sketch = self.root / "ordinary.ino"
        sketch.write_text("void setup() {}\nvoid loop() {}\n", encoding="utf-8")
        run = Mock()
        self.assertIsNone(fs.prepare_webui_upload("esp8266:esp8266:generic", {"protocol": "serial"},
                                                  sketch, {}, self.artifacts, "cli", "config", run, Mock()))
        run.assert_not_called()

    def test_partition_change_during_confirmation_prevents_upload(self):
        sketch = self.root / "sketch"
        sketch.mkdir()
        digest = hashlib.sha256(b"payload").hexdigest()
        (sketch / "sketch.ino").write_text(
            "/*FLPROG_WEBUI_EMBEDDED_PAYLOAD_V1:" + digest +
            ":7\nAAAA\n*/\n#define FLPROG_WEBUI_FILESYSTEM_ASSETS 1\n", encoding="utf-8")
        calls = []
        build_dir = None

        class Events(queue.Queue):
            def put(events, item, *args, **kwargs):
                if item[0] == "webui_confirm":
                    (build_dir / "sketch.ino.partitions.bin").write_bytes(table(app_size=0x130000))
                    item[1]["approved"] = True
                    item[1]["ready"].set()
                super().put(item, *args, **kwargs)

        class Process:
            def __init__(self):
                self.stdout = io.StringIO("")
            def poll(self):
                return 0
            def wait(self):
                return 0

        def spawn(args, **kwargs):
            nonlocal build_dir
            calls.append(list(args))
            if args[1] == "compile":
                build_dir = Path(args[args.index("--output-dir") + 1])
                (build_dir / "sketch.ino.partitions.bin").write_bytes(table())
                (build_dir / "sketch.ino.bin").write_bytes(b"app")
            elif args[1] == "-B":
                output = Path(args[args.index("--output") + 1])
                output.mkdir()
                image = b"x" * 0x10000
                (output / "littlefs.bin").write_bytes(image)
                manifest = {**self.manifest, "payloadSha256": digest}
                (output / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
            return Process()

        events = Events()
        service = build.BuildService(events, self.root / "logs/studio")
        profile = {"memory": {"application": {"geometry_known": True}}}
        command = ["cli", "compile", "--config-file", "config", "--fqbn",
                   "esp32:esp32:esp32c3_eis", "--jobs", "1", str(sketch)]
        with patch.object(service, "_spawn_upload_process", side_effect=spawn), \
             patch.object(build, "BuildActivityLock", return_value=nullcontext()), \
             patch.object(build, "UploadPortLock", return_value=nullcontext()), \
             patch.object(build, "configure_temporary_directory"), \
             patch.object(build, "resolve_profile", return_value=profile), \
             patch.object(build, "memory_plan", return_value={}), \
             patch.object(build, "validate_build_output", return_value={"memory": {}}), \
             patch.object(build, "close_owned_tree"), \
             patch.object(fs, "tool_paths", return_value=("python", "script", "mklittlefs")):
            service._run(command, sketch, "upload", target={"protocol": "serial", "address": "COM3", "verify": False})
        result = next(value for event, value in list(events.queue) if event == "done")
        self.assertNotEqual(result["code"], 0)
        self.assertFalse(any(args[1] == "upload" for args in calls))
        self.assertTrue(any(event == "webui_confirm" for event, _ in list(events.queue)))


if __name__ == "__main__":
    unittest.main()
