"""Windows BOOTSEL drive discovery and checked UF2 transfer."""
from __future__ import annotations

import os
import struct
from pathlib import Path


UF2_FAMILY_IDS = {'rp2040': 0xE48BFF56, 'rp2350-arm-s': 0xE48BFF59,
                  'rp2350-riscv': 0xE48BFF5A}
UF2_ABSOLUTE_FAMILY_ID = 0xE48BFF57
UF2_RP2350_FAMILY_IDS = {UF2_FAMILY_IDS['rp2350-arm-s'], UF2_FAMILY_IDS['rp2350-riscv']}
UF2_ABSOLUTE_BLOCK_ADDRESS = 0x10FFFF00
BOARD_FAMILIES = {'RPI-RP2': {UF2_FAMILY_IDS['rp2040']}}


def uf2_family_id(path):
    """Read and validate UF2 block framing, returning its declared family ID."""
    return _uf2_family_id_from_data(Path(path).read_bytes())


def _uf2_family_id_from_data(data, allow_absolute_block=False):
    return _parse_uf2_data(data, allow_absolute_block)['family_id']


def parse_uf2_data(data, allow_absolute_block=False):
    """Return validated application blocks, excluding picotool's ABS companion."""
    return _parse_uf2_data(data, allow_absolute_block)


def _parse_uf2_data(data, allow_absolute_block=False):
    if not data or len(data) % 512:
        raise ValueError('UF2 имеет неверный размер блока.')
    app_family = None
    app_blocks = []
    addresses = []
    absolute_blocks = 0
    for offset in range(0, len(data), 512):
        block = data[offset:offset + 512]
        magic0, magic1, flags, address, size, number, count = struct.unpack_from('<IIIIIII', block)
        magic_end = struct.unpack_from('<I', block, 508)[0]
        if (magic0, magic1, magic_end) != (0x0A324655, 0x9E5D5157, 0x0AB16F30):
            raise ValueError('Повреждён файл UF2: неверная сигнатура блока.')
        if size <= 0 or size > 476 or 32 + size > 508:
            raise ValueError('Повреждён UF2: неверный размер полезных данных.')
        if not (flags & 0x2000):
            raise ValueError('UF2 не содержит идентификатор семейства в каждом блоке.')
        family = struct.unpack_from('<I', block, 28)[0]
        if family == UF2_ABSOLUTE_FAMILY_ID:
            # picotool's --abs-block marker is a 256-byte 0xEF page at the
            # reserved address. Its data-area padding is zero; it is not an
            # application block and must be ignored for span/count checks.
            payload = block[32:508]
            if (not allow_absolute_block or offset != 0 or absolute_blocks or
                    flags != 0x2000 or address != UF2_ABSOLUTE_BLOCK_ADDRESS or
                    size != 256 or number != 0 or count != 2 or
                    any(value != 0xEF for value in payload[:256]) or
                    any(payload[256:])):
                raise ValueError('UF2 содержит неверный абсолютный блок RP2350.')
            absolute_blocks += 1
            continue
        if family not in set(UF2_FAMILY_IDS.values()):
            raise ValueError('UF2 содержит неизвестное семейство платы.')
        if app_family is not None and app_family != family:
            raise ValueError('UF2 содержит несколько идентификаторов семейства.')
        app_family = family
        if count == 0 or number >= count:
            raise ValueError('UF2 содержит повторяющиеся или неверные номера блоков.')
        app_blocks.append((number, count))
        addresses.append((address, size))
    if app_family is None or not app_blocks:
        raise ValueError('UF2 не содержит блоков прошивки с идентификатором семейства.')
    if absolute_blocks and app_family not in UF2_RP2350_FAMILY_IDS:
        raise ValueError('Абсолютный блок допустим только вместе с образом RP2350.')
    expected_count = app_blocks[0][1]
    block_numbers = [number for number, count in app_blocks]
    if (any(count != expected_count for _, count in app_blocks) or
            len(block_numbers) != expected_count or
            len(set(block_numbers)) != expected_count or
            set(block_numbers) != set(range(expected_count))):
        raise ValueError('UF2 содержит неполный набор блоков.')
    return {'family_id': app_family, 'family_ids': [app_family] +
            ([UF2_ABSOLUTE_FAMILY_ID] if absolute_blocks else []),
            'addresses': addresses, 'absolute_block': bool(absolute_blocks)}


def _windows_roots():
    if os.name != 'nt':
        return []
    import ctypes
    from ctypes import wintypes
    kernel32 = ctypes.windll.kernel32
    kernel32.GetLogicalDrives.restype = wintypes.DWORD
    kernel32.GetDriveTypeW.argtypes = [wintypes.LPCWSTR]
    kernel32.GetDriveTypeW.restype = wintypes.UINT
    mask = kernel32.GetLogicalDrives()
    roots = []
    for index in range(26):
        if mask & (1 << index):
            root = '%s:\\' % chr(ord('A') + index)
            drive_type = kernel32.GetDriveTypeW(ctypes.c_wchar_p(root))
            if drive_type in (2, 3):  # removable or fixed; BOOTSEL varies by host
                roots.append(root)
    return roots


def _volume_label(root):
    return _volume_info(root)[0]


def _volume_info(root):
    """Return the mounted volume label and serial number, when available."""
    if os.name != 'nt':
        return '', None
    import ctypes
    from ctypes import wintypes
    kernel32 = ctypes.windll.kernel32
    kernel32.GetVolumeInformationW.argtypes = [wintypes.LPCWSTR, wintypes.LPWSTR, wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD), ctypes.POINTER(wintypes.DWORD), ctypes.POINTER(wintypes.DWORD),
        wintypes.LPWSTR, wintypes.DWORD]
    kernel32.GetVolumeInformationW.restype = wintypes.BOOL
    label = ctypes.create_unicode_buffer(261)
    filesystem = ctypes.create_unicode_buffer(261)
    serial = wintypes.DWORD()
    if kernel32.GetVolumeInformationW(ctypes.c_wchar_p(root), label, len(label),
                                      ctypes.byref(serial), None, None,
                                      filesystem, len(filesystem)):
        return label.value, int(serial.value)
    return '', None


def discover_uf2_drives(roots=None):
    """Return volumes confirmed by INFO_UF2.TXT and a recognized RP family."""
    candidates = _windows_roots() if roots is None else [str(root) for root in roots]
    found = []
    for root_text in candidates:
        root = Path(root_text)
        try:
            info = (root / 'INFO_UF2.TXT').read_text(encoding='utf-8-sig', errors='replace')
        except OSError:
            info = ''
        label, volume_serial = _volume_info(root_text)
        label = label.strip()
        fields = {}
        for line in info.splitlines():
            key, separator, value = line.partition(':')
            if separator:
                fields[key.strip().casefold()] = value.strip()
        board_id = fields.get('board-id', '').upper()
        model = fields.get('model', '').casefold()
        bootloader = any(line.strip().casefold().startswith('uf2 bootloader')
                         for line in info.splitlines())
        family_ids = BOARD_FAMILIES.get(board_id)
        model_matches = 'rp2' in model
        if not family_ids or not bootloader or not model_matches:
            continue
        found.append({'root': str(root), 'label': label or board_id, 'board_id': board_id,
                      'family_ids': sorted(family_ids), 'volume_serial': volume_serial})
    return sorted(found, key=lambda item: item['root'].casefold())


def copy_uf2_to_drive(image, drive, expected_family, allow_absolute_block=False):
    """Submit a validated UF2 directly to a matching BOOTSEL volume.

    The ROM virtual disk consumes UF2 blocks by their contents as the host writes
    them, so a temporary filename, read-back, or rename cannot act as a commit
    point. Returning the destination means every byte was accepted by the host
    file API and flush/fsync/close completed; it does not prove that flash programming
    or application startup completed. Any disconnect/error remains a transfer
    failure because the service cannot infer completion from disappearance alone.
    The selected volume serial is also rechecked immediately before writing to
    detect a different volume mounted at the same path.
    """
    source = Path(image).resolve(strict=True)
    data = source.read_bytes()
    family = _uf2_family_id_from_data(data, allow_absolute_block)
    if family != int(expected_family):
        raise ValueError('UF2 не подходит выбранной плате (family ID 0x%08X).' % family)
    try:
        root = Path(drive['root']).resolve(strict=True)
    except OSError as exc:
        raise ValueError('Выбранный загрузочный том больше недоступен. Повторите поиск BOOTSEL.') from exc
    matching_drive = next((item for item in discover_uf2_drives([str(root)])
                           if item['root'] == str(root)), None)
    if matching_drive is None:
        raise ValueError('Выбранный диск больше не распознаётся как BOOTSEL. Нажмите «Повторить поиск».')
    if not matching_drive.get('volume_serial') or not drive.get('volume_serial'):
        raise ValueError('Загрузочный том не сообщает устойчивый серийный номер. Передача заблокирована; выберите устройство с доступной идентификацией.')
    if matching_drive.get('volume_serial') != drive.get('volume_serial'):
        raise ValueError('Загрузочный том сменился после поиска. Повторите поиск и выберите устройство заново.')
    if (not drive.get('board_id') or
            str(matching_drive.get('board_id', '')).casefold() != str(drive.get('board_id', '')).casefold()):
        raise ValueError('Идентификатор платы BOOTSEL изменился после выбора. Повторите поиск и выберите плату заново.')
    if os.path.normcase(str(matching_drive['root'])) != os.path.normcase(str(root)):
        raise ValueError('Адрес BOOTSEL-тома изменился после выбора. Повторите поиск.')
    if family not in matching_drive['family_ids']:
        raise ValueError('UF2 не подходит семейству выбранного BOOTSEL-диска.')
    if (root / source.name).resolve() == source:
        raise ValueError('Файл UF2 уже находится на загрузочном диске.')
    stem, suffix = source.stem, source.suffix
    destination = root / source.name
    index = 2
    try:
        while True:
            try:
                # Open the final UF2 directly: BOOTSEL's ROM interprets UF2 block
                # writes by content, regardless of filename or later rename.
                with destination.open('xb') as target:
                    view = memoryview(data)
                    while view:
                        written = target.write(view)
                        if written is None or written <= 0:
                            raise OSError('запись остановилась до передачи всего UF2')
                        view = view[written:]
                    target.flush()
                    # Request an OS-level flush (FlushFileBuffers on Windows) so
                    # buffered writes alone cannot be reported as confirmed.
                    os.fsync(target.fileno())
                break
            except FileExistsError:
                destination = root / ('%s-%d%s' % (stem, index, suffix))
                index += 1
    except OSError as exc:
        raise ValueError('Передача UF2 на %s не подтверждена: %s. Плата могла отключиться во время записи; проверьте BOOTSEL и повторите передачу. Исходный UF2 сохранён: %s' %
                         (drive.get('label') or root, exc, source)) from exc
    return str(destination)
