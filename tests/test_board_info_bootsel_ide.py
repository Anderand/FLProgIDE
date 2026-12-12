import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import sys
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src' / 'editor'))
import board_probe
import flprog_editor
import uf2_service


class _DialogCapture:
    def __init__(self, _parent, fqbn, _language, profile=None, device_loader=None):
        self.fqbn = fqbn
        self.profile = profile
        self.device_loader = device_loader
        self.on_probe = None

    def _selection_changed(self):
        pass

    def load_profile(self, loader):
        self.profile_loader = loader


class BoardInfoBootselIntegrationTests(unittest.TestCase):
    def test_bootsel_lists_and_reads_only_after_explicit_family_request(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            rp2040 = root / 'RP2'
            rp2350 = root / 'RP2350'
            rp2040.mkdir()
            rp2350.mkdir()
            (rp2040 / 'INFO_UF2.TXT').write_text(
                'UF2 Bootloader v1\nBoard-ID: RPI-RP2\nModel: Raspberry Pi RP2\n', encoding='utf-8')
            (rp2350 / 'INFO_UF2.TXT').write_text(
                'UF2 Bootloader v1\nBoard-ID: RP2350\nModel: Raspberry Pi RP2350\n', encoding='utf-8')
            targets = [rp2040, rp2350]
            calls = []

            def synthetic_local_discovery():
                calls.append('discover')
                return board_probe.discover_bootsel_targets(roots=targets)

            safe_temp_read = board_probe._safe_bootsel_info

            harness = SimpleNamespace(
                ensure_idle=lambda: True,
                config_data={'fqbn': 'rp2040:rp2040:rpipico', 'arduino_cli': 'unused',
                             'cli_config': 'unused', 'packages_dir': str(root / 'packages'),
                             'sketchbook_dir': str(root / 'sketchbook')},
                board_labels={}, board_name=lambda: 'RP2040', language='en',
                busy=False, hardware_busy=False,
                service=SimpleNamespace(running=False, log_dir=root / 'logs'),
                work_root=root / 'app-data', board_info_dialog=None)

            with patch.object(flprog_editor, 'BoardInfoDialog', _DialogCapture), \
                    patch.object(flprog_editor, 'discover_bootsel_targets',
                                 side_effect=synthetic_local_discovery), \
                    patch.object(flprog_editor, 'discover_devices',
                                 side_effect=AssertionError('physical device discovery is forbidden in this test')), \
                    patch.object(flprog_editor, 'UploadPortLock',
                                 side_effect=AssertionError('BOOTSEL read must not acquire an upload lock')), \
                    patch.object(uf2_service, '_windows_roots', return_value=[str(path) for path in targets]), \
                    patch.object(board_probe, '_safe_bootsel_info',
                                 side_effect=lambda path, explicit=False: safe_temp_read(path, explicit=True)):
                dialog = flprog_editor.Studio.show_board_info(harness)
                self.assertEqual(calls, [])  # Opening an RP profile never scans mounted volumes.
                rp2_targets = dialog.device_loader('RP2040')
                self.assertEqual(calls, ['discover'])
                self.assertEqual(len(rp2_targets), 1)
                self.assertEqual(rp2_targets[0]['bootsel_family'], 'RP2040')
                key = flprog_editor.device_key(rp2_targets[0])
                report = dialog.on_probe(key, 'RP2040')
                self.assertEqual(report['bootsel_family'], 'RP2040')
                self.assertEqual(report['adapter']['address'], str(rp2040))
                self.assertNotIn('physical_flash_bytes', report)
                rp2350_targets = dialog.device_loader('RP2350')
                self.assertEqual([item['bootsel_family'] for item in rp2350_targets], ['RP2350'])
                self.assertEqual((rp2040 / 'INFO_UF2.TXT').read_text(encoding='utf-8'),
                    'UF2 Bootloader v1\nBoard-ID: RPI-RP2\nModel: Raspberry Pi RP2\n')
                self.assertEqual((rp2350 / 'INFO_UF2.TXT').read_text(encoding='utf-8'),
                    'UF2 Bootloader v1\nBoard-ID: RP2350\nModel: Raspberry Pi RP2350\n')


if __name__ == '__main__':
    unittest.main()
