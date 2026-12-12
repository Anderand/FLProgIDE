"""Build identity and completion safety checks using temporary test fixtures."""
import json
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

EDITOR_SRC = Path(__file__).resolve().parents[1] / "src" / "editor"
if str(EDITOR_SRC) not in sys.path:
    sys.path.insert(0, str(EDITOR_SRC))

from build_service import BuildService
from shared_build_cache import BuildActivityLock, BuildCancelled, SharedBuildWorkspace, build_identity, cache_maintenance_lock
import cache_maintenance


class BuildCacheIdentityTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.cli = self.root / "arduino-cli.exe"
        self.cli.write_bytes(b"test cli")
        self.data = self.root / "data"
        self.platform = self.data / "packages" / "esp32" / "hardware" / "esp32" / "2.0.0"
        self.platform.mkdir(parents=True)
        (self.platform / "boards.txt").write_text("esp32.name=ESP32\n", encoding="utf-8")
        (self.platform / "platform.txt").write_text("name=ESP32\nversion=2.0.0\n", encoding="utf-8")
        self.user = self.root / "user"
        self.user.mkdir()
        self.config = self.root / "arduino-cli.json"
        self.config.write_text(json.dumps({"directories": {"data": str(self.data), "user": str(self.user)}}), encoding="utf-8")

    def tearDown(self):
        self.temp.cleanup()

    def make_project(self, name, content="int value;\n"):
        project = self.root / name
        library = project / "libraries" / "Local"
        library.mkdir(parents=True)
        (library / "local.h").write_text(content, encoding="utf-8")
        (project / (name + ".ino")).write_text("void setup() {}", encoding="utf-8")
        return project, library

    def identity(self, project, library, prop="X=1"):
        command = [str(self.cli), "compile", "--config-file", str(self.config), "--fqbn", "esp32:esp32:esp32",
                   "--jobs", "4", "--build-property", prop, "--library", str(library), str(project)]
        return build_identity(command)

    def test_same_relative_library_snapshot_has_same_identity_across_projects(self):
        project_a, lib_a = self.make_project("one")
        project_b, lib_b = self.make_project("two")
        self.assertEqual(self.identity(project_a, lib_a), self.identity(project_b, lib_b))

    def test_library_bytes_and_build_properties_invalidate_identity(self):
        project, library = self.make_project("one")
        first = self.identity(project, library)
        header = library / "local.h"
        timestamp = header.stat().st_mtime_ns
        header.write_text("int changed;\n", encoding="utf-8")
        import os
        os.utime(header, ns=(timestamp, timestamp))
        self.assertNotEqual(first, self.identity(project, library))
        self.assertNotEqual(first, self.identity(project, library, "X=2"))

    def test_different_profiles_can_hold_workspace_locks_together(self):
        workspace_a = SharedBuildWorkspace(self.root / "cache", {"profile": "a"})
        workspace_b = SharedBuildWorkspace(self.root / "cache", {"profile": "b"})
        with workspace_a, workspace_b:
            self.assertTrue(workspace_a.slot.exists())
            self.assertTrue(workspace_b.slot.exists())

    def test_cache_clear_skips_active_profile(self):
        workspace = SharedBuildWorkspace(self.root / "build" / "shared-inputs", {"profile": "active"})
        with workspace, mock.patch.object(cache_maintenance, "_arduino_cli_running", return_value=False):
            result = cache_maintenance.clear_caches(self.root)
        self.assertFalse(result["ok"])
        self.assertTrue(workspace.slot.exists())
        self.assertTrue(result["errors"])

    def test_cache_clear_skips_build_without_shared_workspace(self):
        activity = BuildActivityLock(self.root / "build", {"fqbn": "esp32:esp32:esp32"})
        with activity, mock.patch.object(cache_maintenance, "_arduino_cli_running", return_value=False):
            result = cache_maintenance.clear_caches(self.root)
        self.assertFalse(result["ok"])
        self.assertTrue(any("сборка" in item["error"].casefold() for item in result["errors"]))

    def test_sync_rechecks_library_snapshot_before_copy(self):
        project, library = self.make_project("snapshot")
        digest = __import__("local_libraries").library_fingerprint(library)
        workspace = SharedBuildWorkspace(self.root / "cache", {
            "project_libraries": [["project", "libraries/Local", digest]]})
        (library / "local.h").write_text("changed during preparation", encoding="utf-8")
        with workspace, self.assertRaisesRegex(ValueError, "изменилась после расчёта"):
            workspace.sync(project)

    def test_sync_keeps_private_compiler_build_and_does_not_copy_project_outputs(self):
        project, library = self.make_project("artifacts")
        (project / "build").mkdir()
        (project / "build" / "old.bin").write_bytes(b"generated project artifact")
        workspace = SharedBuildWorkspace(self.root / "cache", {"project_libraries": [
            ["project", "libraries/Local", __import__("local_libraries").library_fingerprint(library)]]})
        with workspace:
            workspace.sync(project)
            self.assertFalse((workspace.sketch / "build" / "old.bin").exists())
            (workspace.sketch / "build").mkdir(exist_ok=True)
            (workspace.sketch / "build" / "private.o").write_bytes(b"compiler cache")
            workspace.sync(project)
            self.assertTrue((workspace.sketch / "build" / "private.o").is_file())

    def test_maintenance_lock_wait_is_cancellable(self):
        import errno
        import msvcrt
        cancelled = threading.Event()
        def refuse(*_args):
            cancelled.set()
            raise OSError(errno.EACCES, "busy")
        with mock.patch.object(msvcrt, "locking", side_effect=refuse):
            with self.assertRaises(BuildCancelled):
                with cache_maintenance_lock(self.root, cancel_event=cancelled):
                    pass

    def test_temp_setup_failure_still_emits_completion(self):
        events = __import__("queue").Queue()
        service = BuildService(events, self.root / "logs")
        with mock.patch("build_service.configure_temporary_directory", side_effect=OSError("temp denied")):
            service._run([str(self.cli), "compile", "--config-file", str(self.config), "--fqbn", "esp32:esp32:esp32", "--jobs", "1"],
                         None, "build")
        received = []
        while not events.empty():
            received.append(events.get_nowait())
        done = [item[1] for item in received if item[0] == "done"]
        self.assertEqual(len(done), 1)
        self.assertIn("temp denied", done[0]["failure_reason"])


if __name__ == "__main__":
    unittest.main()
