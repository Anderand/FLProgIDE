"""Offline structural validation for ESP8266 firmware images.

Accepted formats follow the installed ESP8266 Arduino core 3.1.2 esptool
``ESP8266ROMFirmwareImage`` (E9) and ``ESP8266V2FirmwareImage`` (EA)
layouts.  The core's ``elf2bin.py`` output is also accepted: its E9 eboot
image occupies 4096 bytes (including 0xAA fill), followed by an E9 app image;
it stores the complete-image length and eboot CRC in app payload bytes
4112..4119.  Those two words are zeroed when calculating the CRC.

This module only parses bytes.  It never invokes esptool, a compiler, a port,
or any device/network operation.
"""

from __future__ import annotations

import binascii
import struct


_E9 = 0xE9
_EA = 0xEA
_CHECKSUM_SEED = 0xEF
_MAX_SEGMENTS = 16
_ELF2BIN_EBOOT_SIZE = 4096
_ELF2BIN_CRC_SIZE_OFFSET = _ELF2BIN_EBOOT_SIZE + 16
_ELF2BIN_CRC_VALUE_OFFSET = _ELF2BIN_CRC_SIZE_OFFSET + 4


def _fail(message):
    raise ValueError("Некорректный образ ESP8266: " + message)


def _parse_e9(data, offset=0, limit=None, checksum_zero_ranges=()):
    """Parse one core-3.1.2 E9 image and return checksum position/end."""
    if limit is None:
        limit = len(data)
    if offset < 0 or limit > len(data) or offset + 8 > limit:
        _fail("усечённый заголовок E9")
    magic, count, _mode, _size_freq, _entry = struct.unpack_from("<BBBBI", data, offset)
    if magic != _E9:
        _fail("ожидался заголовок E9")
    if not 1 <= count <= _MAX_SEGMENTS:
        _fail("число сегментов должно быть от 1 до предела esptool (16)")

    pos = offset + 8
    checksum = _CHECKSUM_SEED
    for _ in range(count):
        if pos + 8 > limit:
            _fail("усечён заголовок сегмента")
        _address, size = struct.unpack_from("<II", data, pos)
        pos += 8
        if size == 0:
            _fail("сегмент имеет нулевой размер")
        if size > limit - pos:
            _fail("данные сегмента обрезаны")
        for index, byte in enumerate(data[pos:pos + size], pos):
            if not any(start <= index < end for start, end in checksum_zero_ranges):
                checksum ^= byte
        pos += size

    # esptool aligns the file position to a 16-byte boundary, then reads the
    # checksum from the preceding byte (align_file_position in core 3.1.2).
    checksum_pos = (pos // 16) * 16 + 15
    if checksum_pos >= limit:
        _fail("отсутствует байт контрольной суммы")
    if data[checksum_pos] != checksum:
        _fail("не совпадает контрольная сумма сегментов")
    return {"segments": count, "checksum": checksum, "checksum_pos": checksum_pos,
            "end": checksum_pos + 1}


def _crc8266(data):
    """CRC used by the core's elf2bin.py eboot image metadata."""
    crc = 0xFFFFFFFF
    for byte in data:
        for bit_mask in (0x80, 0x40, 0x20, 0x10, 0x08, 0x04, 0x02, 0x01):
            carry = crc & 0x80000000
            if byte & bit_mask:
                carry = 0 if carry else 1
            crc = (crc << 1) & 0xFFFFFFFF
            if carry:
                crc ^= 0x04C11DB7
    return crc


def _parse_ea(data):
    """Validate esptool's OTA V2 image and its appended ESP8266 CRC32."""
    if len(data) < 16:
        _fail("усечённый заголовок EA")
    _magic, first_count, _mode, _size_freq, _entry = struct.unpack_from("<BBBBI", data, 0)
    if first_count != 4:
        _fail("в заголовке EA ожидалось значение сегмента 4")
    pos = 8
    if pos + 8 > len(data):
        _fail("отсутствует сегмент irom в образе EA")
    _address, irom_size = struct.unpack_from("<II", data, pos)
    pos += 8
    if irom_size == 0 or irom_size % 16:
        _fail("размер сегмента irom EA должен быть ненулевым и кратным 16")
    if irom_size > len(data) - pos:
        _fail("данные сегмента irom EA обрезаны")
    pos += irom_size
    inner = _parse_e9(data, pos)
    crc_pos = inner["end"]
    if len(data) != crc_pos + 4:
        _fail("после образа EA ожидался только 4-байтовый CRC")
    stored_crc = struct.unpack_from("<I", data, crc_pos)[0]
    # Match esp8266_crc32() in core esptool 3.1.2.
    actual_crc = binascii.crc32(data[:crc_pos], 0) & 0xFFFFFFFF
    if actual_crc & 0x80000000:
        actual_crc ^= 0xFFFFFFFF
    if stored_crc != actual_crc:
        _fail("не совпадает CRC образа EA")
    return {"format": "ESP8266 EA OTA V2", "segments": inner["segments"] + 1,
            "size": len(data), "checksum_valid": True, "crc_valid": True}


def _validate_elf2bin(data):
    """Recognize the exact two-image envelope emitted by local elf2bin.py."""
    if len(data) <= _ELF2BIN_CRC_VALUE_OFFSET + 4:
        return None
    if data[_ELF2BIN_EBOOT_SIZE] != _E9:
        return None
    first = _parse_e9(data, 0, _ELF2BIN_EBOOT_SIZE)
    if any(byte != 0xAA for byte in data[first["end"]:_ELF2BIN_EBOOT_SIZE]):
        _fail("заполнение eboot elf2bin должно состоять из байтов 0xAA")
    # elf2bin writes its two CRC words into the first eight app payload bytes
    # after calculating the segment checksum; those reserved bytes were zero
    # when that checksum was generated.
    second = _parse_e9(
        data, _ELF2BIN_EBOOT_SIZE,
        checksum_zero_ranges=((_ELF2BIN_CRC_SIZE_OFFSET, _ELF2BIN_CRC_VALUE_OFFSET + 4),),
    )
    if second["end"] > len(data):
        _fail("образ приложения elf2bin обрезан")
    declared_size = struct.unpack_from("<I", data, _ELF2BIN_CRC_SIZE_OFFSET)[0]
    declared_crc = struct.unpack_from("<I", data, _ELF2BIN_CRC_VALUE_OFFSET)[0]
    if declared_size != len(data):
        _fail("размер в метаданных elf2bin не совпадает с файлом")
    crc_data = bytearray(data)
    crc_data[_ELF2BIN_CRC_SIZE_OFFSET:_ELF2BIN_CRC_VALUE_OFFSET + 4] = b"\0" * 8
    if _crc8266(crc_data) != declared_crc:
        _fail("не совпадает CRC elf2bin")
    return {"format": "ESP8266 elf2bin E9 + eboot CRC", "segments": first["segments"] + second["segments"],
            "size": len(data), "checksum_valid": True, "crc_valid": True}


def validate_esp8266_image(data: bytes) -> dict:
    """Validate an ESP8266 firmware BIN without accessing hardware.

    Returns a small stable summary for UI consumers. Raises ``ValueError``
    with a Russian explanation for malformed, truncated, or corrupt data.
    """
    if not isinstance(data, bytes):
        _fail("ожидались байтовые данные")
    if len(data) < 8:
        _fail("файл слишком короткий")
    magic = data[0]
    if magic == _EA:
        return _parse_ea(data)
    if magic != _E9:
        _fail("неверная сигнатура (ожидалась E9 или EA)")

    # elf2bin has two E9 images with a fixed 4096-byte eboot area and CRC
    # metadata embedded in the app payload. Check this envelope before the
    # generic standalone E9 path.
    try:
        elf2bin = _validate_elf2bin(data)
    except ValueError:
        raise
    if elf2bin is not None:
        return elf2bin

    image = _parse_e9(data)
    if image["end"] != len(data):
        _fail("лишние данные после контрольной суммы E9")
    return {"format": "ESP8266 E9 ROM", "segments": image["segments"],
            "size": len(data), "checksum_valid": True, "crc_valid": None}
