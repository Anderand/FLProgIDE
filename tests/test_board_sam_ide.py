import json
import os
import sys
import tempfile
import time
import tkinter as tk
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src' / 'editor'))
import flprog_editor


def _pump(root, predicate, timeout=4):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        root.update()
        if predicate():
            return
        time.sleep(0.02)
    root.update()
    if not predicate():
        raise AssertionError('Timed out waiting for Tk state')


class _Harness(tk.Tk):
    def __init__(self, folder, fqbn):
        super().__init__()
        self.withdraw()
        root = Path(folder)
        self.busy = False
        self.hardware_busy = False
        self.language = 'ru'
        self.work_root = root / 'work'
        self.config_data = {'fqbn': fqbn, 'arduino_cli': str(root / 'arduino-cli.exe'),
                            'cli_config': str(root / 'arduino-cli.json'),
                            'packages_dir': str(root / 'packages'),
                            'sketchbook_dir': str(root / 'sketchbook')}
        self.board_labels = {}
        self.service = SimpleNamespace(running=False, log_dir=root / 'logs' / 'studio')
        self.board_info_dialog = None

    def ensure_idle(self):
        return True

    def board_name(self):
        return self.config_data['fqbn']


class BoardSamIdeTests(unittest.TestCase):
    def _fixture(self, folder):
        root = Path(folder)
        profile = root / 'packages' / 'arduino' / 'hardware' / 'sam' / '1.6.12'
        profile.mkdir(parents=True)
        (profile / 'platform.txt').write_text('name=Arduino SAM\nversion=1.6.12\n', encoding='utf-8')
        (profile / 'boards.txt').write_text(
            'arduino_due_x.name=Arduino Due (Native USB Port)\n'
            'arduino_due_x.upload.tool=bossac\n'
            'arduino_due_x.upload.protocol=sam-ba\n'
            'arduino_due_x.upload.maximum_size=524288\n'
            'arduino_due_x.build.mcu=cortex-m3\n'
            'arduino_due_x.build.extra_flags=-D__SAM3X8E__\n'
            'arduino_due_x.build.variant=arduino_due_x\n'
            'arduino_due_x_dbg.name=Arduino Due (Programming Port)\n'
            'arduino_due_x_dbg.build.mcu=cortex-m3\n'
            'arduino_due_x_dbg.build.extra_flags=-D__SAM3X8E__\n', encoding='utf-8')
        bossac = root / 'packages' / 'arduino' / 'tools' / 'bossac' / '1.6.1-arduino' / 'bossac.exe'
        bossac.parent.mkdir(parents=True)
        bossac.write_bytes(b'test double; never executable')
        (root / 'sketchbook').mkdir()
        (root / 'arduino-cli.exe').write_bytes(b'test double; never executable')
        (root / 'arduino.json').write_text('{}', encoding='utf-8')
        return bossac

    def test_due_info_dialog_selects_and_rechecks_bossa_port_then_shows_report(self):
        with tempfile.TemporaryDirectory(prefix='flprog-appdata-') as appdata, \
             tempfile.TemporaryDirectory(prefix='flprog-sam-') as folder:
            old_appdata = os.environ.get('APPDATA')
            os.environ['APPDATA'] = appdata
            try:
                bossac = self._fixture(folder)
                fqbn = 'arduino:sam:arduino_due_x'
                harness = _Harness(folder, fqbn)
                ports = [
                    {'protocol': 'serial', 'address': 'COM7', 'vid': '2341', 'pid': '003E',
                     'description': 'Arduino Due Native USB'},
                    {'protocol': 'serial', 'address': 'COM8', 'vid': '2341', 'pid': '003D',
                     'description': 'Arduino Due Programming'},
                ]
                seen = []
                # BOSSA 1.6.1-arduino reports the family as ATSAM3X8 (without E).
                report = {'device': 'ATSAM3X8', 'chip_id': '285e0a60',
                          'version': '1.1 test', 'physical_flash_bytes': 524288,
                          'pages': 2048, 'page_size_bytes': 256, 'locked': 'none',
                          'security': 'false'}
                def fake_probe(port, tool):
                    seen.append((port, Path(tool)))
                    return dict(report)
                dialog = None
                try:
                    with patch.object(flprog_editor, 'ROOT', Path(folder)), \
                         patch.object(flprog_editor, 'discover_devices',
                                      side_effect=lambda arch, _prog=None: [dict(item) for item in ports]), \
                         patch.object(flprog_editor, 'probe_sam', side_effect=fake_probe), \
                         patch('board_info_dialog.messagebox.askyesno', return_value=True):
                        dialog = flprog_editor.Studio.show_board_info(harness)
                        _pump(harness, lambda: len(dialog.device_labels) == 2 and
                              'Arduino Due' in dialog.profile_text.get('1.0', 'end'))
                        self.assertEqual(flprog_editor.APP_TITLE, 'FLProg IDE 0.18.12')
                        self.assertEqual(dialog._mode_code(), 'SAM')
                        self.assertEqual(seen, [])
                        self.assertIn('disabled', dialog.read_button.state())
                        selected = next(label for label in dialog.device_labels if 'COM7' in label)
                        dialog.device_var.set(selected)
                        dialog._selection_changed()
                        dialog.read_button.invoke()
                        _pump(harness, lambda: len(seen) == 1 and
                              'ATSAM3X8' in dialog.mcu_text.get('1.0', 'end'))
                        self.assertEqual(seen[0], ('COM7', bossac))
                        self.assertIn('285e0a60', dialog.mcu_text.get('1.0', 'end'))
                        self.assertIn('524288', dialog.mcu_text.get('1.0', 'end'))
                        self.assertIn('Флаг защиты BOSSA: false', dialog.mcu_text.get('1.0', 'end'))
                        self.assertIn('состояние защиты: отключена', dialog.comparison_status.get().casefold())
                        self.assertIn('семейство SAM', dialog.comparison_status.get())
                        self.assertNotIn('совпадает', dialog.comparison_status.get().casefold())

                        selected2 = next(label for label in dialog.device_labels if 'COM8' in label)
                        dialog.device_var.set(selected2)
                        dialog._selection_changed()
                        self.assertIn('Сравнение не выполнено.', dialog.comparison_status.get())
                        dialog.read_button.invoke()
                        _pump(harness, lambda: len(seen) == 2 and
                              'ATSAM3X8' in dialog.mcu_text.get('1.0', 'end'))
                        self.assertEqual([call[0] for call in seen], ['COM7', 'COM8'])

                        # The selected COM must still resolve to the same target immediately before the probe.
                        ports[:] = [dict(ports[0])]
                        dialog.device_var.set(selected2)
                        dialog._selection_changed()
                        dialog.read_button.invoke()
                        _pump(harness, lambda: 'исчезло' in dialog.mcu_text.get('1.0', 'end'))
                        self.assertEqual(len(seen), 2)
                        self.assertIn('Сравнение не выполнено.', dialog.comparison_status.get())
                finally:
                    if dialog is not None:
                        dialog.destroy()
                    harness.destroy()
            finally:
                if old_appdata is None:
                    os.environ.pop('APPDATA', None)
                else:
                    os.environ['APPDATA'] = old_appdata


if __name__ == '__main__':
    unittest.main()
