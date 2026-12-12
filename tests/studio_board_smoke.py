"""Isolated STM32 board-info smoke test for a release overlay; no hardware or CLI."""
import json
import os
import sys
import tempfile
import time
from pathlib import Path
from unittest import mock


def pump(root, predicate, timeout=5):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        root.update()
        if predicate():
            return
        time.sleep(0.025)
    raise AssertionError("Timed out while waiting for Tk state")


def children_recursive(widget):
    yield widget
    for child in widget.winfo_children():
        yield from children_recursive(child)


def main():
    if len(sys.argv) != 2:
        raise SystemExit("Usage: python.exe -I -B -X utf8 tests\studio_board_smoke.py <release>")
    release = Path(sys.argv[1]).resolve()
    editor_src = release / "src" / "editor"
    if not (editor_src / "flprog_editor.py").is_file():
        raise SystemExit("Release source not found: " + str(editor_src))
    sys.dont_write_bytecode = True

    with tempfile.TemporaryDirectory(prefix="flprog-studio-board-smoke-") as temporary:
        scratch = Path(temporary)
        appdata = scratch / "AppData"
        data = appdata / "flprog" / "ide" / "data"
        packages = data / "packages"
        sketchbook = appdata / "flprog" / "ide" / "sketchbook"
        packages.mkdir(parents=True)
        sketchbook.mkdir(parents=True)
        flprog_libraries = scratch / "libraries-flprog"
        ide_libraries = scratch / "libraries-ide"
        integration = scratch / "integration"
        for folder in (flprog_libraries, ide_libraries, integration):
            folder.mkdir(parents=True)
        fake_cli = scratch / "never-run-arduino-cli.exe"
        fake_cli.write_bytes(b"intentionally not executable")
        cli_config = appdata / "flprog" / "ide" / "config" / "arduino-cli.json"
        cli_config.parent.mkdir(parents=True)
        cli_config.write_text(json.dumps({"directories": {"data": str(data), "user": str(sketchbook)}}),
                              encoding="utf-8")

        vendor, architecture, board = "smoke", "stm32", "fake_dfu_board"
        platform = packages / vendor / "hardware" / architecture / "0.0.1"
        platform.mkdir(parents=True)
        (platform / "platform.txt").write_text("name=Smoke STM32\nversion=0.0.1\n", encoding="utf-8")
        (platform / "boards.txt").write_text(
            "%s.name=Smoke STM32\n%s.build.mcu=STM32F103C8\n%s.build.flash_size=64K\n"
            "%s.upload.maximum_data_size=20K\n" % (board, board, board, board), encoding="utf-8")
        settings = {
            "app_data_dir": str(appdata / "flprog" / "ide"),
            "arduino_cli": str(fake_cli), "cli_config": str(cli_config),
            "packages_dir": str(packages), "sketchbook_dir": str(sketchbook),
            "flprog_libraries": str(flprog_libraries), "ide_libraries": str(ide_libraries),
            "integration_dir": str(integration), "logs_dir": str(appdata / "flprog" / "ide" / "logs"),
            "fqbn": "%s:%s:%s" % (vendor, architecture, board), "language": "ru",
            "profile_cache_limit_mib": 1024, "auto_build": False, "jobs": 1,
            "path_overrides": {
                "arduino_cli": str(fake_cli), "cli_config": str(cli_config),
                "packages_dir": str(packages), "sketchbook_dir": str(sketchbook),
                "flprog_libraries": str(flprog_libraries), "ide_libraries": str(ide_libraries),
                "integration_dir": str(integration),
            },
        }
        settings_path = appdata / "flprog" / "ide" / "config" / "studio.json"
        settings_path.write_text(json.dumps(settings, ensure_ascii=False, indent=2), encoding="utf-8")
        os.environ["APPDATA"] = str(appdata)
        for key in list(os.environ):
            if key.startswith("ARDUINO_"):
                os.environ.pop(key, None)

        sys.path.insert(0, str(editor_src))
        import flprog_editor
        import board_info_dialog
        import board_probe
        import stm32_service
        if Path(flprog_editor.__file__).resolve().parent != editor_src:
            raise AssertionError("Imported editor code outside the requested release")

        cube_listing = ("Device index: USB1\nSerial number: ABCDEF123456\n"
                        "Description: STM32 DFU Interface\n"
                        "Device index: USB2\nSerial number: 123456789ABC\n"
                        "Description: STM32 DFU Interface\n")
        parsed_devices = stm32_service.parse_cube_devices(cube_listing, "stm32_dfu")
        expected_devices = [("ABCDEF123456", "USB1"), ("123456789ABC", "USB2")]
        if [(item["address"], item["port"]) for item in parsed_devices] != expected_devices:
            raise AssertionError("Real Cube DFU parser changed its serial/USB mapping: %r" % parsed_devices)
        discovered, cube_calls, confirmations = [], [], []
        tk_errors = []

        def synthetic_discovery(arch, programmer=None):
            discovered.append((arch, programmer))
            return [dict(item) for item in parsed_devices]

        expected_arguments = ["-c", "port=USB2", "sn=123456789ABC"]
        def synthetic_cube(cli, arguments, emit=lambda _text: None, timeout=180):
            cube_calls.append((str(cli), list(arguments), timeout))
            if list(arguments) != expected_arguments:
                raise AssertionError("Unexpected Cube CLI arguments: %r" % (arguments,))
            return "Device ID : 0x0433\nDevice name : STM32F103C8\nFlash size : 64 KBytes\n"

        studio = dialog = settings_window = None
        try:
            with mock.patch.object(flprog_editor, "discover_devices", side_effect=synthetic_discovery), \
                 mock.patch.object(board_probe, "discover_devices", side_effect=synthetic_discovery), \
                 mock.patch.object(board_info_dialog.messagebox, "askyesno",
                                   side_effect=lambda *_args, **_kwargs: confirmations.append(True) or True), \
                 mock.patch.object(stm32_service, "run_cube", side_effect=synthetic_cube), \
                 mock.patch("subprocess.run", side_effect=AssertionError("subprocess.run must not run")), \
                 mock.patch("subprocess.Popen", side_effect=AssertionError("subprocess.Popen must not run")):
                studio = flprog_editor.Studio(config_path=settings_path, startup=False,
                                               appearance_root=scratch / "appearance")
                studio.report_callback_exception = lambda *_args: tk_errors.append(_args)
                studio.withdraw()
                studio.update()
                dialog = studio.show_board_info()
                if not dialog:
                    raise AssertionError("Studio.show_board_info did not open the dialog")
                pump(studio, lambda: len(dialog.device_labels) == 2 and
                     "STM32F103C8" in dialog.profile_text.get("1.0", "end-1c"))
                if len(dialog.device_labels) < 2:
                    raise AssertionError("Synthetic DFU devices were not shown")
                if "STM32F103C8" not in dialog.profile_text.get("1.0", "end-1c"):
                    raise AssertionError("Local board profile was not loaded")
                if "64K" not in dialog.profile_text.get("1.0", "end-1c"):
                    raise AssertionError("Board Flash metadata was not displayed")
                if "Device ID" in dialog.mcu_text.get("1.0", "end-1c"):
                    raise AssertionError("Device was read before the user selected one")
                if "disabled" not in dialog.read_button.state():
                    raise AssertionError("Read must stay disabled while multiple DFU devices are unselected")

                selected_label = next(label for label in dialog.device_labels
                                      if "123456789ABC" in label and "USB2" in label)
                dialog.device_var.set(selected_label)
                dialog._selection_changed()
                if "disabled" in dialog.read_button.state():
                    raise AssertionError("Choosing USB2 must enable the explicit read action")
                dialog.read_selected()
                pump(studio, lambda: bool(cube_calls) and "Device ID" in
                     dialog.mcu_text.get("1.0", "end-1c"))
                output = dialog.mcu_text.get("1.0", "end-1c")
                if len(cube_calls) != 1 or cube_calls[0][1] != expected_arguments:
                    raise AssertionError("Probe did not target exactly USB2/SN 123456789ABC: %r" % cube_calls)
                if not Path(cube_calls[0][0]).is_file():
                    raise AssertionError("Release CubeProgrammer path was not available")
                for expected in ("USB2", "123456789ABC", "0x0433", "Device ID"):
                    if expected not in output:
                        raise AssertionError("Missing %r in probe result: %s" % (expected, output))
                if len(confirmations) != 1:
                    raise AssertionError("Expected exactly one explicit read confirmation")
                if len(discovered) < 2 or any(item[0] != "stm32" for item in discovered):
                    raise AssertionError("Device discovery was not restricted to the selected STM32 family")
                if any(not item[1] or not Path(item[1]).is_file() for item in discovered):
                    raise AssertionError("Synthetic discovery did not use the release CubeProgrammer")

                dialog.destroy()
                dialog = None
                studio.settings_dialog()
                studio.update()
                candidates = [child for child in studio.winfo_children()
                              if child.winfo_class() == "Toplevel" and "Настройки" in child.title()]
                if not candidates:
                    raise AssertionError("Settings dialog did not open")
                settings_window = candidates[0]
                widgets = list(children_recursive(settings_window))
                labels = [str(widget.cget("text")) for widget in widgets
                          if widget.winfo_class() in ("Label", "TLabel") and "text" in widget.keys()]
                if not any("Лимит кэша проектов" in label for label in labels):
                    raise AssertionError("Settings dialog is missing the project-cache limit")
                spinboxes = [widget for widget in widgets if widget.winfo_class() == "TSpinbox"]
                if not spinboxes or not any(float(widget.cget("from")) == 64.0 and
                                            float(widget.cget("to")) == 65536.0
                                            for widget in spinboxes):
                    raise AssertionError("Settings dialog does not expose the 64..65536 MiB limit")
                if not any(float(widget.get()) == 1024.0 for widget in spinboxes):
                    raise AssertionError("Settings dialog does not show the configured 1024 MiB limit")
                pump(studio, lambda: True, timeout=0.1)
                if tk_errors:
                    raise AssertionError("Tk callback errors: %r" % (tk_errors,))
                print(json.dumps({"result": "PASS", "release": str(release),
                    "profile": settings["fqbn"], "selected": "USB2 / SN 123456789ABC",
                    "device_id": "0x0433", "cube_arguments": expected_arguments,
                    "subprocess_calls": 0, "run_cube_calls": len(cube_calls),
                    "confirmations": len(confirmations), "settings_cache_limit_mib": 1024},
                    ensure_ascii=False))
        finally:
            if settings_window is not None:
                try:
                    settings_window.destroy()
                except Exception:
                    pass
            if dialog is not None:
                try:
                    dialog.destroy()
                except Exception:
                    pass
            if studio is not None:
                try:
                    studio.destroy()
                except Exception:
                    pass


if __name__ == "__main__":
    main()
