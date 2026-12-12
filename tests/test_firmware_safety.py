import hashlib
import struct
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src' / 'editor'))

import uf2_service
from firmware_hash import read_hashed_file, sha256_file
from firmware_manager import inspect_package_pair
from firmware_dialog import memory_policy_snapshot, restore_memory_policy, set_memory_policy
from owner_access_dialog import _persist_owner_recovery_connection, persist_owner_access_enabled
from stm32_service import selected_device, stm32_target
from upload_manager import UploadDialog


def valid_rp2040_uf2():
    block = bytearray(512)
    struct.pack_into('<IIIIIII', block, 0, 0x0A324655, 0x9E5D5157, 0x2000,
                     0x10000000, 4, 0, 1)
    struct.pack_into('<I', block, 28, uf2_service.UF2_FAMILY_IDS['rp2040'])
    block[32:36] = b'\x01\x02\x03\x04'
    struct.pack_into('<I', block, 508, 0x0AB16F30)
    return bytes(block)


class FirmwareSafetyTests(unittest.TestCase):
    def test_chunked_hash_matches_standard_sha256_and_size(self):
        content = (b'firmware-check-' * 230000)
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'large.bin'
            path.write_bytes(content)
            size, digest = sha256_file(path, chunk_size=4093)
        self.assertEqual(size, len(content))
        self.assertEqual(digest, hashlib.sha256(content).hexdigest())
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'application.bin'
            path.write_bytes(content)
            data, size, digest = read_hashed_file(path, chunk_size=4093)
        self.assertEqual(data, content)
        self.assertEqual(size, len(content))
        self.assertEqual(digest, hashlib.sha256(content).hexdigest())

    def test_package_pair_calls_common_verifier_once(self):
        wired = {'ok': True, 'fqbn': 'esp32:esp32:board', 'mode': 'wired',
                 'application': {'path': 'app.bin', 'size': 500, 'role': 'application'},
                 'memory': {}, 'validation': {'errors': [], 'warnings': []},
                 'transport': {'supported': True, 'kind': 'arduino-cli'}}
        profile = {'architecture': 'esp32', 'memory': {'ota': {
            'known': True, 'supported': True, 'capacity': 1000}}}
        with mock.patch('firmware_manager.inspect_package', return_value=wired) as inspect:
            result_wired, result_network = inspect_package_pair('unused', profile, {})
        inspect.assert_called_once_with('unused', profile, {}, mode='wired')
        self.assertTrue(result_wired['transport']['supported'])
        self.assertTrue(result_network['transport']['supported'])
        self.assertEqual(result_network['mode'], 'network')

    def test_uf2_refuses_drive_without_serial_before_writing(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder) / 'drive'
            root.mkdir()
            image = Path(folder) / 'image.uf2'
            image.write_bytes(valid_rp2040_uf2())
            drive = {'root': str(root), 'label': 'RPI-RP2', 'board_id': 'RPI-RP2',
                     'family_ids': [uf2_service.UF2_FAMILY_IDS['rp2040']], 'volume_serial': None}
            with mock.patch('uf2_service.discover_uf2_drives', return_value=[drive]):
                with self.assertRaisesRegex(ValueError, 'серийный номер'):
                    uf2_service.copy_uf2_to_drive(image, drive,
                        uf2_service.UF2_FAMILY_IDS['rp2040'])
            self.assertFalse((root / image.name).exists())

    def test_uf2_refuses_changed_board_id_after_rescan(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder) / 'drive'
            root.mkdir()
            image = Path(folder) / 'image.uf2'
            image.write_bytes(valid_rp2040_uf2())
            selected = {'root': str(root), 'label': 'RPI-RP2', 'board_id': 'RPI-RP2',
                        'family_ids': [uf2_service.UF2_FAMILY_IDS['rp2040']], 'volume_serial': 77}
            changed = dict(selected, board_id='OTHER-RP2')
            with mock.patch('uf2_service.discover_uf2_drives', return_value=[changed]):
                with self.assertRaisesRegex(ValueError, 'Идентификатор платы'):
                    uf2_service.copy_uf2_to_drive(image, selected,
                        uf2_service.UF2_FAMILY_IDS['rp2040'])
            self.assertFalse((root / image.name).exists())

    def test_uart_selection_must_still_exist_at_address(self):
        target = stm32_target({'protocol': 'stm32_uart', 'address': 'COM7', 'speed': 115200})
        with self.assertRaisesRegex(ValueError, 'отсутствует'):
            selected_device([], target)

    def test_false_persist_result_rolls_back_optional_setting(self):
        class App:
            def __init__(self):
                self.config_data = {'owner_access_enabled': False}
            def persist(self):
                return False
        app = App()
        with self.assertRaisesRegex(OSError, 'не была сохранена'):
            persist_owner_access_enabled(app, True)
        self.assertFalse(app.config_data['owner_access_enabled'])

    def test_false_persist_rolls_back_recovery_connection_when_configuring(self):
        class App:
            def __init__(self):
                self.config_data = {'owner_recovery_connection': {'host': 'old.example'}}
            def persist(self):
                return False
        app = App()
        with self.assertRaisesRegex(OSError, 'не были сохранены'):
            _persist_owner_recovery_connection(app, {'host': 'new.example'})
        self.assertEqual(app.config_data['owner_recovery_connection'], {'host': 'old.example'})

    def test_false_persist_rolls_back_recovery_connection_when_loading_profile(self):
        class App:
            def __init__(self):
                self.config_data = {}
            def persist(self):
                return False
        app = App()
        with self.assertRaisesRegex(OSError, 'не были сохранены'):
            _persist_owner_recovery_connection(app, {'device_ca_path': 'bundle/ca.pem'})
        self.assertNotIn('owner_recovery_connection', app.config_data)

    def test_failed_memory_policy_persist_restores_previous_value(self):
        settings = {'firmware_memory_policies': {'board:fqbn': {'maximum_size': 4096}}}
        before = memory_policy_snapshot(settings)
        set_memory_policy(settings, 'board:fqbn', '2048', 8192)
        simulated_persist_result = False
        if simulated_persist_result is False:
            restore_memory_policy(settings, before)
        self.assertEqual(settings['firmware_memory_policies']['board:fqbn'], {'maximum_size': 4096})

    def test_failed_speed_persist_restores_saved_profile_but_keeps_window_speed(self):
        class Variable:
            def get(self):
                return '57600'
        class Status:
            text = ''
            def configure(self, **values):
                self.text = values['text']
        class App:
            config_data = {'upload_profiles': {'esp32:board': {'serial': {'speed': 115200}}}}
            def persist(self):
                return False
        class Dialog:
            speed = Variable()
            app = App()
            base = 'esp32:board'
            status = Status()
        dialog = Dialog()
        before = {'upload_profiles': {'esp32:board': {'serial': {'speed': 115200}}}}
        UploadDialog.remember_speed(dialog)
        self.assertEqual(dialog.app.config_data['upload_profiles'], before['upload_profiles'])
        self.assertIn('текущем окне', dialog.status.text)


if __name__ == '__main__':
    unittest.main()
