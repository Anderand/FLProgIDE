"""Build failure diagnostics from mocked compiler output; never starts a real tool."""
import io
import queue
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

EDITOR_SRC = Path(__file__).resolve().parents[1] / "src" / "editor"
if str(EDITOR_SRC) not in sys.path:
    sys.path.insert(0, str(EDITOR_SRC))

import build_service


class FakeCompilerProcess:
    def __init__(self, lines, code=1):
        self.stdout = io.StringIO("".join(line + "\n" for line in lines))
        self.code = code

    def poll(self):
        return self.code

    def wait(self):
        return self.code


class BuildFailureDiagnosticsTests(unittest.TestCase):
    def run_fake_build(self, lines):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        project = root / "sketch"
        project.mkdir()
        (project / "sketch.ino").write_text("void setup() {}\n", encoding="utf-8")
        cli = root / "fake-compiler.exe"
        cli.write_bytes(b"mock only")
        events = queue.Queue()
        service = build_service.BuildService(events, root / "logs" / "studio")
        process = FakeCompilerProcess(lines)
        with mock.patch.object(build_service, "configure_temporary_directory", return_value=root / "temp"), \
             mock.patch.object(build_service, "spawn_owned_process", return_value=process):
            service._run([str(cli), "compile", "--config-file", str(root / "cli.json"), "--fqbn",
                          "esp32:esp32:esp32", "--jobs", "1"], project, "build")
        return [item[1] for item in list(events.queue) if item[0] == "done"][0]

    def test_english_flash_overage_uses_byte_difference(self):
        result = self.run_fake_build([
            "Sketch uses 1343133 bytes (102%) of program storage space. Maximum is 1310720 bytes.",
            "Error during build: text section exceeds available space in board"])
        self.assertEqual(result["code"], 1)
        self.assertEqual(result["flash_overage_bytes"], 32413)
        self.assertIn("32413 байт", result["failure_reason"])

    def test_russian_flash_capacity_is_parsed(self):
        result = self.run_fake_build(["Использовано 1 343 133 байт. Всего доступно 1 310 720 байт."])
        self.assertEqual(result["flash_overage_bytes"], 32413)
        self.assertIn("Всего доступно 1310720 байт", result["failure_reason"])

    def test_missing_platform_has_specific_guidance(self):
        result = self.run_fake_build(["Error: Platform 'esp32:esp32' not found"])
        self.assertIn("Не найдено установленное ядро", result["failure_reason"])

    def test_ram_and_dram_regions_are_not_reported_as_flash(self):
        for region in ("RAM", "dram0_0_seg"):
            with self.subTest(region=region):
                result = self.run_fake_build(["region '%s' overflowed by 123 bytes" % region])
                self.assertIn("RAM", result["failure_reason"])
                self.assertNotIn("Flash", result["failure_reason"])
                self.assertNotIn("flash_overage_bytes", result)

    def test_flash_regions_keep_flash_byte_count(self):
        for region in ("FLASH", "irom0_0_seg", "rom0_0_seg"):
            with self.subTest(region=region):
                result = self.run_fake_build(["region '%s' overflowed by 123 bytes" % region])
                self.assertEqual(result["flash_overage_bytes"], 123)
                self.assertIn("Flash", result["failure_reason"])

    def test_unknown_region_gets_neutral_diagnostic(self):
        result = self.run_fake_build(["region 'CUSTOM_SLOT' overflowed by 123 bytes"])
        self.assertIn("неизвестной области памяти", result["failure_reason"])
        self.assertNotIn("Flash", result["failure_reason"])
        self.assertNotIn("flash_overage_bytes", result)

    def test_sketch_maximum_is_not_taken_from_following_ram_line(self):
        result = self.run_fake_build([
            "Sketch uses 1343133 bytes (102%) of program storage space.",
            "Maximum is 1310720 bytes of RAM"])
        self.assertNotIn("flash_overage_bytes", result)
        self.assertNotIn("Flash", result["failure_reason"])

    def test_localized_ram_overflow_does_not_suggest_flash_partition(self):
        result = self.run_fake_build(["Превышение ОЗУ: 512 байт"])
        self.assertIn("RAM", result["failure_reason"])
        self.assertNotIn("Flash", result["failure_reason"])
        self.assertNotIn("flash_overage_bytes", result)


if __name__ == "__main__":
    unittest.main()
