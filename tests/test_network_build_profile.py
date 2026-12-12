"""Regression tests for conservative FLProg network build profile selection."""
import sys
import tempfile
import unittest
from pathlib import Path

EDITOR_SRC = Path(__file__).resolve().parents[1] / "src" / "editor"
if str(EDITOR_SRC) not in sys.path:
    sys.path.insert(0, str(EDITOR_SRC))

from build_service import select_network_build_properties


class NetworkBuildProfileTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.project = Path(self.temp.name) / "project"
        self.project.mkdir()
        self.ino = self.project / "project.ino"
        self.ino.write_text("void setup() {}\n", encoding="utf-8")

    def tearDown(self):
        self.temp.cleanup()

    def test_wifi_profile_and_ota_in_header_are_preserved(self):
        self.ino.write_text("FLProgOnBoardWifiInterface net;\n", encoding="utf-8")
        (self.project / "network.h").write_text("FLProgOTA updater;\n", encoding="utf-8")
        self.assertEqual(select_network_build_properties(self.project, "esp32:esp32:esp32"),
                         {"profile": 1, "ota": 1})

    def test_ota_in_selected_local_library_is_not_silently_disabled(self):
        self.ino.write_text("FLProgOnBoardWifiInterface net;\\n", encoding="utf-8")
        library = self.project / "libraries" / "NetworkHelper"
        library.mkdir(parents=True)
        header = library / "NetworkHelper.h"
        header.write_text("FLProgOTA updater;\\n", encoding="utf-8")
        self.assertEqual(select_network_build_properties(self.project, "esp32:esp32:esp32", [library]),
                         {"profile": 1, "ota": 1})

    def test_ambiguous_or_wired_profile_is_conservative(self):
        self.ino.write_text("FLProgNetworkInterface net;\n", encoding="utf-8")
        self.assertEqual(select_network_build_properties(self.project, "esp8266:esp8266:generic"),
                         {"profile": 0, "ota": 0})

    def test_comments_and_strings_do_not_enable_features(self):
        self.ino.write_text('// FLProgOnBoardWifiInterface\nconst char *x = "ArduinoOTA";\n', encoding="utf-8")
        self.assertEqual(select_network_build_properties(self.project, "esp32:esp32:esp32"),
                         {"profile": None, "ota": None})

    def test_non_esp_board_is_unchanged(self):
        self.ino.write_text("FLProgOnBoardWifiInterface net; FLProgOTA ota;", encoding="utf-8")
        self.assertEqual(select_network_build_properties(self.project, "arduino:avr:uno"),
                         {"profile": None, "ota": None})


if __name__ == "__main__":
    unittest.main()
