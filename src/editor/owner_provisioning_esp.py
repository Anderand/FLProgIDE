"""Explicit-port ESP32/ESP32-C3 provisioning runner.

The runner does no work when imported or constructed. All commands are bound
to one caller-selected serial port and use no-reset policies. Fuse writes are
one-shot: an unknown result raises and is never retried.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile

try:
    from .owner_provisioning_install import InstallError, _hash_file, _private_temp_bytes
except (ImportError, ValueError):
    from owner_provisioning_install import InstallError, _hash_file, _private_temp_bytes


_MCU = {'esp32': 'esp32', 'esp32c3': 'esp32c3'}
_FLASH = 4 * 1024 * 1024
_UART_BAUD = 115200
_FULL_FLASH_READ_TIMEOUT = 900
_ESPSECURE_SHA256 = '15c75dc41f427405df2228d0ddcd8b6c8ef79364eeaa51ce70a0e203ac4d769d'
_TOOL_SHA256 = {
    'esptool': 'a939e28fe2fbb53e65e46f0246a4d71b9fd6c052ef0e046182df4a4fe8bec946',
    'efuse': '79ea8f7e3d86b09d815068625d4e670f92feca4e91c1a070eebc00f638b09445',
}
_ROLES = {
    'esp32': (('esp_bootloader', 0x1000, 0xF000), ('esp_partition_table', 0x10000, 0x1000),
              ('esp_otadata', 0x14000, 0x2000), ('esp_app', 0x20000, 0x100000),
              ('esp_config', 0x1C000, 0x4000)),
    'esp32c3': (('esp_bootloader', 0, 0x10000), ('esp_partition_table', 0x10000, 0x1000),
                ('esp_otadata', 0x14000, 0x2000), ('esp_app', 0x20000, 0x100000),
                ('esp_config', 0x1C000, 0x4000)),
}


def _parse_fuses(output, mcu):
    """Parse the vendor's structured ``summary --format json`` output."""
    names = (('ABS_DONE_0', 'ABS_DONE_1', 'CODING_SCHEME', 'FLASH_CRYPT_CNT', 'FLASH_CRYPT_CONFIG', 'BLOCK1', 'BLOCK2',
              'DISABLE_DL_ENCRYPT', 'DISABLE_DL_DECRYPT', 'JTAG_DISABLE', 'UART_DOWNLOAD_DIS',
              'DIS_CACHE', 'DISABLE_DL_CACHE', 'CONSOLE_DEBUG_DISABLE', 'WR_DIS', 'RD_DIS') if mcu == 'esp32' else
             ('SECURE_BOOT_EN', 'SPI_BOOT_CRYPT_CNT', 'BLOCK_KEY0', 'BLOCK_KEY1', 'BLOCK_KEY2',
              'BLOCK_KEY3', 'BLOCK_KEY4', 'BLOCK_KEY5', 'KEY_PURPOSE_0', 'KEY_PURPOSE_1',
              'KEY_PURPOSE_2', 'KEY_PURPOSE_3', 'KEY_PURPOSE_4', 'KEY_PURPOSE_5',
              'SECURE_BOOT_KEY_REVOKE0',
              'DIS_DOWNLOAD_MANUAL_ENCRYPT', 'DIS_DOWNLOAD_MODE', 'ENABLE_SECURITY_DOWNLOAD',
              'DIS_PAD_JTAG', 'DIS_USB_JTAG', 'DIS_ICACHE', 'DIS_DOWNLOAD_ICACHE', 'DIS_DIRECT_BOOT', 'SOFT_DIS_JTAG',
              'SECURE_BOOT_KEY_REVOKE1', 'SECURE_BOOT_KEY_REVOKE2', 'WR_DIS', 'RD_DIS'))
    start = output.find('{')
    if start < 0:
        raise InstallError('Vendor fuse summary is not structured JSON.', 'probe_incomplete')
    try:
        document = json.loads(output[start:])
    except (ValueError, TypeError):
        raise InstallError('Vendor fuse summary is malformed.', 'probe_incomplete')
    if not isinstance(document, dict):
        raise InstallError('Vendor fuse summary is malformed.', 'probe_incomplete')
    parsed = {}
    for name in names:
        record = document.get(name)
        if not isinstance(record, dict) or not isinstance(record.get('raw_value'), str):
            raise InstallError('Vendor fuse summary is incomplete or ambiguous.', 'probe_incomplete')
        parsed[name] = record
    return parsed


def _as_bool(value):
    raw = value.get('value') if isinstance(value, dict) else value
    low = str(raw).lower()
    if low in ('true', '1', 'enabled', 'yes'):
        return True
    if low in ('false', '0', 'disabled', 'no'):
        return False
    if isinstance(value, dict) and isinstance(value.get('raw_value'), str):
        try:
            number = int(value['raw_value'], 0)
            if number in (0, 1):
                return bool(number)
        except ValueError:
            pass
    raise InstallError('Vendor fuse value is not a recognized boolean.', 'probe_incomplete')


def _matches_sbv2_digest(raw_value, expected_digest):
    """Compare canonical big-endian eFuse JSON value to exact SHA-256 bytes."""
    if not isinstance(expected_digest, bytes) or len(expected_digest) != 32:
        return False
    try:
        actual = int(raw_value, 0).to_bytes(32, 'big')
    except (TypeError, ValueError, OverflowError):
        return False
    return actual == expected_digest


def _parse_chip_revision(output, mcu):
    """Return revision only when the vendor output proves the exact chip family."""
    upper = output.upper()
    if mcu == 'esp32':
        classic = re.search(r'\bESP32-(?:D0WD[A-Z0-9-]*|PICO[A-Z0-9-]*|V3[A-Z0-9-]*|U4WDH[A-Z0-9-]*)\b', upper)
        if not classic:
            raise InstallError('ROM probe did not prove the exact classic ESP32 model.', 'probe_incomplete')
    elif mcu == 'esp32c3':
        if not re.search(r'\bESP32-C3\b', upper):
            raise InstallError('ROM probe did not prove the exact ESP32-C3 model.', 'probe_incomplete')
    else:
        raise InstallError('ESP target is outside the reviewed model allowlist.', 'unsupported_target')
    match = re.search(r'(?:revision|rev)\s*[:=]?\s*v?([0-9]+(?:\.[0-9]+)?)', output, re.I)
    if not match:
        raise InstallError('ROM probe did not report silicon revision.', 'probe_incomplete')
    revision = tuple(int(part) for part in match.group(1).split('.'))
    if mcu == 'esp32' and revision < (3, 0):
        raise InstallError('ESP32 silicon revision is below the recovery profile minimum.', 'unsupported_revision')
    if mcu == 'esp32c3' and (revision < (0, 3) or revision > (1, 99)):
        raise InstallError('ESP32-C3 silicon revision is outside the reviewed 0.3–1.99 range.', 'unsupported_revision')
    return revision


class EspProvisioningRunner:
    """Portable esptool/espefuse runner for exact ESP32 and ESP32-C3 targets."""

    def __init__(self, asset_root=None, *, tools_root=None, command_runner=None):
        root = Path(__file__).resolve().parents[2]
        self.tools_root = Path(tools_root) if tools_root else root / 'tools' / 'owner-provisioning-tools'
        self.esptool = self.tools_root / 'esptool.exe'
        self.espefuse = self.tools_root / 'espefuse.exe'
        self.espsecure = self.tools_root / 'espsecure.exe'
        self.asset_root = Path(asset_root).resolve() if asset_root else None
        self._command_runner = command_runner
        self._security_started = False
        self._erased = False
        self._written_roles = set()
        self._stage = 'flash'

    def _endpoint(self, endpoint, expected_mcu):
        if not isinstance(endpoint, dict) or endpoint.get('protocol') != 'esp_rom':
            raise InstallError('ESP runner requires explicit esp_rom transport.', 'wrong_transport')
        port = endpoint.get('address')
        if not isinstance(port, str) or not re.fullmatch(r'COM[1-9][0-9]{0,3}', port, re.I):
            raise InstallError('Укажите один явный COM-порт; поиск устройств отключён.', 'invalid_endpoint')
        if expected_mcu not in _MCU:
            raise InstallError('ESP runner supports only ESP32 and ESP32-C3.', 'unsupported_target')
        return port.upper(), expected_mcu

    def _run(self, tool, endpoint, mcu, args, timeout=180, *, allow_stub=False):
        port, _ = self._endpoint(endpoint, mcu)
        binary = self.espefuse if tool == 'efuse' else self.esptool
        if not binary.is_file() or _hash_file(binary) != _TOOL_SHA256[tool]:
            raise InstallError('Pinned Espressif provisioning tool is missing or changed.', 'tool_integrity_failed')
        # Synchronize with a manually entered ROM bootloader without toggling
        # reset. Each command remains bound to the caller's explicit COM port.
        cmd = [str(binary), '--chip', mcu, '--port', port, '--baud', str(_UART_BAUD),
               '--before', 'no-reset', '--after', 'no-reset']
        if tool == 'efuse':
            # The shared installer reaches execute only after explicit user
            # confirmations. Vendor prompts must never block its executor.
            cmd.append('--do-not-confirm')
        cmd.extend(list(args))
        if tool == 'esptool' and allow_stub:
            if self._security_started:
                raise InstallError('RAM stub use is forbidden after protection eFuse programming begins.', 'stub_after_protection')
        elif tool == 'esptool':
            cmd[1:1] = ['--no-stub']
        try:
            if self._command_runner:
                result = self._command_runner(cmd, timeout)
            else:
                result = subprocess.run(cmd, capture_output=True, text=True, errors='replace', timeout=timeout,
                    cwd=str(self.tools_root), creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise InstallError('ESP vendor command outcome is unknown; it will not be retried.', 'vendor_tool_unknown') from exc
        output = (getattr(result, 'stdout', '') or '') + '\n' + (getattr(result, 'stderr', '') or '')
        if getattr(result, 'returncode', 1) != 0 or re.search(r'(^|\n)\s*(?:ERROR|Error):', output):
            raise InstallError('ESP vendor command failed; it will not be retried.', 'vendor_tool_failed')
        return output

    def _fuse_summary(self, endpoint, mcu):
        return _parse_fuses(self._run('efuse', endpoint, mcu, ['summary', '--format', 'json']), mcu)

    def check_identity(self, endpoint, expected_mcu, expected_hardware_id):
        """Re-read the hardware-bound factory MAC before an irreversible step."""
        output = self._run('esptool', endpoint, expected_mcu, ['read-mac'], timeout=60)
        mac = re.search(r'\b([0-9a-f]{2}(?::[0-9a-f]{2}){5})\b', output, re.I)
        if not mac:
            raise InstallError('ESP identity check did not return a factory MAC.', 'probe_incomplete')
        identity = hashlib.sha256(b'FLP2-ESP-DEVICE-ID-v1' + bytes.fromhex(mac.group(1).replace(':', ''))).hexdigest()
        return {'hardware_id': identity, 'matches': identity.casefold() == str(expected_hardware_id).casefold()}

    def probe(self, endpoint, expected_mcu, expected_flash_size):
        if self._security_started:
            raise InstallError('Full target probe is forbidden after protection eFuse programming begins.', 'probe_after_protection')
        _, mcu = self._endpoint(endpoint, expected_mcu)
        if expected_flash_size != _FLASH:
            raise InstallError('ESP recovery requires exactly 4 MiB flash.', 'target_mismatch')
        chip = self._run('esptool', endpoint, mcu, ['chip-id'], timeout=60)
        flash = self._run('esptool', endpoint, mcu, ['flash-id'], timeout=60)
        mac_out = self._run('esptool', endpoint, mcu, ['read-mac'], timeout=60)
        size_match = re.search(r'(?:Detected flash size|Flash size)\s*[:=]\s*4\s*MB', flash, re.I)
        mac_match = re.search(r'\b([0-9a-f]{2}(?::[0-9a-f]{2}){5})\b', mac_out, re.I)
        if not size_match or not mac_match:
            raise InstallError('ROM probe did not prove exact MCU, MAC, and 4 MiB flash.', 'probe_incomplete')
        rev = _parse_chip_revision(chip, mcu)
        fuses = self._fuse_summary(endpoint, mcu)
        if mcu == 'esp32':
            secure = _as_bool(fuses['ABS_DONE_1']); cnt = int(fuses['FLASH_CRYPT_CNT']['raw_value'], 0)
            coding = int(fuses['CODING_SCHEME']['raw_value'], 0)
            fe = bool(bin(cnt).count('1') & 1)
            key_free = int(fuses['BLOCK1']['raw_value'], 0) == 0 and fuses['BLOCK1']['readable'] and fuses['BLOCK1']['writeable']
            digest_free = int(fuses['BLOCK2']['raw_value'], 0) == 0 and fuses['BLOCK2']['readable'] and fuses['BLOCK2']['writeable']
            rd = int(fuses['RD_DIS']['raw_value'], 0); wr = int(fuses['WR_DIS']['raw_value'], 0)
            checks = {'secure_boot_disabled': not secure, 'flash_encryption_disabled': not fe,
                'key_slots_unused': key_free and digest_free,
                'critical_efuses_unlocked': rd == 0 and wr == 0,
                'rom_download_unlocked': not _as_bool(fuses['UART_DOWNLOAD_DIS']),
                'jtag_unlocked': not _as_bool(fuses['JTAG_DISABLE']),
                'release_fuses_clear': not (_as_bool(fuses['DISABLE_DL_ENCRYPT']) or _as_bool(fuses['DISABLE_DL_DECRYPT']) or
                    _as_bool(fuses['DISABLE_DL_CACHE']) or _as_bool(fuses['DIS_CACHE'])),
                'efuse_layout_supported': not _as_bool(fuses['ABS_DONE_0']) and coding in (0, 3),
                'normal_cache_enabled': not _as_bool(fuses['DIS_CACHE']),
                'download_cache_control_clear': not _as_bool(fuses['DISABLE_DL_CACHE']),
                'flash_key_write_protect_clear': wr == 0,
                'secure_boot_digest_write_protect_clear': wr == 0}
        else:
            secure = _as_bool(fuses['SECURE_BOOT_EN'])
            cnt = int(fuses['SPI_BOOT_CRYPT_CNT']['raw_value'], 0)
            fe = bool(bin(cnt).count('1') & 1)
            unused_keys = all(int(fuses['BLOCK_KEY%d' % i]['raw_value'], 0) == 0 and
                fuses['BLOCK_KEY%d' % i]['readable'] and fuses['BLOCK_KEY%d' % i]['writeable'] for i in range(6))
            rd = int(fuses['RD_DIS']['raw_value'], 0); wr = int(fuses['WR_DIS']['raw_value'], 0)
            checks = {'secure_boot_disabled': not secure, 'flash_encryption_disabled': not fe,
                'key_slots_unused': unused_keys and all(fuses['KEY_PURPOSE_%d' % i]['value'] == 'USER' for i in range(6)) and
                    int(fuses['SECURE_BOOT_KEY_REVOKE0']['raw_value'], 0) == 0,
                'critical_efuses_unlocked': rd == 0 and wr == 0,
                'rom_download_unlocked': not _as_bool(fuses['DIS_DOWNLOAD_MODE']),
                'jtag_unlocked': not (_as_bool(fuses['DIS_PAD_JTAG']) or _as_bool(fuses['DIS_USB_JTAG']) or int(fuses['SOFT_DIS_JTAG']['raw_value'], 0)),
                'release_fuses_clear': not (_as_bool(fuses['DIS_DOWNLOAD_MANUAL_ENCRYPT']) or _as_bool(fuses['ENABLE_SECURITY_DOWNLOAD']) or
                    _as_bool(fuses['DIS_DOWNLOAD_ICACHE']) or _as_bool(fuses['DIS_ICACHE'])),
                'efuse_layout_supported': int(fuses['SECURE_BOOT_KEY_REVOKE0']['raw_value'], 0) == 0,
                'normal_cache_enabled': not _as_bool(fuses['DIS_ICACHE']),
                'download_cache_control_clear': not _as_bool(fuses['DIS_DOWNLOAD_ICACHE']),
                'flash_key_write_protect_clear': wr == 0,
                'secure_boot_digest_write_protect_clear': wr == 0}
        raw_mac = bytes.fromhex(mac_match.group(1).replace(':', ''))
        hardware_id = hashlib.sha256(b'FLP2-ESP-DEVICE-ID-v1' + raw_mac).hexdigest()
        fresh = all(value is True for value in checks.values())
        return {'hardware_id': hardware_id, 'mcu': mcu, 'flash_size': _FLASH,
            'revision': '.'.join(str(x) for x in rev), 'protection': checks, 'fresh_unprovisioned': fresh}

    def execute(self, endpoint, step, bundle):
        mcu = bundle.get('manifest', {}).get('profile', {}).get('mcu')
        self._endpoint(endpoint, mcu)
        kind = step.get('kind')
        if kind == 'erase_range':
            if self._stage != 'flash' or self._erased:
                raise InstallError('ESP full erase is allowed once, before writing reviewed assets.', 'step_order_invalid')
            if self._security_started:
                raise InstallError('Flash erase is forbidden after protection eFuse programming begins.', 'step_order_invalid')
            if step.get('range') != {'address': 0, 'size': _FLASH}:
                raise InstallError('ESP erase request differs from the exact 4 MiB profile range.', 'invalid_step')
            self._run('esptool', endpoint, mcu, ['erase-flash'], timeout=300, allow_stub=True)
            self._erased = True
            return {'operation': 'erase', 'flash_size': _FLASH}
        if kind == 'write_flash_encrypted_ciphertext':
            return self._write_roles(endpoint, mcu, step.get('segments', ()), bundle)
        if kind == 'write_encrypted_partition':
            return self._write_roles(endpoint, mcu, [step.get('segment', {})], bundle)
        if kind == 'burn_flash_encryption_key':
            required_roles = {'esp_bootloader', 'esp_partition_table', 'esp_otadata', 'esp_app', 'esp_config'}
            if not self._erased or self._written_roles != required_roles or self._stage != 'flash':
                raise InstallError('ESP encrypted image write/readback must finish after erase and before eFuses.', 'step_order_invalid')
            values = step.get('values', {})
            expected = {'block': 'BLOCK1', 'purpose': 'flash_encryption'} if mcu == 'esp32' else {'block': 'BLOCK_KEY0', 'purpose': 'XTS_AES_128_KEY'}
            if values != expected:
                raise InstallError('Flash Encryption key-slot request differs from the reviewed MCU policy.', 'invalid_step')
            key = bytes.fromhex(bundle['secrets']['esp_flash_encryption_key_hex']) if 'esp_flash_encryption_key_hex' in bundle['secrets'] else __import__('base64').b64decode(bundle['secrets']['esp_flash_encryption_key'], validate=True)
            with _private_temp_bytes(key) as key_path:
                if mcu == 'esp32':
                    self._run('efuse', endpoint, mcu, ['burn-key', 'flash_encryption', str(key_path)])
                else:
                    self._run('efuse', endpoint, mcu, ['burn-key', values['block'], str(key_path), values['purpose']])
            self._security_started = True
            self._stage = 'key'
            return {'operation': 'flash_key_burned'}
        if kind == 'enable_flash_encryption_release':
            if self._stage != 'key':
                raise InstallError('Flash Encryption release must follow verified key-slot programming.', 'step_order_invalid')
            values = step.get('values', {})
            if mcu == 'esp32':
                expected = {'FLASH_CRYPT_CONFIG': 15, 'FLASH_CRYPT_CNT': 127, 'DISABLE_DL_CACHE': 1,
                    'DISABLE_DL_ENCRYPT': 1, 'DISABLE_DL_DECRYPT': 1, 'write_protect_efuses': []}
            else:
                expected = {'SPI_BOOT_CRYPT_CNT': 7, 'DIS_DOWNLOAD_MANUAL_ENCRYPT': 1,
                    'DIS_DOWNLOAD_ICACHE': 1, 'write_protect_efuses': ['SPI_BOOT_CRYPT_CNT']}
            if values != expected:
                raise InstallError('Flash Encryption eFuse values differ from the reviewed MCU policy.', 'invalid_step')
            burns = {key: value for key, value in values.items() if key != 'write_protect_efuses'}
            args = ['burn-efuse']
            for fuse, value in burns.items(): args.extend([fuse, str(value)])
            self._run('efuse', endpoint, mcu, args)
            if values['write_protect_efuses']:
                self._run('efuse', endpoint, mcu, ['write-protect-efuse'] + list(values['write_protect_efuses']))
            self._stage = 'flash_encryption'
            return {'operation': 'flash_encryption_enabled'}
        if kind == 'burn_secure_boot_digest':
            if self._stage != 'flash_encryption':
                raise InstallError('Secure Boot digest programming must follow Flash Encryption release.', 'step_order_invalid')
            values = step.get('values', {})
            expected = {'key_block': 'BLOCK2', 'key_purpose': 'secure_boot_v2', 'read_protect': False} if mcu == 'esp32' else {
                'key_block': 'BLOCK_KEY1', 'key_purpose': 'SECURE_BOOT_DIGEST0', 'read_protect': False}
            if values != expected:
                raise InstallError('Secure Boot digest slot request differs from the reviewed MCU policy.', 'invalid_step')
            public_pem = __import__('base64').b64decode(bundle['entries']['esp-secureboot-public.pem'], validate=True)
            self._validate_espsecure()
            with _private_temp_bytes(public_pem) as key_path:
                if mcu == 'esp32':
                    self._run('efuse', endpoint, mcu, ['burn-key-digest', str(key_path)])
                else:
                    self._run('efuse', endpoint, mcu, ['burn-key-digest', values['key_block'], str(key_path), values['key_purpose'], '--no-read-protect'])
            self._stage = 'digest'
            return {'operation': 'secure_boot_digest_burned'}
        if kind == 'enable_secure_boot_v2':
            if self._stage != 'digest':
                raise InstallError('Secure Boot enable must follow digest programming.', 'step_order_invalid')
            values = step.get('values', {})
            expected = {'ABS_DONE_1': 1} if mcu == 'esp32' else {'SECURE_BOOT_EN': 1}
            if values != expected:
                raise InstallError('Secure Boot eFuse values differ from the reviewed MCU policy.', 'invalid_step')
            args = ['burn-efuse']
            for fuse, value in expected.items():
                # The ESP32 vendor CLI names this bit JTAG_DISABLE.
                args.extend(['JTAG_DISABLE' if fuse == 'DISABLE_JTAG' else fuse, str(value)])
            self._run('efuse', endpoint, mcu, args)
            self._stage = 'secure_boot'
            return {'operation': 'secure_boot_enabled'}
        if kind == 'lock_security_fuses':
            if self._stage != 'secure_boot':
                raise InstallError('Security locks must follow Secure Boot enable.', 'step_order_invalid')
            values = step.get('values', {})
            if mcu == 'esp32':
                expected = {'burn_efuses': {'JTAG_DISABLE': 1, 'CONSOLE_DEBUG_DISABLE': 1},
                            'write_protect_efuses': ['RD_DIS', 'DIS_CACHE']}
                if values != expected:
                    raise InstallError('ESP32 eFuse lock values differ from the reviewed policy.', 'invalid_step')
            else:
                expected = {'burn_efuses': {'DIS_DIRECT_BOOT': 1, 'DIS_PAD_JTAG': 1, 'DIS_USB_JTAG': 1,
                    'SOFT_DIS_JTAG': 7, 'SECURE_BOOT_KEY_REVOKE1': 1, 'SECURE_BOOT_KEY_REVOKE2': 1},
                    'write_protect_efuses': ['RD_DIS', 'DIS_ICACHE']}
                if values != expected:
                    raise InstallError('ESP32-C3 eFuse lock values differ from the reviewed policy.', 'invalid_step')
            burns = values['burn_efuses']; args = ['burn-efuse']
            for fuse, value in burns.items(): args.extend([fuse, str(value)])
            self._run('efuse', endpoint, mcu, args)
            self._run('efuse', endpoint, mcu, ['write-protect-efuse'] + list(values['write_protect_efuses']))
            self._stage = 'locked'
            return {'operation': 'security_fuses_locked'}
        if kind == 'terminal_rom_download_policy':
            if self._stage != 'locked':
                raise InstallError('Terminal ROM policy must be the last irreversible eFuse step.', 'step_order_invalid')
            values = step.get('values', {})
            fuse = 'UART_DOWNLOAD_DIS' if mcu == 'esp32' else 'ENABLE_SECURITY_DOWNLOAD'
            if values != {'efuse': fuse, 'value': 1}:
                raise InstallError('Terminal ROM policy differs from the reviewed MCU allowlist.', 'invalid_step')
            self._run('efuse', endpoint, mcu, ['burn-efuse', fuse, '1'])
            if mcu == 'esp32':
                self._stage = 'terminal'
                return {'operation': 'terminal_rom_policy_applied', 'reset_performed': False,
                        'verification_pending': True, 'terminal_policy_verified': False}
            verified = _as_bool(self._fuse_summary(endpoint, mcu)['ENABLE_SECURITY_DOWNLOAD'])
            self._stage = 'terminal'
            return {'operation': 'terminal_rom_policy_applied', 'reset_performed': False,
                    'verification_pending': not verified, 'terminal_policy_verified': verified}
        raise InstallError('ESP runner does not implement this reviewed step.', 'unsupported_step')

    def _write_roles(self, endpoint, mcu, segments, bundle):
        if self._security_started or not self._erased or self._stage != 'flash':
            raise InstallError('Flash image writes are allowed only after full erase and before eFuse programming.', 'step_order_invalid')
        records = bundle.get('manifest', {}).get('assets', {})
        writes = []
        allowed = {role: (address, maximum) for role, address, maximum in _ROLES[mcu]}
        for segment in segments:
            role = segment.get('role')
            if role not in allowed or role not in records:
                raise InstallError('ESP segment role is not allowlisted.', 'asset_missing')
            address, maximum = allowed[role]
            record = records[role]
            if segment.get('address') != address or segment.get('maximum') != maximum or record.get('address') != address:
                raise InstallError('ESP segment address differs from the fixed profile.', 'asset_mismatch')
            if role == 'esp_config':
                payload = bytes(bundle.get('config', b''))
                if not payload or len(payload) != record.get('size') or hashlib.sha256(payload).hexdigest() != record.get('sha256'):
                    raise InstallError('Authenticated encrypted OACFG2 payload does not match its manifest.', 'asset_tampered')
                if not record.get('encrypted') or record.get('signature') != 'secure_boot_v2_verified':
                    raise InstallError('ESP configuration lacks a verified native signature/encryption record.', 'asset_mismatch')
                with _private_temp_bytes(payload) as path:
                    self._write_readback(endpoint, mcu, address, path, payload)
            else:
                if not self.asset_root:
                    raise InstallError('ESP firmware asset root is required.', 'asset_missing')
                path = (self.asset_root / record['file']).resolve(strict=True)
                if self.asset_root not in path.parents or path.name != record['file'] or _hash_file(path) != record.get('sha256'):
                    raise InstallError('ESP encrypted asset failed its path or hash check.', 'asset_tampered')
                self._write_readback(endpoint, mcu, address, path, path.read_bytes())
            writes.append(role)
            self._written_roles.add(role)
        return {'operation': 'ciphertext_write', 'verified_roles': writes}

    def _write_readback(self, endpoint, mcu, address, path, payload):
        if len(payload) > next((maximum for _, start, maximum in _ROLES[mcu] if start == address), 0):
            raise InstallError('ESP segment exceeds its fixed address range.', 'segment_overflow')
        self._run('esptool', endpoint, mcu, ['write-flash', '0x%X' % address, str(path)], timeout=240, allow_stub=True)
        with _private_temp_bytes(b'') as readback:
            self._run('esptool', endpoint, mcu, ['read-flash', '0x%X' % address, str(len(payload)), str(readback)], timeout=240, allow_stub=True)
            if readback.read_bytes() != payload:
                raise InstallError('ESP independent ciphertext readback differs.', 'readback_mismatch')

    def _validate_espsecure(self):
        if not self.espsecure.is_file() or _hash_file(self.espsecure) != _ESPSECURE_SHA256:
            raise InstallError('Pinned ESP Secure Boot digest tool is missing or changed.', 'tool_integrity_failed')

    def _expected_secure_boot_digest(self, endpoint, mcu, bundle):
        public_pem = __import__('base64').b64decode(bundle['entries']['esp-secureboot-public.pem'], validate=True)
        self._validate_espsecure()
        with _private_temp_bytes(public_pem) as key_path:
            digest_path = key_path.with_name('secureboot-public-digest.bin')
            try:
                command = [str(self.espsecure), 'digest-sbv2-public-key', '--keyfile', str(key_path), '--output', str(digest_path)]
                try:
                    result = subprocess.run(command, capture_output=True, timeout=30, cwd=str(self.tools_root),
                        creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
                except (OSError, subprocess.TimeoutExpired) as exc:
                    raise InstallError('ESP Secure Boot digest calculation outcome is unknown.', 'vendor_tool_unknown') from exc
                if result.returncode or not digest_path.is_file() or digest_path.stat().st_size != 32:
                    raise InstallError('ESP Secure Boot public-key digest calculation failed.', 'vendor_tool_failed')
                return digest_path.read_bytes()
            finally:
                try:
                    if digest_path.exists(): digest_path.unlink()
                except OSError:
                    raise InstallError('ESP Secure Boot digest temp file cleanup failed.', 'secure_temp_cleanup_failed')

    def verify(self, endpoint, step, result, bundle):
        kind = step.get('kind')
        mcu = bundle.get('manifest', {}).get('profile', {}).get('mcu')
        if kind == 'manual_recovery_validation_pending':
            return True
        if kind == 'erase_range':
            with tempfile.TemporaryDirectory(prefix='flp2-esp-erase-verify-') as work:
                path = Path(work) / 'read.bin'
                self._run('esptool', endpoint, mcu, ['read-flash', '0', str(_FLASH), str(path)],
                    timeout=_FULL_FLASH_READ_TIMEOUT, allow_stub=True)
                return path.stat().st_size == _FLASH and not path.read_bytes().strip(b'\xff')
        if kind == 'write_flash_encrypted_ciphertext':
            expected = {x['role'] for x in step.get('segments', ())}
            return result.get('operation') == 'ciphertext_write' and set(result.get('verified_roles', ())) == expected
        if kind == 'write_encrypted_partition':
            return result.get('operation') == 'ciphertext_write' and result.get('verified_roles') == [step['segment']['role']]
        if kind == 'terminal_rom_download_policy':
            if result.get('verification_pending'):
                return False
            fuses = self._fuse_summary(endpoint, mcu)
            return _as_bool(fuses['ENABLE_SECURITY_DOWNLOAD']) is True and result.get('terminal_policy_verified') is True
        if kind == 'burn_flash_encryption_key':
            fuses = self._fuse_summary(endpoint, mcu)
            field = 'BLOCK1' if mcu == 'esp32' else 'BLOCK_KEY0'
            if mcu == 'esp32':
                return fuses[field]['readable'] is False and fuses[field]['writeable'] is False
            return (fuses[field]['readable'] is False and fuses[field]['writeable'] is False and
                fuses['KEY_PURPOSE_0']['value'] == 'XTS_AES_128_KEY' and fuses['KEY_PURPOSE_0']['writeable'] is False)
        if kind == 'enable_flash_encryption_release':
            fuses = self._fuse_summary(endpoint, mcu)
            if mcu == 'esp32':
                return (int(fuses['FLASH_CRYPT_CNT']['raw_value'], 0) == 0x7f and
                    int(fuses['FLASH_CRYPT_CONFIG']['raw_value'], 0) == 0xF and
                    _as_bool(fuses['DISABLE_DL_ENCRYPT']) and _as_bool(fuses['DISABLE_DL_DECRYPT']) and
                    _as_bool(fuses['DISABLE_DL_CACHE']) and not _as_bool(fuses['DIS_CACHE']) and
                    fuses['FLASH_CRYPT_CNT']['writeable'])
            return (int(fuses['SPI_BOOT_CRYPT_CNT']['raw_value'], 0) == 0x7 and
                _as_bool(fuses['DIS_DOWNLOAD_MANUAL_ENCRYPT']) and
                _as_bool(fuses['DIS_DOWNLOAD_ICACHE']) and not _as_bool(fuses['DIS_ICACHE']) and
                not fuses['SPI_BOOT_CRYPT_CNT']['writeable'])
        if kind == 'burn_secure_boot_digest':
            fuses = self._fuse_summary(endpoint, mcu)
            digest = fuses['BLOCK2'] if mcu == 'esp32' else fuses['BLOCK_KEY1']
            actual = int(digest['raw_value'], 0).to_bytes(32, 'big')
            expected = self._expected_secure_boot_digest(endpoint, mcu, bundle)
            purpose_ok = mcu == 'esp32' or (fuses['KEY_PURPOSE_1']['value'] == 'SECURE_BOOT_DIGEST0' and
                fuses['KEY_PURPOSE_1']['writeable'] is False)
            return (digest['readable'] is True and digest['writeable'] is False and purpose_ok and
                    _matches_sbv2_digest(digest['raw_value'], expected))
        if kind == 'enable_secure_boot_v2':
            fuses = self._fuse_summary(endpoint, mcu)
            return _as_bool(fuses['ABS_DONE_1'] if mcu == 'esp32' else fuses['SECURE_BOOT_EN'])
        if kind == 'lock_security_fuses':
            fuses = self._fuse_summary(endpoint, mcu)
            if mcu == 'esp32':
                return (_as_bool(fuses['ABS_DONE_1']) and _as_bool(fuses['JTAG_DISABLE']) and _as_bool(fuses['CONSOLE_DEBUG_DISABLE']) and
                    not _as_bool(fuses['DIS_CACHE']) and _as_bool(fuses['DISABLE_DL_CACHE']) and
                    fuses['RD_DIS']['writeable'] is False and fuses['DIS_CACHE']['writeable'] is False and
                    fuses['BLOCK1']['readable'] is False and
                    fuses['BLOCK2']['readable'] is True)
            return (_as_bool(fuses['SECURE_BOOT_EN']) and _as_bool(fuses['DIS_DIRECT_BOOT']) and _as_bool(fuses['DIS_PAD_JTAG']) and
                _as_bool(fuses['DIS_USB_JTAG']) and int(fuses['SOFT_DIS_JTAG']['raw_value'], 0) == 0x7 and
                int(fuses['SECURE_BOOT_KEY_REVOKE1']['raw_value'], 0) == 1 and
                int(fuses['SECURE_BOOT_KEY_REVOKE2']['raw_value'], 0) == 1 and
                not _as_bool(fuses['DIS_ICACHE']) and fuses['DIS_ICACHE']['writeable'] is False and fuses['RD_DIS']['writeable'] is False and
                fuses['BLOCK_KEY0']['readable'] is False and fuses['BLOCK_KEY1']['readable'] is True)
        return False
