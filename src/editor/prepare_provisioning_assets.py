"""Build a source-pinned, secret-free firmware asset catalog for provisioning.

Only copies the checked local recovery build outputs. STM32 ELF is split into
the exact S0 and S4/S5 load ranges; this module never invokes a device tool.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import shutil
import struct


BUILD_ROOT = Path(r'C:\FLP2\build\owner-recovery')
PACKAGED_ROOT = Path(__file__).resolve().parents[2] / 'security' / 'owner-provisioning-assets' / 'pinned-inputs'
ASSET_PROFILES = {
    'esp32-recovery-4m-v1': {
        'source_dir': 'esp32-secure', 'mcu': 'esp32',
        'sources': {
            'esp_bootloader': ('bootloader/bootloader.bin', 'F32A37AC929717C3181697C132C14A7D55741E71B22CB75E08C48331B7D57BBB', 'bootloader.bin', 0x1000, 0xF000),
            'esp_partition_table': ('partition_table/partition-table.bin', 'E033C2C096D92DA2D2B67F99C5DE4FB3A80D34ECFF97740ED7F5C94EF75F72D4', 'partition-table.bin', 0x10000, 0x1000),
            'esp_otadata': ('ota_data_initial.bin', '7D2C7AC4888BFD75CD5F56E8D61F69595121183AFC81556C876732FD3782C62F', 'ota_data_initial.bin', 0x14000, 0x2000),
            'esp_app': ('flp2_esp_owner_recovery.bin', 'FD1F6F5ECDEB2549C74D4A8B1CA48B078DF530C2F854C4C32C3675000F0E8EE6', 'flp2_esp_owner_recovery.bin', 0x20000, 0x100000),
        },
    },
    'esp32c3-recovery-4m-v1': {
        'source_dir': 'esp32c3-secure', 'mcu': 'esp32c3',
        'sources': {
            'esp_bootloader': ('bootloader/bootloader.bin', '5C85715B0583FB2C0A7F3765809C4FEFF02A2E88224A6A7D3F781771C39E240B', 'bootloader.bin', 0x0, 0x10000),
            'esp_partition_table': ('partition_table/partition-table.bin', 'E033C2C096D92DA2D2B67F99C5DE4FB3A80D34ECFF97740ED7F5C94EF75F72D4', 'partition-table.bin', 0x10000, 0x1000),
            'esp_otadata': ('ota_data_initial.bin', '7D2C7AC4888BFD75CD5F56E8D61F69595121183AFC81556C876732FD3782C62F', 'ota_data_initial.bin', 0x14000, 0x2000),
            'esp_app': ('flp2_esp_owner_recovery.bin', '63D54BAD7481A23CD8DFA833B973438C71F86235C50BCA1678A5BFA0F9AA0FCE', 'flp2_esp_owner_recovery.bin', 0x20000, 0x100000),
        },
    },
    'f407-recovery-512k-v1': {
        'source_dir': 'stm32f407-image', 'mcu': 'stm32f407',
        'elf': ('stm32f407_recovery.elf', 'D3A27AA3C970AF839383FBF403C7110517A8228CEE3A1B1B5E2DEFEA3D6AE4EE'),
    },
    'f407-recovery-1m-v1': {
        'source_dir': 'stm32f407-image', 'mcu': 'stm32f407',
        'elf': ('stm32f407_recovery.elf', 'D3A27AA3C970AF839383FBF403C7110517A8228CEE3A1B1B5E2DEFEA3D6AE4EE'),
    },
}


class AssetError(ValueError):
    pass


def _sha256(path):
    h = hashlib.sha256()
    with Path(path).open('rb') as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b''):
            h.update(chunk)
    return h.hexdigest()


def _elf_loads(data):
    if len(data) < 52 or data[:4] != b'\x7fELF' or data[4] != 1 or data[5] != 1:
        raise AssetError('STM32 source must be a 32-bit little-endian ELF.')
    phoff = struct.unpack_from('<I', data, 28)[0]
    phentsize, phnum = struct.unpack_from('<HH', data, 42)
    if phentsize < 32 or phnum > 128 or phoff + phentsize * phnum > len(data):
        raise AssetError('ELF program-header table is invalid.')
    segments = []
    for idx in range(phnum):
        off = phoff + idx * phentsize
        p_type, p_offset, p_vaddr, p_paddr, p_filesz, p_memsz, _flags, _align = struct.unpack_from('<IIIIIIII', data, off)
        if p_type != 1 or p_filesz == 0:
            continue
        address = p_paddr or p_vaddr
        if p_offset + p_filesz > len(data):
            raise AssetError('ELF load segment extends beyond the file.')
        if 0x08000000 <= address < 0x08100000:
            if not (0x08000000 <= address < 0x08004000 or
                    0x08010000 <= address and address + p_filesz <= 0x08040000):
                raise AssetError('ELF contains internal Flash data outside reviewed S0/S4/S5 ranges.')
            segments.append((address, data[p_offset:p_offset + p_filesz]))
    if not segments:
        raise AssetError('STM32 ELF contains no loadable internal Flash data.')
    return segments


def _slice_elf(data, lo, hi):
    out = bytearray(b'\xFF' * (hi - lo))
    used = False
    for address, payload in _elf_loads(data):
        end = address + len(payload)
        if address < lo and end > lo or address < hi and end > hi:
            raise AssetError('ELF load segment crosses a reviewed STM32 region boundary.')
        if address >= lo and end <= hi:
            out[address - lo:end - lo] = payload
            used = True
    if not used:
        raise AssetError('STM32 ELF has no data for the requested reviewed range.')
    return bytes(out)


def prepare_asset_catalog(profile_id, destination, *, source_root=PACKAGED_ROOT):
    """Copy exact reviewed build inputs to a new directory and return their hashes.

    The catalog records software provenance and integrity only. It intentionally
    never marks assets production-ready or claims hardware qualification.
    """
    profile = ASSET_PROFILES.get(profile_id)
    if profile is None:
        raise AssetError('Profile is not in the fixed firmware asset allowlist.')
    destination = Path(destination).absolute()
    if destination.exists():
        raise AssetError('Asset destination must be new; existing output is never overwritten.')
    source_dir = Path(source_root) / profile['source_dir']
    records = {}
    source_firmware_hash = None
    destination.mkdir(parents=True)
    try:
        if 'sources' in profile:
            for role, (relative, pinned_hash, filename, address, maximum) in profile['sources'].items():
                src = source_dir / relative
                if not src.is_file() or _sha256(src).upper() != pinned_hash:
                    raise AssetError('Source asset is missing or does not match the pinned source hash: ' + role)
                size = src.stat().st_size
                if size > maximum:
                    raise AssetError('Asset does not fit its reviewed flash range: ' + role)
                dst = destination / filename
                shutil.copyfile(str(src), str(dst))
                records[role] = {'file': filename, 'size': size, 'sha256': _sha256(dst),
                                 'source_sha256': pinned_hash.lower(), 'address': address,
                                 'maximum': maximum, 'format': 'binary'}
        else:
            elf_name, pinned_elf_hash = profile['elf']
            elf = source_dir / elf_name
            if not elf.is_file() or _sha256(elf).upper() != pinned_elf_hash:
                raise AssetError('STM32 ELF is missing or differs from the pinned source hash.')
            source_firmware_hash = pinned_elf_hash.lower()
            data = elf.read_bytes()
            for role, filename, lo, hi in (
                    ('stm_s0', 'stm32f407_s0.bin', 0x08000000, 0x08004000),
                    ('stm_s4_s5', 'stm32f407_s4_s5.bin', 0x08010000, 0x08040000)):
                payload = _slice_elf(data, lo, hi)
                dst = destination / filename
                dst.write_bytes(payload)
                records[role] = {'file': filename, 'size': len(payload), 'sha256': _sha256(dst),
                                 'source_sha256': source_firmware_hash, 'address': lo,
                                 'maximum': hi - lo, 'format': 'binary', 'source_elf': elf_name}
        catalog = {'schema': 'FLP2-FIRMWARE-ASSETS-1', 'profile_id': profile_id,
                   'mcu': profile['mcu'], 'assets': records,
                   'source_firmware_sha256': source_firmware_hash,
                   'qualification': 'software_review_only',
                   'note': 'Hashes identify files; they do not prove device acceptance or hardware qualification.'}
        (destination / 'manifest.json').write_text(json.dumps(catalog, sort_keys=True, indent=2) + '\n', encoding='utf-8')
        return catalog
    except Exception:
        shutil.rmtree(str(destination), ignore_errors=True)
        raise


def prebake_asset_sources(output_root, *, build_root=BUILD_ROOT):
    """Copy the pinned source artifacts from the build tree into a portable package."""
    output_root = Path(output_root).absolute()
    if output_root.exists():
        raise AssetError('Prebaked source directory must be new; existing output is never overwritten.')
    output_root.mkdir(parents=True)
    source_catalog = {'schema': 'FLP2-PINNED-SOURCES-1', 'profiles': {}}
    try:
        for profile_id, profile in ASSET_PROFILES.items():
            srcdir = Path(build_root) / profile['source_dir']
            dstdir = output_root / profile['source_dir']
            dstdir.mkdir(parents=True, exist_ok=True)
            files = {}
            entries = profile.get('sources') or {'stm_recovery_elf': (profile['elf'][0], profile['elf'][1])}
            for role, entry in entries.items():
                relative, pinned = entry[0], entry[1]
                src = srcdir / relative
                if not src.is_file() or _sha256(src).upper() != pinned:
                    raise AssetError('Source asset is missing or differs from pinned SHA-256: ' + profile_id + '/' + role)
                dst = dstdir / relative
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(str(src), str(dst))
                files[relative.replace('\\', '/')] = {'sha256': pinned.lower(), 'size': dst.stat().st_size}
            source_catalog['profiles'][profile_id] = {'mcu': profile['mcu'], 'files': files}
        (output_root / 'sources.json').write_text(json.dumps(source_catalog, sort_keys=True, indent=2) + '\n', encoding='utf-8')
        return source_catalog
    except Exception:
        shutil.rmtree(str(output_root), ignore_errors=True)
        raise
