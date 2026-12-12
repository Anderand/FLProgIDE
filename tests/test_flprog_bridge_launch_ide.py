"""Isolated launch acknowledgement and atomic handoff tests."""
import json
import os
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

EDITOR_SRC = Path(__file__).resolve().parents[1] / "src" / "editor"
if str(EDITOR_SRC) not in sys.path:
    sys.path.insert(0, str(EDITOR_SRC))

import flprog_bridge
from flprog_transfer import (LaunchRequestLock, atomic_json_write, launch_result_path,
                             validate_launch_request, normalize_direct_sketch_argument)


class FakeProcess:
    def __init__(self, code=None):
        self.code = code

    def poll(self):
        return self.code


class FlprogBridgeLaunchTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.app = self.root / "appdata"
        self.app.mkdir()

    def tearDown(self):
        self.temp.cleanup()

    def test_launch_result_path_is_restricted_to_app_data(self):
        request = "a" * 32
        with mock.patch.dict(os.environ, {"APPDATA": str(self.app)}):
            expected = self.app / "flprog" / "ide" / "logs" / "launch-results" / (request + ".json")
            self.assertEqual(launch_result_path(self.root, request), expected.resolve())
            with self.assertRaises(ValueError):
                validate_launch_request(self.root, request, self.root / "elsewhere.json")

    def test_positional_ino_is_preserved_without_enabling_compile(self):
        ino = str(self.root / "папка с пробелом" / "мой проект.ino")
        self.assertEqual(normalize_direct_sketch_argument([ino]), ["--project", ino])
        self.assertNotIn("--compile", normalize_direct_sketch_argument([ino]))

    def test_atomic_import_publishes_complete_workspace(self):
        source_root = self.root / "input"
        source_root.mkdir()
        source = source_root / "outside.ino"
        source.write_text("void setup() {}\n", encoding="utf-8")
        with mock.patch.dict(os.environ, {"APPDATA": str(self.app)}):
            project, record = flprog_bridge.import_sketch(source, root=self.root)
        self.assertTrue(project.is_file())
        container = project.parent.parent
        self.assertTrue((container / "handoff.json").is_file())
        self.assertEqual(json.loads((container / "handoff.json").read_text(encoding="utf-8"))["project"], str(project))
        self.assertFalse(any(item.name.startswith(".staging-") for item in container.parent.iterdir()))

    def test_failed_import_removes_only_staging_copy(self):
        source_root = self.root / "input"
        source_root.mkdir()
        source = source_root / "bad.ino"
        source.write_bytes(b"\xff\xfe")
        with mock.patch.dict(os.environ, {"APPDATA": str(self.app)}):
            with self.assertRaises(UnicodeDecodeError):
                flprog_bridge.import_sketch(source, root=self.root)
        parent = self.app / "flprog" / "ide" / "projects" / "from-flprog"
        self.assertFalse(parent.exists() and list(parent.iterdir()))

    def test_open_ack_checks_profile_and_project(self):
        result_path = self.root / "result.json"
        project = self.root / "project.ino"
        request = "b" * 32
        process = FakeProcess()
        def publish():
            time.sleep(0.03)
            atomic_json_write(result_path, {"request_id": request, "status": "opened",
                "project": str(project), "fqbn": "esp32:esp32:esp32:FlashSize=4M"}, exclusive=True)
        thread = threading.Thread(target=publish)
        thread.start()
        result = flprog_bridge.wait_for_editor_open(result_path, request, project, process, timeout=1,
                                                       expected_fqbn="esp32:esp32:esp32:FlashSize=4M")
        thread.join()
        self.assertEqual(result["status"], "opened")

    def test_timeout_reserves_result_against_late_ack(self):
        result_path = self.root / "result.json"
        project = self.root / "project.ino"
        request = "c" * 32
        with self.assertRaises(TimeoutError):
            flprog_bridge.wait_for_editor_open(result_path, request, project, FakeProcess(), timeout=0.01)
        result = json.loads(result_path.read_text(encoding="utf-8"))
        self.assertEqual(result["status"], "timeout")
        with LaunchRequestLock(result_path):
            with self.assertRaises(FileExistsError):
                atomic_json_write(result_path, {"request_id": request, "status": "opened"}, exclusive=True)

    def test_editor_process_early_exit_is_a_failure(self):
        with self.assertRaisesRegex(ValueError, "код 7"):
            flprog_bridge.wait_for_editor_open(self.root / "missing.json", "d" * 32,
                self.root / "project.ino", FakeProcess(7), timeout=1)


if __name__ == "__main__":
    unittest.main()
