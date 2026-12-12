import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src' / 'editor'))

from board_probe import (device_key, parse_esptool_report, parse_stm32_report,
                         probe_avr, probe_esp, probe_stm32, resolve_current_device,
                         resolve_esptool_path, parse_bootsel_info,
                         discover_bootsel_targets, probe_bootsel,
                         parse_bossac_report, probe_sam, _bossac_command)


class BoardProbeTests(unittest.TestCase):
    def test_parses_esptool_v5_report_without_inventing_fields(self):
        result = parse_esptool_report(
            'Connected to ESP32-C3 on COM7:\n'
            'Chip type:          ESP32-C3 (QFN32) (revision v0.4)\n'
            'Features:           Wi-Fi, BT 5 (LE), Single Core, 160MHz, Embedded Flash 4MB (XMC)\n'
            'Crystal frequency:  40MHz\n'
            'MAC:                00:11:22:33:44:55\n'
            'Manufacturer: e0\n'
            'Device: 4016\n'
            'Detected flash size: 4MB\n')
        self.assertEqual(result['chip'], 'ESP32-C3 (QFN32)')
        self.assertEqual(result['revision'], 'v0.4')
        self.assertEqual(result['flash_marking'], '4MB (XMC)')
        self.assertEqual(result['flash_manufacturer'], 'e0')
        self.assertEqual(result['flash_device'], '4016')
        self.assertIsNone(parse_esptool_report('Connected to serial').get('mac'))

    def test_esp_command_is_explicit_and_uses_only_no_stub_flash_id(self):
        with tempfile.TemporaryDirectory() as folder:
            exe = Path(folder) / 'esptool.exe'
            exe.write_bytes(b'fake')
            seen = []
            def runner(command, **kwargs):
                seen.append(command)
                return SimpleNamespace(returncode=0, stdout='Chip type: ESP32-C3 (revision v0.4)\n',
                                       stderr='')
            report = probe_esp('COM7', exe, runner=runner)
        self.assertEqual(seen[0][1:], ['--chip', 'auto', '--port', 'COM7', '--no-stub', 'flash-id'])
        self.assertEqual(report['chip'], 'ESP32-C3')

    def test_esptool_resolver_prefers_bundled_and_falls_back_only_to_v5(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder) / 'root'
            packages = Path(folder) / 'packages'
            bundled = root / 'tools' / 'owner-provisioning-tools' / 'esptool.exe'
            v4 = packages / 'esp32' / 'tools' / 'esptool_py' / '4.7.0' / 'esptool.exe'
            v5 = packages / 'esp32' / 'tools' / 'esptool_py' / '5.3.1' / 'esptool.exe'
            for path in (v4, v5, bundled):
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(b'fixture')
            self.assertEqual(resolve_esptool_path(root, packages, 'esp32'), bundled)
            bundled.unlink()
            self.assertEqual(resolve_esptool_path(root, packages, 'esp32'), v5)
            v5.unlink()
            self.assertEqual(resolve_esptool_path(root, packages, 'esp32'), bundled)

    def test_stm32_connect_command_has_no_memory_or_reset_operation(self):
        with tempfile.TemporaryDirectory() as folder:
            exe = Path(folder) / 'STM32_Programmer_CLI.exe'
            exe.write_bytes(b'fake')
            seen = []
            def runner(command, **kwargs):
                seen.append(command)
                return SimpleNamespace(returncode=0,
                    stdout='Device ID : 0x0460\nDevice name : STM32H7xx\nFlash size : 1024 KBytes\n',
                    stderr='')
            report = probe_stm32({'protocol': 'stm32_swd', 'address': '12345678',
                                  'frequency': 1800, 'connect_mode': 'UR'},
                                 {'protocol': 'stm32_swd', 'address': '12345678'},
                                 exe, runner=runner)
        self.assertEqual(seen[0][1:], ['-c', 'port=SWD', 'sn=12345678', 'freq=1800', 'mode=HOTPLUG'])
        self.assertFalse(any(flag in seen[0] for flag in ('-rdu', '-rst', '-w', '-e', '-ob', '-run')))
        self.assertEqual(report['device_id'], '0x0460')

    def test_avr_requires_signature_and_never_uses_memory_write_flags(self):
        with tempfile.TemporaryDirectory() as folder:
            exe, conf = Path(folder) / 'avrdude.exe', Path(folder) / 'avrdude.conf'
            exe.write_bytes(b'fake')
            conf.write_text('', encoding='utf-8')
            seen = []
            def runner(command, **kwargs):
                seen.append(command)
                return SimpleNamespace(returncode=0, stdout='Device signature = 0x1e950f\n', stderr='')
            result = probe_avr('COM3', exe, conf, 'atmega328p', runner=runner)
        self.assertEqual(result['signature'], '1E950F')
        self.assertEqual(seen[0][1:4], ['-n', '-u', '-v'])
        self.assertFalse(any(flag in seen[0] for flag in ('-U', '-e', '-F')))
        with tempfile.TemporaryDirectory() as folder:
            exe, conf = Path(folder) / 'avrdude.exe', Path(folder) / 'avrdude.conf'
            exe.write_bytes(b'fake')
            conf.write_text('', encoding='utf-8')
            with self.assertRaisesRegex(ValueError, 'сигнатуру'):
                probe_avr('COM3', exe, conf, 'atmega328p',
                          runner=lambda *_args, **_kwargs:
                          SimpleNamespace(returncode=0, stdout='avrdude done', stderr=''))

    def test_avr_valid_mismatched_signature_is_reported_even_on_nonzero_exit(self):
        with tempfile.TemporaryDirectory() as folder:
            exe, conf = Path(folder) / 'avrdude.exe', Path(folder) / 'avrdude.conf'
            exe.write_bytes(b'fake')
            conf.write_text('', encoding='utf-8')
            output = ('Device signature = 0x1e950f\n'
                      'Expected signature for ATmega2560 is 1e 98 01\n')
            report = probe_avr('COM3', exe, conf, 'atmega2560',
                runner=lambda *_args, **_kwargs:
                SimpleNamespace(returncode=1, stdout=output, stderr='signature mismatch'))
        self.assertEqual(report['signature'], '1E950F')
        self.assertNotIn('mcu', report)

    def test_avr_invalid_empty_signatures_are_refused(self):
        with tempfile.TemporaryDirectory() as folder:
            exe, conf = Path(folder) / 'avrdude.exe', Path(folder) / 'avrdude.conf'
            exe.write_bytes(b'fake')
            conf.write_text('', encoding='utf-8')
            for signature in ('000000', 'ffffff'):
                with self.assertRaisesRegex(ValueError, 'недостоверную'):
                    probe_avr('COM3', exe, conf, 'atmega328p',
                        runner=lambda *_args, value=signature, **_kwargs:
                        SimpleNamespace(returncode=0,
                            stdout='Device signature = 0x%s' % value, stderr=''))

    def test_bootsel_discovery_reads_bounded_info_and_reports_only_family(self):
        with tempfile.TemporaryDirectory() as folder:
            volume = Path(folder)
            (volume / 'INFO_UF2.TXT').write_text(
                'UF2 Bootloader v3.0\nModel: Raspberry Pi RP2350\nBoard-ID: RP2350\n',
                encoding='utf-8')
            devices = discover_bootsel_targets([volume])
            self.assertEqual(len(devices), 1)
            self.assertEqual(devices[0]['bootsel_family'], 'RP2350')
            self.assertNotIn('flash', devices[0])
            self.assertNotIn('mcu', devices[0])
            with patch('uf2_service._windows_roots', return_value=[devices[0]['address']]), \
                 patch('board_probe._safe_bootsel_info', return_value=(
                    'UF2 Bootloader v3.0\nModel: Raspberry Pi RP2350\nBoard-ID: RP2350\n')):
                identity = probe_bootsel(devices[0])
            self.assertEqual(identity['bootsel_family'], 'RP2350')
            self.assertNotIn('physical_flash_bytes', identity)
            (volume / 'INFO_UF2.TXT').write_text('x' * 16385, encoding='utf-8')
            self.assertEqual(discover_bootsel_targets([volume]), [])
        self.assertIsNone(parse_bootsel_info('Model: Raspberry Pi RP2\nBoard-ID: UNKNOWN'))
        self.assertIsNone(parse_bootsel_info('Model: Raspberry Pi RP2\nBoard-ID: RPI-RP2'))

    def test_parses_real_bossac_info_fields_without_inventing_protection(self):
        report = parse_bossac_report(
            'Device       : ATSAM3X8E\n'
            'Chip ID      : 285e0a60\n'
            'Version      : 1.1 Dec 15 2014 14:12:10\n'
            'Address      : 524288\n'
            'Pages        : 2048\n'
            'Page Size    : 256 bytes\n'
            'Total Size   : 512KB\n'
            'Planes       : 1\n'
            'Lock Regions : 16\n'
            'Locked       : none\n'
            'Security     : false\n'
            'Boot Flash   : true\n'
            'BOD          : true\n'
            'BOR          : true\n'
            'Arduino      : FAST_CHIP_ERASE\n')
        self.assertEqual(report['device'], 'ATSAM3X8E')
        self.assertEqual(report['chip_id'], '285e0a60')
        self.assertEqual(report['physical_flash_bytes'], 512 * 1024)
        self.assertEqual(report['pages'] * report['page_size_bytes'], report['physical_flash_bytes'])
        self.assertEqual(report['security'], 'false')
        self.assertEqual(report['locked'], 'none')
        self.assertEqual(report['capabilities'], 'FAST_CHIP_ERASE')
        absent = parse_bossac_report('Device : ATSAM3X8E\nChip ID : 285e0a60\n')
        self.assertIsNone(absent['security'])
        self.assertIsNone(absent['physical_flash_bytes'])

    def test_bossac_due_short_device_identifier_is_preserved_verbatim(self):
        report = parse_bossac_report(
            'Device       : ATSAM3X8\n'
            'Chip ID      : 285e0a60\n'
            'Total Size   : 512KB\n')
        self.assertEqual(report['device'], 'ATSAM3X8')
        self.assertEqual(report['physical_flash_bytes'], 512 * 1024)

    def test_bossac_invocation_is_exactly_explicit_port_and_info(self):
        self.assertEqual(_bossac_command('bossac.exe', 'COM7'),
                         ['bossac.exe', '--port=COM7', '--info'])
        with self.assertRaisesRegex(ValueError, 'явный COM-порт'):
            _bossac_command('bossac.exe', 'auto')
        with tempfile.TemporaryDirectory() as folder:
            executable = Path(folder) / 'bossac.exe'
            executable.write_bytes(b'fixture')
            seen = []
            output = ('Device       : ATSAM3X8E\nChip ID      : 285e0a60\n'
                      'Page Size    : 256 bytes\nTotal Size   : 512KB\n')
            def runner(command, **kwargs):
                seen.append((command, kwargs))
                return SimpleNamespace(returncode=0, stdout=output, stderr='')
            result = probe_sam('COM7', executable, runner=runner)
        self.assertEqual(seen[0][0], [str(executable), '--port=COM7', '--info'])
        self.assertEqual(seen[0][1]['timeout'], 12)
        self.assertEqual(result['device'], 'ATSAM3X8E')
        self.assertEqual(result['physical_flash_bytes'], 512 * 1024)

    def test_bossac_failure_or_incomplete_info_is_rejected(self):
        with tempfile.TemporaryDirectory() as folder:
            executable = Path(folder) / 'bossac.exe'
            executable.write_bytes(b'fixture')
            with self.assertRaisesRegex(ValueError, 'не вернул модель'):
                probe_sam('COM7', executable,
                    runner=lambda *_args, **_kwargs:
                    SimpleNamespace(returncode=0, stdout='No info', stderr=''))
            with self.assertRaisesRegex(ValueError, 'SAM-BA error'):
                probe_sam('COM7', executable,
                    runner=lambda *_args, **_kwargs:
                    SimpleNamespace(returncode=1, stdout='', stderr='SAM-BA error'))
            with self.assertRaisesRegex(ValueError, 'Не найден штатный bossac'):
                probe_sam('COM7', Path(folder) / 'missing.exe', runner=lambda *_a, **_k: None)

    def test_device_selection_is_revalidated_by_key(self):
        item = {'protocol': 'serial', 'address': 'COM7', 'vid': '303A', 'pid': '1001'}
        self.assertEqual(resolve_current_device([dict(item)], device_key(item)), item)
        with self.assertRaisesRegex(ValueError, 'исчезло'):
            resolve_current_device([], device_key(item))
        with self.assertRaisesRegex(ValueError, 'неоднозначно'):
            resolve_current_device([item, dict(item)], device_key(item))

    def test_bootsel_key_includes_family_and_board_id(self):
        rp2040 = {'protocol': 'rp_bootsel', 'address': 'D:\\',
                  'bootsel_family': 'RP2040', 'board_id': 'RPI-RP2'}
        rp2350 = dict(rp2040, bootsel_family='RP2350', board_id='RP2350')
        self.assertNotEqual(device_key(rp2040), device_key(rp2350))
        with self.assertRaisesRegex(ValueError, 'исчезло'):
            resolve_current_device([rp2350], device_key(rp2040))

    def test_stm32_report_parses_only_reported_fields(self):
        self.assertEqual(parse_stm32_report('Device ID: 0x0460\nFlash size: 1024 KBytes\n'),
                         {'device_id': '0x0460', 'name': None, 'flash': '1024 KBytes', 'uid': None})


if __name__ == '__main__':
    unittest.main()
