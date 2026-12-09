"""Reviewable, explicit-target provisioning plans and guarded installation.

This module has no hardware access at import time. A caller must inject a runner
which implements probe/execute/verify; tests use only an in-memory fake. Bundle
authentication is a prerequisite and is supplied by owner_provisioning's crypto
worker, never by a public JSON file.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import subprocess
import tempfile
import struct
import zlib
from prepare_provisioning_assets import ASSET_PROFILES


class InstallError(ValueError):
    def __init__(self, message, code='install_error'):
        super().__init__(message)
        self.message = message
        self.code = code


# This finite allowlist is the board/layout contract; manifest fields cannot add
# profiles. Values are (architecture, mcu, physical bytes, app range, staging).
PROFILES = {
    'esp32-recovery-4m-v1': ('esp32', 'esp32', 4 * 1024 * 1024, 0x120000, 0x100000, 0x220000, 0x100000),
    'esp32c3-recovery-4m-v1': ('esp32', 'esp32c3', 4 * 1024 * 1024, 0x120000, 0x100000, 0x220000, 0x100000),
    'f407-recovery-512k-v1': ('stm32', 'stm32f407', 512 * 1024, 0x08040000, 0x20000, 0x08060000, 0x20000),
    'f407-recovery-1m-v1': ('stm32', 'stm32f407', 1024 * 1024, 0x08040000, 0x60000, 0x080A0000, 0x60000),
}

_ESP_ROLES = ('esp_bootloader', 'esp_partition_table', 'esp_otadata', 'esp_app')
_STM_ROLES = ('stm_s0', 'stm_s4_s5')
_ROLE_FILES = {
    'esp_bootloader': 'bootloader.bin',
    'esp_partition_table': 'partition-table.bin',
    'esp_otadata': 'ota_data_initial.bin',
    'esp_app': 'flp2_esp_owner_recovery.bin',
    'stm_s0': 'stm32f407_s0.bin',
    'stm_s4_s5': 'stm32f407_s4_s5.bin',
}
_ESP_SEGMENTS = {
    'esp_bootloader': (0x1000, 0x7000),
    'esp_partition_table': (0x10000, 0x1000),
    'esp_otadata': (0x14000, 0x2000),
    'esp_config': (0x1C000, 0x4000),
    'esp_app': (0x20000, 0x100000),
}
_STM_SEGMENTS = {
    'stm_s0': (0x08000000, 0x4000),
    'stm_config_s1': (0x08004000, 0x4000),
    'stm_s4_s5': (0x08010000, 0x30000),
    'stm_journal_s2_s3': (0x08008000, 0x8000),
}


@dataclass(frozen=True)
class InstallPlan:
    schema: str
    profile_id: str
    target: str
    mcu: str
    device_id: str
    flash_size: int
    app_range: tuple
    staging_range: tuple
    assets: tuple
    steps: tuple
    blockers: tuple
    warnings: tuple
    plan_sha256: str

    def to_dict(self):
        return asdict(self)


def _provisioning_work_root():
    roaming = os.environ.get('APPDATA') or str(Path.home() / 'AppData/Roaming')
    folder = Path(roaming) / 'flprog/ide/security/provisioning-work'
    folder.mkdir(parents=True, exist_ok=True)
    return folder


def _hash_file(path):
    digest = hashlib.sha256()
    with path.open('rb') as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b''):
            digest.update(block)
    return digest.hexdigest()


def _run_local(command, *, timeout=180):
    """Run a vendor tool without shell/logging; never includes payload bytes in args."""
    try:
        result = subprocess.run([str(x) for x in command], capture_output=True, text=True, errors='replace',
                                timeout=timeout, cwd=str(Path(command[0]).parent),
                                creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise InstallError('Vendor tool did not complete; operation outcome may be unknown.', 'vendor_tool_unknown') from exc
    output = (result.stdout or '') + '\n' + (result.stderr or '')
    if result.returncode or re.search(r'(^|\n)\s*(?:Error|ERROR)\s*:', output):
        raise InstallError('Vendor tool returned an error; no automatic retry will be attempted.', 'vendor_tool_failed')
    return output


def _private_temp_bytes(data):
    """Write secret-bearing config under a current-user+SYSTEM-only Windows ACL."""
    if os.name != 'nt':
        raise InstallError('Secret-bearing config transfer requires the reviewed Windows private-temp ACL.', 'secure_temp_unavailable')
    base = _provisioning_work_root()
    base.mkdir(parents=True, exist_ok=True)
    system_root = Path(os.environ.get('SystemRoot', r'C:\Windows')) / 'System32'
    who = subprocess.run([str(system_root / 'whoami.exe'), '/user', '/fo', 'csv', '/nh'], capture_output=True,
                         text=True, errors='replace', timeout=15,
                         creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
    match = re.search(r'(S-1-[0-9-]+)', who.stdout or '')
    if who.returncode or not match:
        raise InstallError('Не удалось определить владельца приватного временного каталога.', 'secure_temp_unavailable')
    folder = Path(tempfile.mkdtemp(prefix='install-', dir=str(base)))
    file_path = folder / 'payload.bin'
    try:
        acl = subprocess.run([str(system_root / 'icacls.exe'), str(folder), '/inheritance:r', '/grant:r',
                              '*' + match.group(1) + ':(OI)(CI)F', '*S-1-5-18:(OI)(CI)F'],
                             capture_output=True, text=True, errors='replace', timeout=15,
                             creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
        if acl.returncode:
            raise InstallError('Не удалось ограничить ACL временного каталога.', 'secure_temp_unavailable')
        fd = os.open(str(file_path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, 'wb') as stream:
            stream.write(bytes(data))
            stream.flush()
            os.fsync(stream.fileno())
        yield file_path
    finally:
        try:
            if file_path.exists():
                with file_path.open('r+b') as stream:
                    remaining = file_path.stat().st_size
                    zeros = b'\0' * 65536
                    while remaining:
                        chunk = min(remaining, len(zeros))
                        stream.write(zeros[:chunk])
                        remaining -= chunk
                    stream.flush()
                    os.fsync(stream.fileno())
                file_path.unlink()
            folder.rmdir()
        except OSError as exc:
            raise InstallError('Приватный временный файл не удалось удалить; требуется локальная очистка.', 'secure_temp_cleanup_failed') from exc


# Make the ACL-protected temporary helper a context manager without writing
# secret bytes to command arguments or logs.
from contextlib import contextmanager
_private_temp_bytes = contextmanager(_private_temp_bytes)


class CubeProgrammerRunner:
    """Explicit-serial STM32F407 runner using the installed Cube CLI."""
    def __init__(self, asset_root=None, *, cli=None):
        root = Path(__file__).resolve().parents[2]
        self.cli = Path(cli) if cli else root / 'tools' / 'stm32cubeprogrammer' / 'bin' / 'STM32_Programmer_CLI.exe'
        self.asset_root = Path(asset_root).resolve() if asset_root else None

    def _connect(self, endpoint, mode='UR'):
        if endpoint.get('protocol') != 'stm32_swd':
            raise InstallError('STM32 runner requires explicit ST-Link SWD selection.', 'wrong_transport')
        serial = endpoint.get('address', '')
        if not re.fullmatch(r'[A-Za-z0-9_-]{4,64}', serial):
            raise InstallError('ST-Link serial must be explicit and contain only safe identifier characters.', 'invalid_endpoint')
        marking = str(endpoint.get('part_marking', '')).upper()
        if not re.fullmatch(r'STM32F407[A-Z0-9 -]{0,16}', marking):
            raise InstallError('До подключения укажите физическую маркировку STM32F407; Device ID 0x413 также встречается у F405.', 'part_marking_required')
        if mode not in ('UR', 'HOTPLUG'):
            raise InstallError('Unsupported explicit Cube connection mode.', 'invalid_endpoint')
        return ['-c', 'port=SWD', 'sn=' + serial, 'freq=4000', 'mode=' + mode]

    def _run(self, endpoint, args, timeout=180, *, mode='UR'):
        if not self.cli.is_file():
            raise InstallError('STM32CubeProgrammer CLI is missing.', 'adapter_unavailable')
        return _run_local([self.cli] + self._connect(endpoint, mode=mode) + list(args), timeout=timeout)

    def _read(self, endpoint, address, size, *, secret=False):
        if secret:
            with _private_temp_bytes(b'') as path:
                self._run(endpoint, ['-r', '0x%08X' % address, str(size), str(path)], timeout=240)
                data = path.read_bytes()
        else:
            with tempfile.TemporaryDirectory(prefix='flp2-readback-', dir=str(_provisioning_work_root())) as work:
                path = Path(work) / 'readback.bin'
                self._run(endpoint, ['-r', '0x%08X' % address, str(size), str(path)], timeout=240)
                data = path.read_bytes()
        if len(data) != size:
            raise InstallError('Cube CLI readback length differs from the reviewed range.', 'readback_mismatch')
        return data

    def probe(self, endpoint, expected_mcu, expected_flash_size):
        output = self._run(endpoint, ['-ob', 'displ'], timeout=60)
        device = re.search(r'Device ID\s*:\s*(0x[0-9a-f]+)', output, re.I)
        flash = re.search(r'Flash size\s*:\s*(\d+)\s*([KM])(?:Bytes|B|iB)?', output, re.I)
        rdp = re.search(r'\bRDP\s*[:=]\s*(0x[0-9a-f]+)', output, re.I)
        wrp0 = re.search(r'\bWRP0\s*[:=]\s*(0x[0-9a-f]+)', output, re.I)
        marking = str(endpoint.get('part_marking', '')).upper()
        if not device or int(device.group(1), 16) != 0x413 or not flash or not rdp or not wrp0 or not marking.startswith('STM32F407'):
            raise InstallError('Cube CLI did not prove exact STM32F407 model, Flash density and option-byte state.', 'probe_incomplete')
        size = int(flash.group(1)) * (1024 if flash.group(2).upper() == 'K' else 1024 * 1024)
        if expected_mcu not in ('stm32f407', 'stm32f407xx') or size != expected_flash_size:
            raise InstallError('STM32F407 model or Flash density differs from the selected profile.', 'target_mismatch')
        rdp_value, wrp_value = int(rdp.group(1), 16), int(wrp0.group(1), 16)
        uid = self._read(endpoint, 0x1FFF7A10, 12).hex()
        if uid in ('00' * 12, 'ff' * 12):
            raise InstallError('STM32 UID is blank or invalid.', 'probe_incomplete')
        return {'hardware_id': uid, 'mcu': 'stm32f407', 'flash_size': size, 'revision': 'F407',
                'protection': {'rdp': rdp_value, 'wrp0': wrp_value},
                'rdp': rdp_value, 'wrp0': wrp_value}

    def execute(self, endpoint, step, bundle):
        kind = step.get('kind')
        if kind == 'erase_range':
            output = self._run(endpoint, ['-e', 'all'], timeout=300)
            return {'operation': 'erase', 'flash_size': step['range']['size'], 'log_hash': hashlib.sha256(output.encode()).hexdigest()}
        if kind == 'write_and_readback':
            outputs = []
            with _private_temp_bytes(bundle['config']) as config_path:
                for segment in step['segments']:
                    role = segment['role']
                    if role == 'stm_config_s1':
                        source = config_path
                        payload = bytes(bundle['config'])
                    else:
                        entry = bundle['manifest']['assets'].get(role)
                        if not entry or not self.asset_root:
                            raise InstallError('STM32 firmware asset is not present in the authenticated bundle catalog.', 'asset_missing')
                        source = (self.asset_root / entry['file']).resolve(strict=True)
                        if self.asset_root not in source.parents or _hash_file(source) != entry.get('sha256'):
                            raise InstallError('STM32 firmware asset failed its hash/path check.', 'asset_tampered')
                        payload = source.read_bytes()
                    if len(payload) > segment['maximum']:
                        raise InstallError('STM32 segment exceeds its canonical address range.', 'segment_overflow')
                    output = self._run(endpoint, ['-w', str(source), '0x%08X' % segment['address'], '-v'], timeout=240)
                    outputs.append(output)
                    if self._read(endpoint, segment['address'], len(payload), secret=(role == 'stm_config_s1')) != payload:
                        raise InstallError('STM32 independent readback differs after write.', 'readback_mismatch')
            return {'operation': 'write', 'segment_count': len(outputs), 'verified': True}
        if kind == 'option_bytes_write':
            output = self._run(endpoint, ['-ob', 'WRP0=0xFCC', 'RDP=0xBB'], timeout=120)
            return {'operation': 'protect', 'log_hash': hashlib.sha256(output.encode()).hexdigest()}
        if kind == 'option_bytes_readback':
            output = self._run(endpoint, ['-ob', 'displ'], timeout=60)
            rdp = re.search(r'\bRDP\s*[:=]\s*(0x[0-9a-f]+)', output, re.I)
            wrp = re.search(r'\bWRP0\s*[:=]\s*(0x[0-9a-f]+)', output, re.I)
            return {'operation': 'option-byte-readback', 'rdp': int(rdp.group(1), 16) if rdp else None,
                    'wrp0': int(wrp.group(1), 16) if wrp else None}
        raise InstallError('Cube runner does not implement this reviewed step.', 'unsupported_step')

    def verify(self, endpoint, step, result, bundle):
        kind = step.get('kind')
        if kind == 'erase_range':
            data = self._read(endpoint, step['range']['address'], step['range']['size'])
            return not data.strip(b'\xFF')
        if kind == 'write_and_readback':
            return result.get('verified') is True
        if kind == 'option_bytes_write':
            # HOTPLUG avoids an additional reset after RDP1 has been requested.
            # If option bytes cannot be read in this mode, report unknown; do not retry.
            reread = self._run(endpoint, ['-ob', 'displ'], timeout=60, mode='HOTPLUG')
            rdp = re.search(r'\bRDP\s*[:=]\s*(0x[0-9a-f]+)', reread, re.I)
            wrp = re.search(r'\bWRP0\s*[:=]\s*(0x[0-9a-f]+)', reread, re.I)
            return bool(rdp and int(rdp.group(1), 16) == 0xBB and wrp and int(wrp.group(1), 16) == 0xFCC)
        if kind == 'option_bytes_readback':
            return result.get('rdp') == 0xBB and result.get('wrp0') == 0xFCC
        return False


def get_supported_transports():
    """Return transports with a concrete vendor runner available, without I/O."""
    root = Path(__file__).resolve().parents[2]
    cli = root / 'tools' / 'stm32cubeprogrammer' / 'bin' / 'STM32_Programmer_CLI.exe'
    transports = ['stm32_swd'] if cli.is_file() else []
    esp_tools = root / 'tools' / 'owner-provisioning-tools'
    if (Path(__file__).with_name('owner_provisioning_esp.py').is_file() and
            (esp_tools / 'esptool.exe').is_file() and (esp_tools / 'espefuse.exe').is_file()):
        transports.append('esp_rom')
    return tuple(transports)


def create_provisioning_runner(protocol, *, asset_root=None):
    """Create a runner without opening a transport or probing a device."""
    if protocol == 'stm32_swd' and protocol in get_supported_transports():
        return CubeProgrammerRunner(asset_root=asset_root)
    if protocol == 'esp_rom':
        if protocol not in get_supported_transports():
            raise InstallError('ESP eFuse sequence runner is not installed.', 'adapter_unavailable')
        try:
            try:
                from .owner_provisioning_esp import EspProvisioningRunner
            except (ImportError, ValueError):
                from owner_provisioning_esp import EspProvisioningRunner
        except ImportError as exc:
            raise InstallError('ESP eFuse sequence runner could not be loaded.', 'adapter_unavailable') from exc
        return EspProvisioningRunner(asset_root=asset_root)
    raise InstallError('No provisioning runner is available for this transport.', 'adapter_unavailable')


def _manifest(bundle):
    if not isinstance(bundle, dict) or bundle.get('authenticated') is not True:
        raise InstallError('Нужен bundle, успешно расшифрованный и аутентифицированный worker.', 'bundle_not_authenticated')
    if not isinstance(bundle.get('manifest'), dict):
        raise InstallError('В комплекте отсутствует проверенный манифест.', 'invalid_manifest')
    return bundle['manifest']


def _asset_records(manifest, asset_root, config_data):
    records = manifest.get('assets')
    if not isinstance(records, dict):
        raise InstallError('В аутентифицированном манифесте нет списка asset hashes.', 'assets_missing')
    try:
        root = Path(asset_root).resolve(strict=True)
    except OSError as exc:
        raise InstallError('Каталог public firmware assets отсутствует.', 'assets_missing') from exc
    checked = []
    for role, record in sorted(records.items()):
        if role in ('esp_config', 'stm_config_s1'):
            if not isinstance(record, dict) or record.get('sha256') != hashlib.sha256(config_data).hexdigest() or record.get('size') != len(config_data):
                raise InstallError('Config payload hash/size differs from authenticated manifest.', 'asset_tampered')
            if role == 'esp_config' and (record.get('encrypted') is not True or record.get('signature') != 'secure_boot_v2_verified'):
                raise InstallError('ESP OACFG payload lacks authenticated encryption/signature verification metadata.', 'asset_unverified')
            checked.append({'role': role, 'file': '<encrypted bundle member>', 'size': len(config_data),
                            'sha256': hashlib.sha256(config_data).hexdigest(), 'trusted_hash_source': 'authenticated_bundle_manifest'})
            continue
        if role == 'stm_journal_s2_s3':
            if record != {'kind': 'erase_only', 'address': 0x08008000, 'size': 0x8000}:
                raise InstallError('Journal erase range differs from the reviewed F407 sectors.', 'invalid_asset')
            checked.append({'role': role, 'file': None, 'size': 0x8000, 'address': 0x08008000,
                            'trusted_hash_source': 'canonical_code_range'})
            continue
        if role not in _ROLE_FILES:
            raise InstallError('Неизвестная роль firmware asset: ' + str(role), 'unknown_asset_role')
        if not isinstance(record, dict):
            raise InstallError('Неверная запись firmware asset: ' + role, 'invalid_asset')
        profile_id = manifest.get('profile', {}).get('layout_id') or manifest.get('profile', {}).get('recovery_layout_id')
        source_map = ASSET_PROFILES.get(profile_id, {}).get('sources')
        if source_map is not None:
            if role not in source_map or str(record.get('source_sha256', '')).casefold() != source_map[role][1].casefold():
                raise InstallError('Asset source provenance does not match the code-pinned firmware catalog: ' + role, 'asset_provenance_mismatch')
        else:
            elf_hash = ASSET_PROFILES.get(profile_id, {}).get('elf', ('', ''))[1]
            if role not in ('stm_s0', 'stm_s4_s5') or str(record.get('source_sha256', '')).casefold() != elf_hash.casefold():
                raise InstallError('STM32 segment provenance does not match the code-pinned ELF.', 'asset_provenance_mismatch')
        relative = record.get('file')
        if not isinstance(relative, str) or '\\' in relative:
            raise InstallError('Недопустимый путь firmware asset: ' + role, 'invalid_asset_path')
        rel = PurePosixPath(relative)
        if rel.is_absolute() or not rel.parts or any(part in ('', '.', '..') for part in rel.parts):
            raise InstallError('Путь firmware asset выходит за каталог комплекта.', 'invalid_asset_path')
        if rel.name != _ROLE_FILES[role]:
            raise InstallError('Имя файла не разрешено для роли ' + role, 'invalid_asset_path')
        unresolved = root / Path(*rel.parts)
        if any(part.is_symlink() for part in (unresolved,) + tuple(unresolved.parents) if part != root):
            raise InstallError('Firmware asset path cannot traverse a symbolic link.', 'invalid_asset_path')
        path = unresolved.resolve(strict=True)
        if root not in path.parents or not path.is_file():
            raise InstallError('Firmware asset отсутствует либо выходит за каталог комплекта.', 'invalid_asset_path')
        size, expected_hash = record.get('size'), record.get('sha256')
        if type(size) is not int or size <= 0 or not isinstance(expected_hash, str) or len(expected_hash) != 64:
            raise InstallError('В манифесте неверны размер или SHA-256 asset.', 'invalid_asset_hash')
        actual_size = path.stat().st_size
        actual_hash = _hash_file(path)
        if actual_size != size or actual_hash.casefold() != expected_hash.casefold():
            raise InstallError('Firmware asset изменён после подготовки: ' + role, 'asset_tampered')
        checked.append({'role': role, 'file': relative, 'size': actual_size, 'sha256': actual_hash,
                        'trusted_hash_source': 'authenticated_bundle_manifest'})
    return checked


def _target_profile(profile, selected_target):
    if not isinstance(profile, dict):
        raise InstallError('В комплекте отсутствует точный профиль платы.', 'invalid_profile')
    layout = profile.get('layout_id') or profile.get('recovery_layout_id')
    if layout not in PROFILES:
        raise InstallError('Разметка отсутствует в allowlist четырёх поддерживаемых профилей.', 'unsupported_profile')
    arch, mcu, flash, app_start, app_size, staging_start, staging_size = PROFILES[layout]
    profile_mcu = str(profile.get('mcu', '')).casefold()
    slot = profile.get('user_slot')
    if arch == 'esp32' and (type(slot) is not int or slot not in (0, 1)):
        raise InstallError('Для ESP recovery требуется явный OTA slot 0 или 1.', 'invalid_profile')
    expected_app_start = app_start + (0x100000 * slot if arch == 'esp32' and type(slot) is int and slot in (0, 1) else 0)
    expected_stage_start = staging_start - (0x100000 * slot if arch == 'esp32' and type(slot) is int and slot in (0, 1) else 0)
    if (profile.get('architecture'), profile_mcu,
            profile.get('physical_flash_size'), profile.get('app_start'), profile.get('app_size')) != (
            arch, mcu, flash, expected_app_start, app_size) and not (arch == 'stm32' and profile_mcu == 'stm32f407xx' and
            profile.get('architecture') == 'stm32' and profile.get('physical_flash_size') == flash and
            profile.get('app_start') == app_start and profile.get('app_size') == app_size):
        raise InstallError('MCU, размер Flash или диапазон приложения не совпадает с канонической разметкой.', 'profile_mismatch')
    target = profile.get('fqbn')
    if not isinstance(target, str) or target != selected_target or target.count(':') < 2:
        raise InstallError('Выбранное назначение не совпадает с точным FQBN комплекта.', 'wrong_target')
    if arch == 'esp32' and target.split(':')[1].casefold() != 'esp32':
        raise InstallError('FQBN не относится к платформе ESP32.', 'wrong_target')
    if arch == 'stm32' and target.split(':')[0].casefold() != 'stmicroelectronics':
        raise InstallError('FQBN не относится к платформе STM32.', 'wrong_target')
    device_id = profile.get('device_id')
    try:
        raw_id = bytes.fromhex(device_id) if isinstance(device_id, str) else b''
    except ValueError:
        raw_id = b''
    if len(raw_id) != 32 or not any(raw_id):
        raise InstallError('ID назначения должен содержать 32 ненулевых байта.', 'invalid_device_id')
    if arch == 'esp32' and profile.get('mcu_code') not in (1, 2):
        raise InstallError('Код MCU комплекта не совпадает с ESP allowlist.', 'profile_mismatch')
    if arch == 'stm32' and profile.get('mcu_code') != 100:
        raise InstallError('Код MCU комплекта не совпадает с STM32F407 allowlist.', 'profile_mismatch')
    if profile.get('staging_start', expected_stage_start) != expected_stage_start or profile.get('staging_size', staging_size) != staging_size:
        raise InstallError('Staging диапазон не совпадает с каноническим профилем.', 'profile_mismatch')
    return layout, arch, mcu, flash, expected_app_start, app_size, expected_stage_start, staging_size, raw_id.hex()


def _validate_stm32_config(data, expected_device_id):
    if len(data) < 179 or len(data) > 0x4000 or data[:8] != b'FLPCFG1\0':
        raise InstallError('S1 config is not a bounded FLPCFG1 image.', 'invalid_config')
    be32 = lambda off: struct.unpack_from('>I', data, off)[0]
    if be32(8) != 1 or be32(12) != 100 or data[16:48].hex() != expected_device_id:
        raise InstallError('FLPCFG1 version, MCU or device ID differs from the selected profile.', 'config_profile_mismatch')
    if data[48] != 0x04 or data[157:160] != b'\0\0\0' or data[170:176] != b'\0' * 6:
        raise InstallError('FLPCFG1 public key or reserved bytes are invalid.', 'invalid_config')
    if be32(160) != (zlib.crc32(data[:160]) & 0xffffffff):
        raise InstallError('FLPCFG1 CRC-32 check failed.', 'invalid_config')
    cert_len, key_len, owner_len = struct.unpack_from('>HHH', data, 164)
    total = 176 + cert_len + key_len + owner_len
    rights, chunk, ttl = be32(145), be32(149), be32(153)
    if (not cert_len or not key_len or not owner_len or total > len(data) or
            any(byte != 0xFF for byte in data[total:]) or rights & ~0x3 or not rights & 0x1 or
            chunk <= 0 or chunk > 4096 or ttl <= 0 or ttl > 120):
        raise InstallError('FLPCFG1 credential bounds, rights or session limits are invalid.', 'invalid_config')


def inspect_install_bundle(bundle, selected_target, asset_root):
    """Build a deterministic review plan; this never opens a device or runs a tool."""
    manifest = _manifest(bundle)
    if manifest.get('schema') != 'FLP2-PROVISIONING-1':
        raise InstallError('Неизвестная версия provisioning bundle.', 'invalid_manifest')
    profile = manifest.get('profile')
    layout, arch, mcu, flash, app_start, app_size, staging_start, staging_size, device_id = _target_profile(profile, selected_target)
    config_data = bundle.get('config')
    if not isinstance(config_data, (bytes, bytearray)):
        raise InstallError('Bundle config must be returned as authenticated in-memory bytes.', 'invalid_config')
    if profile.get('architecture') == 'stm32':
        _validate_stm32_config(bytes(config_data), str(profile.get('device_id', '')).casefold())
    assets = _asset_records(manifest, asset_root, bytes(config_data))
    required = set(_ESP_ROLES + ('esp_config',) if arch == 'esp32' else _STM_ROLES + ('stm_config_s1', 'stm_journal_s2_s3'))
    present = {item['role'] for item in assets}
    blockers = []
    if not required.issubset(present):
        blockers.append('Не хватает firmware assets: ' + ', '.join(sorted(required - present)))
    verification = bundle.get('verified_identity')
    verified_roles = set(verification.get('verified_asset_roles', [])) if isinstance(verification, dict) else set()
    if not isinstance(verification, dict) or verification.get('assets_verified') is not True or not required.issubset(verified_roles):
        blockers.append('Комплект не содержит криптографически проверенного отчёта об identity и firmware assets от provisioning worker.')
    warnings = ['План и fake-runner проверки не являются аппаратной приёмкой; подтверждение каждой проверки требуется на выбранной плате.']
    if arch == 'esp32':
        boot_start = 0x1000 if mcu == 'esp32' else 0x0
        boot_max = 0xF000 if mcu == 'esp32' else 0x10000
        steps = [
            {'id': 'target-preflight', 'kind': 'read_only_probe', 'target': selected_target,
             'verify': ['exact_mcu', 'device_id', '4MiB_flash', 'esp32_revision_at_least_3' if mcu == 'esp32' else 'esp32c3_revision',
                        'fresh_unprovisioned_chip', 'unused_key_slots', 'no_security_locks'],
             'on_mismatch': 'stop_without_write'},
            {'id': 'erase-complete-flash', 'kind': 'erase_range', 'destructive': True,
             'range': {'address': 0, 'size': flash},
             'verify': ['all 4MiB read as 0xFF'],
             'effect': 'Удаляется всё содержимое Flash, включая приложения, разделы и пользовательские данные.'},
            {'id': 'flash-encrypted-images', 'kind': 'write_flash_encrypted_ciphertext',
             'segments': [dict(role=role, address=(boot_start, 0x10000, 0x14000, 0x20000)[idx],
                               maximum=(boot_max, 0x1000, 0x2000, 0x100000)[idx])
                          for idx, role in enumerate(_ESP_ROLES)],
             'erase': 'write only reviewed ciphertext segments after explicit complete-flash erase',
             'verify': ['per-segment readback using target-side ciphertext semantics', 'bootloader/app native SBv2 signatures', 'partition table exact layout']},
            {'id': 'flash-owner-config', 'kind': 'write_encrypted_partition',
             'segment': {'role': 'esp_config', 'address': 0x1C000, 'maximum': 0x4000},
             'verify': ['device-bound OACFG2 signature', 'encrypted partition readback / authenticated runtime check']},
            {'id': 'burn-flash-encryption-key', 'kind': 'burn_flash_encryption_key', 'separate_protection_confirmation': True,
             'values': {'block': 'BLOCK1' if mcu == 'esp32' else 'BLOCK_KEY0',
                        'purpose': 'flash_encryption' if mcu == 'esp32' else 'XTS_AES_128_KEY'},
             'verify': ['key slot programmed and read-protected', 'key digest matches this encrypted bundle']},
            {'id': 'enable-flash-encryption-release', 'kind': 'enable_flash_encryption_release', 'separate_protection_confirmation': True,
             'values': ({'FLASH_CRYPT_CONFIG': 15, 'FLASH_CRYPT_CNT': 127, 'DISABLE_DL_CACHE': 1,
                         'DISABLE_DL_ENCRYPT': 1, 'DISABLE_DL_DECRYPT': 1,
                         'write_protect_efuses': []} if mcu == 'esp32' else
                        {'SPI_BOOT_CRYPT_CNT': 7, 'DIS_DOWNLOAD_MANUAL_ENCRYPT': 1, 'DIS_DOWNLOAD_ICACHE': 1,
                         'write_protect_efuses': ['SPI_BOOT_CRYPT_CNT']}),
             'verify': ['release-mode counter and crypt config exact', 'required FE security fuses and write protection enabled'],
             'preflight_probe': False, 'identity_check_before': True},
            {'id': 'burn-secure-boot-digest', 'kind': 'burn_secure_boot_digest', 'separate_protection_confirmation': True,
             'values': {'key_block': 'BLOCK2' if mcu == 'esp32' else 'BLOCK_KEY1',
                        'key_purpose': 'secure_boot_v2' if mcu == 'esp32' else 'SECURE_BOOT_DIGEST0',
                        'read_protect': False},
             'verify': ['digest matches bundle RSA3072 key', 'unused key slots revoked and required digest readable'],
             'preflight_probe': False, 'identity_check_before': True},
            {'id': 'enable-secure-boot', 'kind': 'enable_secure_boot_v2', 'separate_protection_confirmation': True,
             'values': {'ABS_DONE_1': 1} if mcu == 'esp32' else {'SECURE_BOOT_EN': 1},
             'verify': ['SBv2 enable fuse is set'],
             'preflight_probe': False, 'identity_check_before': True},
            {'id': 'lock-security-fuses', 'kind': 'lock_security_fuses', 'separate_protection_confirmation': True,
             'values': ({'burn_efuses': {'JTAG_DISABLE': 1, 'CONSOLE_DEBUG_DISABLE': 1},
                         'write_protect_efuses': ['RD_DIS', 'DIS_CACHE']} if mcu == 'esp32' else
                        {'burn_efuses': {'DIS_DIRECT_BOOT': 1, 'DIS_PAD_JTAG': 1, 'DIS_USB_JTAG': 1,
                                         'SOFT_DIS_JTAG': 7, 'SECURE_BOOT_KEY_REVOKE1': 1,
                                         'SECURE_BOOT_KEY_REVOKE2': 1},
                         'write_protect_efuses': ['RD_DIS', 'DIS_ICACHE']}),
             'verify': ['unused SB key digests revoked', 'required key read/write protection exact',
                        'shared security-bit write-protection applied after setting its protected fields'],
             'preflight_probe': False, 'identity_check_before': True},
            {'id': 'terminal-rom-download-policy', 'kind': 'terminal_rom_download_policy', 'separate_protection_confirmation': True,
             'values': {'efuse': 'UART_DOWNLOAD_DIS' if mcu == 'esp32' else 'ENABLE_SECURITY_DOWNLOAD', 'value': 1},
             'effect': ('Irreversibly disables UART ROM download on ESP32; use the reviewed factory recovery path.'
                        if mcu == 'esp32' else
                        'Irreversibly switches ESP32-C3 UART ROM download to restricted Secure Download mode; owner authentication remains in the trusted recovery firmware.'),
             'verify': ['chip-specific ROM download policy readback when supported; otherwise explicit unconfirmed status'],
             'preflight_probe': False, 'identity_check_before': True},
            {'id': 'pending-recovery-validation', 'kind': 'manual_recovery_validation_pending',
             'verify': ['after explicit target reset, complete owner-authenticated recovery validation manually']},
        ]
    else:
        steps = [
            {'id': 'target-preflight', 'kind': 'read_only_probe', 'target': selected_target,
             'verify': ['STM32F407 device id 0x413', 'exact 512KiB or 1MiB flash density', 'RDP0 before initial provisioning',
                        'WRP0 sectors 0/1/4/5 currently not blocking the planned writes'],
             'on_mismatch': 'stop_without_unprotect_or_mass_erase'},
            {'id': 'erase-complete-flash', 'kind': 'erase_range', 'destructive': True,
             'range': {'address': 0x08000000, 'size': flash},
             'verify': ['entire physical Flash reads 0xFF'],
             'effect': 'Удаляется всё содержимое физической Flash, включая приложения, журналы и данные.'},
            {'id': 'write-reviewed-image', 'kind': 'write_and_readback',
             'segments': [{'role': 'stm_s0', 'address': 0x08000000, 'maximum': 0x4000},
                          {'role': 'stm_config_s1', 'address': 0x08004000, 'maximum': 0x4000},
                          {'role': 'stm_s4_s5', 'address': 0x08010000, 'maximum': 0x30000}],
             'verify': ['readback each segment', 'S1 FLPCFG1 CRC and target ID', 'image bounds and vector table']},
            {'id': 'protect-last', 'kind': 'option_bytes_write', 'separate_protection_confirmation': True,
             'values': {'WRP0': '0xFCC', 'RDP': '0xBB'},
             'verify': ['RDP level 1', 'WRP0 protects exactly sectors 0,1,4,5']},
            {'id': 'pending-recovery-validation', 'kind': 'manual_recovery_validation_pending',
             'verify': ['manual reset and owner-authenticated recovery validation remain pending']},
        ]
    core = {'schema': 'FLP2-INSTALL-PLAN-1', 'profile_id': layout, 'target': selected_target,
            'mcu': mcu, 'device_id': device_id, 'flash_size': flash,
            'app_range': (app_start, app_size), 'staging_range': (staging_start, staging_size),
            'assets': tuple(assets), 'steps': tuple(steps), 'blockers': tuple(blockers), 'warnings': tuple(warnings)}
    digest = hashlib.sha256(json.dumps(core, sort_keys=True, separators=(',', ':'), default=list).encode()).hexdigest()
    return InstallPlan(plan_sha256=digest, **core)


def execute_install_plan(plan, runner, *, bundle, asset_root, endpoint, expected_hardware_id,
                         device_id_confirmation, protection_confirmation=None, erase_confirmation=None,
                         emit=None, cancel_event=None):
    """Execute a reviewed plan through an injected adapter; never retries uncertain writes."""
    if isinstance(plan, InstallPlan):
        plan = plan.to_dict()
    if not isinstance(plan, dict) or plan.get('schema') != 'FLP2-INSTALL-PLAN-1':
        raise InstallError('Нужен InstallPlan, полученный inspect_install_bundle.', 'invalid_plan')
    # Rebuild the canonical command sequence from a freshly authenticated bundle.
    # The plan digest is an integrity check only; it is never an authorization key.
    canonical = inspect_install_bundle(bundle, plan.get('target'), asset_root).to_dict()
    if canonical != plan:
        raise InstallError('План изменён или не соответствует заново открытому комплекту.', 'plan_mismatch')
    if plan.get('blockers'):
        raise InstallError('Установка заблокирована: ' + '; '.join(plan['blockers']), 'install_blocked')
    if not isinstance(endpoint, dict) or endpoint.get('protocol') not in ('stm32_swd', 'esp_rom') or not isinstance(endpoint.get('address'), str) or not endpoint['address'].strip():
        raise InstallError('Нужно явно выбрать транспорт и физический адрес/серийный номер устройства.', 'target_confirmation_required')
    if not isinstance(device_id_confirmation, str) or device_id_confirmation.casefold() != plan['device_id'].casefold():
        raise InstallError('Нужно отдельно подтвердить ID устройства, к которому привязан комплект.', 'device_id_confirmation_required')
    if any(step.get('separate_protection_confirmation') for step in plan['steps']) and protection_confirmation is not True:
        raise InstallError('Защитный этап требует отдельного явного подтверждения до обращения к адаптеру.', 'protection_confirmation_required')
    if any(step.get('destructive') for step in plan['steps']) and erase_confirmation is not True:
        raise InstallError('Полное стирание Flash требует отдельного подтверждения до обращения к адаптеру.', 'erase_confirmation_required')
    if not hasattr(runner, 'probe') or not hasattr(runner, 'execute') or not hasattr(runner, 'verify'):
        raise InstallError('Адаптер должен предоставлять probe, execute и verify.', 'runner_invalid')
    protocol = 'esp_rom' if plan['profile_id'].startswith('esp') else 'stm32_swd'
    if endpoint.get('protocol') != protocol:
        raise InstallError('Транспорт не соответствует выбранной архитектуре.', 'wrong_transport')
    probe = runner.probe(endpoint, plan['mcu'], plan['flash_size'])
    if not isinstance(probe, dict) or probe.get('mcu') != plan['mcu'] or probe.get('flash_size') != plan['flash_size']:
        raise InstallError('Свежая проверка не подтвердила точную модель и объём Flash.', 'target_mismatch')
    if protocol == 'esp_rom':
        if str(probe.get('hardware_id', '')).casefold() != plan['device_id'].casefold():
            raise InstallError('MAC выбранной ESP платы не соответствует device_id аутентифицированного комплекта.', 'device_binding_mismatch')
    if not isinstance(expected_hardware_id, str) or str(probe.get('hardware_id', '')).casefold() != expected_hardware_id.casefold():
        raise InstallError('Физический hardware ID не совпадает с явно выбранным устройством.', 'target_mismatch')
    if plan['profile_id'].startswith('stm') and (probe.get('rdp') not in (0xAA, 'level0', 'L0') or probe.get('wrp0') != 0xFFF):
        raise InstallError('STM32 требует RDP0 и отсутствующую WRP0 защиту перед записью; снятие защиты запрещено.', 'protection_precondition')
    if plan['profile_id'].startswith('esp') and not isinstance(probe.get('fresh_unprovisioned'), bool):
        raise InstallError('ESP adapter must attest the exact blank, unprovisioned initial state before destructive work.', 'probe_incomplete')
    if plan['profile_id'].startswith('esp'):
        fresh_checks = {
            'secure_boot_disabled': True,
            'flash_encryption_disabled': True,
            'key_slots_unused': True,
            'critical_efuses_unlocked': True,
            'rom_download_unlocked': True,
            'jtag_unlocked': True,
            'release_fuses_clear': True,
            'flash_key_write_protect_clear': True,
            'secure_boot_digest_write_protect_clear': True,
            'normal_cache_enabled': True,
            'download_cache_control_clear': True,
            'efuse_layout_supported': True,
        }
        protection = probe.get('protection')
        if not isinstance(protection, dict) or any(protection.get(key) is not expected for key, expected in fresh_checks.items()):
            raise InstallError('ESP probe does not prove every reviewed fresh-chip eFuse condition.', 'protection_precondition')
        if probe.get('fresh_unprovisioned') is not True:
            raise InstallError('ESP initial provisioning requires an unprovisioned blank target; already-provisioned states are unsupported.', 'protection_precondition')
    results = []
    for step in plan['steps']:
        if cancel_event is not None and cancel_event.is_set():
            if emit:
                emit({'event': 'stopped', 'step_id': step['id'], 'at_verified_boundary': True})
            return {'status': 'stopped_at_verified_boundary', 'target': plan['target'],
                    'device_id': plan['device_id'], 'steps': results}
        if step.get('kind') == 'read_only_probe':
            results.append({'step': step['id'], 'verified': True})
            if emit:
                emit({'event': 'step_verified', 'step_id': step['id']})
            continue
        if step.get('kind') == 'manual_recovery_validation_pending':
            results.append({'step': step['id'], 'status': 'pending_manual_validation'})
            if emit:
                emit({'event': 'pending_manual_validation', 'step_id': step['id']})
            break
        if step.get('preflight_probe', True):
            before = runner.probe(endpoint, plan['mcu'], plan['flash_size'])
            if (not isinstance(before, dict) or
                    str(before.get('hardware_id', '')).casefold() != expected_hardware_id.casefold() or
                    before.get('mcu') != plan['mcu'] or before.get('flash_size') != plan['flash_size']):
                raise InstallError('Назначение изменилось перед этапом; запись остановлена.', 'target_changed')
            if protocol == 'esp_rom' and str(before.get('hardware_id', '')).casefold() != plan['device_id'].casefold():
                raise InstallError('ESP device binding changed before the next stage.', 'target_changed')
        if step.get('identity_check_before'):
            identity_check = getattr(runner, 'check_identity', None)
            if protocol != 'esp_rom' or not callable(identity_check):
                raise InstallError('ESP adapter lacks a read-only, no-reset per-stage identity check.', 'runner_invalid')
            identity = identity_check(endpoint, plan['mcu'], plan['device_id'])
            if (not isinstance(identity, dict) or identity.get('matches') is not True or
                    str(identity.get('hardware_id', '')).casefold() != plan['device_id'].casefold()):
                raise InstallError('ESP device identity changed before the irreversible fuse stage.', 'target_changed')
        if emit:
            emit({'event': 'step_started', 'step_id': step['id']})
        try:
            result = runner.execute(endpoint, step, bundle)
        except Exception as exc:
            raise InstallError('Этап %s завершился неопределённо; продолжение и повтор запрещены.' % step['id'], 'unknown_step_outcome') from exc
        try:
            verified = runner.verify(endpoint, step, result, bundle)
        except Exception as exc:
            if step.get('kind') == 'terminal_rom_download_policy':
                results.append({'step': step['id'], 'status': 'verification_pending', 'outcome': 'unknown'})
                results.append({'step': 'pending-recovery-validation', 'status': 'pending_manual_validation'})
                if emit:
                    emit({'event': 'pending_manual_validation', 'step_id': step['id'], 'outcome': 'unknown'})
                return {'status': 'pending_recovery_validation', 'target': plan['target'],
                        'device_id': plan['device_id'], 'steps': results,
                        'terminal_policy': 'unconfirmed',
                        'message': 'Final ROM policy outcome is unknown; do not retry. Manual recovery validation remains pending.'}
            raise InstallError('Проверка этапа %s завершилась неопределённо; продолжение и повтор запрещены.' % step['id'], 'unknown_step_outcome') from exc
        if step.get('kind') == 'terminal_rom_download_policy' and (
                verified is not True or result.get('terminal_policy_verified') is not True):
            results.append({'step': step['id'], 'status': 'verification_pending', 'outcome': 'not_independently_confirmed'})
            results.append({'step': 'pending-recovery-validation', 'status': 'pending_manual_validation'})
            if emit:
                emit({'event': 'pending_manual_validation', 'step_id': step['id'], 'outcome': 'not_independently_confirmed'})
            return {'status': 'pending_recovery_validation', 'target': plan['target'],
                    'device_id': plan['device_id'], 'steps': results,
                    'terminal_policy': 'unconfirmed',
                    'message': 'Final ROM policy was requested but not independently confirmed; do not retry. Manual recovery validation remains pending.'}
        if not verified:
            raise InstallError('Проверка этапа %s не подтверждена; продолжение и повтор запрещены.' % step['id'], 'step_verification_failed')
        results.append({'step': step['id'], 'verified': True})
        if emit:
            emit({'event': 'step_verified', 'step_id': step['id']})
    return {'status': 'pending_recovery_validation', 'target': plan['target'], 'device_id': plan['device_id'],
            'steps': results, 'message': 'Flash и защита проверены; первичная аутентифицированная ERASE не выполнялась.'}


def probe_provisioning_target(endpoint, expected_mcu, expected_flash_size, runner=None):
    """Perform one explicit read-only target probe; never scans for devices."""
    if not isinstance(endpoint, dict) or endpoint.get('protocol') not in ('stm32_swd', 'esp_rom') or not isinstance(endpoint.get('address'), str) or not endpoint['address'].strip():
        raise InstallError('Укажите точный транспорт и адрес/серийный номер выбранного устройства.', 'invalid_endpoint')
    if endpoint.get('protocol') == 'stm32_swd' and not re.fullmatch(r'STM32F407[A-Z0-9 -]{0,16}', str(endpoint.get('part_marking', '')).upper()):
        raise InstallError('До подключения укажите физическую маркировку STM32F407.', 'part_marking_required')
    if runner is None:
        runner = create_provisioning_runner(endpoint['protocol'])
    if not hasattr(runner, 'probe'):
        raise InstallError('Адаптер не поддерживает read-only probe.', 'runner_invalid')
    report = runner.probe(endpoint, expected_mcu, expected_flash_size)
    if not isinstance(report, dict):
        raise InstallError('Адаптер вернул неверный отчёт probe.', 'probe_failed')
    expected_normalized = 'stm32f407' if expected_mcu == 'stm32f407xx' else expected_mcu
    if report.get('mcu') != expected_normalized or report.get('flash_size') != expected_flash_size:
        raise InstallError('Обнаруженная модель или память не совпадает с ожидаемым профилем.', 'target_mismatch')
    if not report.get('hardware_id'):
        raise InstallError('Адаптер не подтвердил уникальный hardware ID.', 'probe_incomplete')
    return dict(report, status='observed_read_only', selected_endpoint=dict(endpoint), production_ready=False)


def install_provisioning_bundle(bundle_path, bundle_password, selected_fqbn, endpoint,
                                expected_hardware_id, *, device_id_confirmation,
                                erase_confirmation=False, protection_confirmation=False,
                                runner=None, emit=None, cancel_event=None):
    """Reopen/authenticate the bundle and execute its canonical plan on one explicit target."""
    try:
        from owner_provisioning import open_provisioning_bundle
    except ImportError as exc:
        raise InstallError('Provisioning crypto worker недоступен.', 'bundle_worker_unavailable') from exc
    bundle = open_provisioning_bundle(bundle_path, bundle_password)
    if emit:
        emit({'event': 'bundle_authenticated', 'selected_fqbn': selected_fqbn})
    asset_root = Path(bundle_path).resolve().parent / 'firmware-assets'
    if runner is None:
        protocol = endpoint.get('protocol') if isinstance(endpoint, dict) else ''
        runner = create_provisioning_runner(protocol, asset_root=asset_root)
    plan = inspect_install_bundle(bundle, selected_fqbn, asset_root)
    return execute_install_plan(plan, runner, bundle=bundle, asset_root=asset_root,
                                endpoint=endpoint, expected_hardware_id=expected_hardware_id,
                                device_id_confirmation=device_id_confirmation,
                                erase_confirmation=erase_confirmation,
                                protection_confirmation=protection_confirmation,
                                emit=emit, cancel_event=cancel_event)
