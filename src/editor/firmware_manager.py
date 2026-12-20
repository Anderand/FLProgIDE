"""Local, file-only firmware profile, memory and package validation."""
from __future__ import annotations

import csv
import ast
import copy
import hashlib
import json
import os
import re
import struct
from pathlib import Path, PurePosixPath

from board_service import BoardService, split_fqbn
from shared_build_cache import regular_files
from uf2_service import UF2_ABSOLUTE_FAMILY_ID, parse_uf2_data
from firmware_hash import read_hashed_file, sha256_file


STM32_OTA = {
    1: {'flash_size': 1024 * 1024, 'application_address': 0x08010000, 'staging_address': 0x08080000},
    2: {'flash_size': 512 * 1024, 'application_address': 0x08010000, 'staging_address': 0x08040000},
    3: {'flash_size': 256 * 1024, 'application_address': 0x08008000, 'staging_address': 0x08020000},
    4: {'flash_size': 512 * 1024, 'application_address': 0x08008000, 'staging_address': 0x08040000},
}
ESP_CHIP_IDS = {'esp32': 0, 'esp32s2': 2, 'esp32c3': 5, 'esp32s3': 9,
                'esp32c2': 12, 'esp32c6': 13, 'esp32h2': 16}
UF2_FAMILIES = {'rp2040': 0xe48bff56, 'rp2350-arm-s': 0xe48bff59,
                'rp2350-riscv': 0xe48bff5a}
AVR_FLASH_BYTES = {'atmega328p': 32768, 'atmega168': 16384, 'atmega2560': 262144,
                   'atmega32u4': 32768, 'atmega4809': 49152}
PROTECTION_LINKS = {
    'stm32': ['https://www.st.com/content/ccc/resource/technical/document/programming_manual/10/98/e8/d4/2b/51/4b/f5/CD00283419.pdf/files/CD00283419.pdf/jcr%3Acontent/translations/en.CD00283419.pdf',
              'https://www.st.com/resource/en/reference_manual/dm00031020-stm32f405415-stm32f407417-stm32f427437-and-stm32f429439-advanced-arm-based-32-bit-mcus-stmicroelectronics.pdf',
              'https://www.st.com/content/st_com/en/technical-documents/an5347-introduction-to-arm-trustzone-features-on-stm32l5-stm32u5-and-stm32u3-mcus-stmicroelectronics_asset/chunk-003-topic-an5347-rdp.html',
              'https://www.st.com/resource/en/application_note/an6008-getting-started-with-debug-authentication-da-for-stm32h5-mcus-stmicroelectronics.pdf'],
    'esp32': ['https://docs.espressif.com/projects/esp-idf/en/stable/esp32c3/api-guides/partition-tables.html',
              'https://docs.espressif.com/projects/esp-idf/en/stable/esp32/security/secure-boot-v2.html',
              'https://docs.espressif.com/projects/esp-idf/en/stable/esp32c3/security/flash-encryption.html'],
    'esp8266': ['https://docs.espressif.com/projects/esp-faq/en/latest/software-framework/security.html',
                'https://arduino-esp8266.readthedocs.io/en/stable/ota_updates/readme.html'],
    'avr': ['https://ww1.microchip.com/downloads/en/DeviceDoc/ATmega48A-PA-88A-PA-168A-PA-328-P-DS-DS40002061A.pdf'],
    'sam': ['https://www.microchip.com/content/dam/mchp/documents/OTH/ProductDocuments/DataSheets/Atmel-11057-32-bit-Cortex-M3-Microcontroller-SAM3X-SAM3A_Datasheet.pdf'],
    'nrf52': ['https://docs.nordicsemi.com/r/bundle/ps_nrf52840/page/dif.html'],
    'rp2040': ['https://datasheets.raspberrypi.com/rp2040/rp2040-datasheet.pdf'],
    'rp2350': ['https://pip-assets.raspberrypi.com/categories/1260-security/documents/RP-009377-WP-1-Understanding%20RP2350_s%20security%20features.pdf'],
}


def _board_properties(cli, config, fqbn):
    base, selected = split_fqbn(fqbn)
    vendor, arch, board = base.split(':')
    service = BoardService(cli, config, Path(config).parent)
    platform = service._installed_platform(vendor, arch)
    if not platform:
        return None, None, None
    details = service.details(fqbn)
    board = split_fqbn(details['fqbn'])[0].split(':')[2]
    raw = {}
    for filename in ('boards.txt', 'boards.local.txt'):
        source = platform['folder'] / filename
        if source.is_file():
            for line in source.read_text(encoding='utf-8-sig').splitlines():
                if line.startswith(board + '.') and '=' in line:
                    key, value = line.split('=', 1)
                    raw[key[len(board) + 1:]] = value.strip()
    if 'name' not in raw:
        return platform, None, None
    menus = {}
    for key in raw:
        parts = key.split('.')
        if len(parts) == 3 and parts[0] == 'menu':
            menus.setdefault(parts[1], []).append(parts[2])
    props = {key: value for key, value in raw.items() if not key.startswith('menu.')}
    for menu, choices in menus.items():
        choice = selected.get(menu, choices[0])
        if choice not in choices:
            raise ValueError('Неизвестное значение параметра платы %s: %s' % (menu, choice))
        prefix = 'menu.' + menu + '.' + choice + '.'
        props.update({key[len(prefix):]: value for key, value in raw.items() if key.startswith(prefix)})
    return platform, props, details


def _integer(value):
    if isinstance(value, str):
        match = re.fullmatch(r'\s*(0x[0-9a-f]+|[0-9]+)\s*((?:[kKmM](?:[bB](?:[iI][bB])?)?)?)\s*', value)
        if match:
            number = int(match.group(1), 0)
            suffix = match.group(2)[:1].casefold()
            return number * (1024 if suffix == 'k' else 1024 * 1024 if suffix == 'm' else 1)
    try:
        return int(value, 0)
    except (TypeError, ValueError):
        try:
            return int(value)
        except (TypeError, ValueError):
            return None


def _linker_constant(value):
    """Evaluate only integer constants and basic arithmetic from linker scripts."""
    value = re.sub(r'\b([0-9]+)([kKmM])\b',
                   lambda match: str(int(match.group(1)) * (1024 if match.group(2).casefold() == 'k' else 1024 * 1024)),
                   value.strip())
    try:
        node = ast.parse(value, mode='eval').body
    except (SyntaxError, AttributeError):
        return None
    def visit(item):
        if isinstance(item, ast.Constant) and isinstance(item.value, int) and not isinstance(item.value, bool):
            return item.value
        if isinstance(item, ast.Num) and isinstance(item.n, int):
            return item.n
        if isinstance(item, ast.UnaryOp) and isinstance(item.op, (ast.UAdd, ast.USub)):
            result = visit(item.operand)
            return result if isinstance(item.op, ast.UAdd) else -result
        if isinstance(item, ast.BinOp) and isinstance(item.op, (ast.Mult, ast.Add, ast.Sub, ast.FloorDiv)):
            left, right = visit(item.left), visit(item.right)
            if isinstance(item.op, ast.Mult):
                return left * right
            if isinstance(item.op, ast.Add):
                return left + right
            if isinstance(item.op, ast.Sub):
                return left - right
            if not right or left % right:
                raise ValueError('non-integer linker division')
            return left // right
        raise ValueError('unsupported linker expression')
    try:
        result = visit(node)
    except (ValueError, TypeError, ZeroDivisionError):
        return None
    return result if result >= 0 else None


def _partition_csv(path):
    entries = []
    try:
        with Path(path).open('r', encoding='utf-8-sig', newline='') as stream:
            for row in csv.reader(stream):
                if not row or row[0].strip().startswith('#'):
                    continue
                if len(row) < 5:
                    raise ValueError('Некорректная строка partitions.csv.')
                label, kind, subtype, offset, size = [part.strip() for part in row[:5]]
                type_value = {'app': 0, 'data': 1}.get(kind.casefold(), _integer(kind))
                subtype_value = _partition_subtype(kind, subtype)
                length = _integer(size)
                if type_value is None or subtype_value is None or length is None or length <= 0:
                    raise ValueError('Не удалось разобрать запись partitions.csv: ' + label)
                previous_end = max((entry['offset'] + entry['size'] for entry in entries), default=0x9000)
                start = _integer(offset)
                if start is None:
                    alignment = 0x10000 if type_value == 0 else 0x1000
                    start = ((previous_end + alignment - 1) // alignment) * alignment
                alignment = 0x10000 if type_value == 0 else 0x1000
                if start % alignment:
                    raise ValueError('Раздел %s не выровнен по границе 0x%X.' % (label, alignment))
                if any(start < entry['offset'] + entry['size'] and start + length > entry['offset'] for entry in entries):
                    raise ValueError('Разделы partitions.csv пересекаются: ' + label)
                entries.append({'label': label, 'type': type_value, 'subtype': subtype_value,
                                'offset': start, 'size': length})
    except OSError as exc:
        raise ValueError('Не удалось прочитать таблицу разделов: ' + str(exc))
    _validate_partition_semantics(entries)
    return entries


def _validate_partition_semantics(entries):
    labels = [entry['label'] for entry in entries]
    if len(labels) != len(set(labels)):
        raise ValueError('Имена разделов partitions.csv должны быть уникальными.')
    if any(entry['offset'] < 0x9000 for entry in entries):
        raise ValueError('Раздел ESP32 пересекает зарезервированную область таблицы разделов.')
    ota_data = [entry for entry in entries if entry['type'] == 1 and entry['subtype'] == 0]
    if len(ota_data) > 1 or (ota_data and ota_data[0]['size'] != 0x2000):
        raise ValueError('Раздел otadata ESP32 должен быть единственным и иметь размер 0x2000.')
    ota_apps = [entry for entry in entries if entry['type'] == 0 and 0x10 <= entry['subtype'] < 0x20]
    if len({entry['subtype'] for entry in ota_apps}) != len(ota_apps):
        raise ValueError('Индексы OTA-разделов приложения ESP32 должны быть уникальными.')


def _partition_subtype(kind, subtype):
    value = subtype.casefold()
    data_types = {'ota': 0, 'phy': 1, 'nvs': 2, 'coredump': 3, 'nvs_keys': 4,
                  'efuse': 5, 'undefined': 0xff, 'fat': 0x81, 'spiffs': 0x82,
                  'littlefs': 0x83}
    if kind.casefold() == 'data' and value in data_types:
        return data_types[value]
    if value == 'ota':
        return 0
    if kind.casefold() == 'app' and value.startswith('ota_') and value[4:].isdigit():
        return 0x10 + int(value[4:])
    if value == 'factory':
        return 0
    if value == 'test':
        return 0x20
    parsed = _integer(value)
    return parsed


def parse_partition_table(data):
    entries = []
    if len(data) % 32:
        raise ValueError('Длина бинарной таблицы разделов не кратна 32 байтам.')
    digest = hashlib.md5()
    ended = False
    md5_seen = False
    for offset in range(0, len(data), 32):
        entry = data[offset:offset + 32]
        if entry == b'\xff' * 32:
            ended = True
            if any(byte != 0xff for byte in data[offset:]):
                raise ValueError('После конца таблицы разделов есть посторонние данные.')
            break
        if md5_seen:
            raise ValueError('Записи разделов идут после завершающей MD5 подписи.')
        magic = struct.unpack_from('<H', entry)[0]
        if magic == 0xebeb:
            if entry[:16] != b'\xeb\xeb' + b'\xff' * 14 or md5_seen or entry[16:] != digest.digest():
                raise ValueError('Контрольная сумма MD5 таблицы разделов ESP32 неверна.')
            md5_seen = True
            continue
        if magic != 0x50aa:
            raise ValueError('Повреждена бинарная таблица разделов ESP32.')
        kind, subtype, start, size = struct.unpack_from('<BBII', entry, 2)
        label = entry[12:28].split(b'\0', 1)[0].decode('ascii', 'replace')
        entries.append({'label': label, 'type': kind, 'subtype': subtype, 'offset': start, 'size': size})
        digest.update(entry)
    if not ended:
        raise ValueError('В таблице разделов отсутствует end-of-table marker.')
    if not entries:
        raise ValueError('Таблица разделов ESP32 пуста или повреждена.')
    if any(entry['size'] <= 0 for entry in entries):
        raise ValueError('Таблица разделов содержит пустой раздел.')
    ordered = sorted(entries, key=lambda entry: entry['offset'])
    if any(right['offset'] < left['offset'] + left['size'] for left, right in zip(ordered, ordered[1:])):
        raise ValueError('Разделы в бинарной таблице ESP32 пересекаются.')
    _validate_partition_semantics(entries)
    return entries


def _partitions_profile(platform, props, project=None):
    scheme = props.get('build.partitions')
    candidates = []
    if project:
        candidates.append(Path(project) / 'partitions.csv')
    if scheme:
        candidates.extend((platform['folder'] / 'tools/partitions' / (scheme + '.csv'),
                          platform['folder'] / 'variants' / props.get('build.variant', '') / 'partitions.csv'))
    for path in candidates:
        if path.is_file():
            entries = _partition_csv(path)
            return {'scheme': scheme, 'csv': str(path.resolve()), 'raw_entries': entries,
                    'entries': [_partition_row(e['label'], e['offset'], e['offset'] + e['size'],
                                               e['label'] + ' (%s/%02X)' % ('app' if e['type'] == 0 else 'data', e['subtype']))
                                for e in entries],
                    'known': True, 'source': str(path.resolve())}
    return {'scheme': scheme, 'csv': None, 'entries': [], 'known': False, 'source': None}


def _linker_regions(platform, props):
    """Read only linker memory regions referenced by the selected board properties."""
    variant = props.get('build.variant', '')
    candidates = []
    for key in ('build.ldscript', 'build.flash_ld', 'build.linker_script'):
        value = props.get(key, '')
        if not value:
            continue
        basename = Path(value.replace('\\', '/')).name
        relative = Path(value.replace('\\', '/'))
        if not relative.is_absolute() and '..' not in relative.parts:
            candidates.append(platform['folder'] / relative)
        candidates.extend((platform['folder'] / 'variants' / variant / basename,
                           platform['folder'] / 'variants' / variant / 'linker_scripts/gcc' / basename,
                           platform['folder'] / 'tools/sdk/ld' / basename,
                           platform['folder'] / basename))
    if variant:
        candidates.extend((platform['folder'] / 'variants' / variant / 'linker_scripts/gcc/flash.ld',
                           platform['folder'] / 'variants' / variant / 'linker_script.ld',
                           platform['folder'] / 'variants' / variant / 'linker_scripts/flash.ld'))
    for path in dict.fromkeys(candidates):
        if not path.is_file():
            continue
        try:
            text = path.read_text(encoding='utf-8', errors='replace')
        except OSError:
            continue
        text = re.sub(r'/\*.*?\*/|//[^\r\n]*', '', text, flags=re.S)
        regions = []
        for match in re.finditer(r'(?im)^\s*([A-Za-z_][\w.]*)\s*(?:\([^)]*\))?\s*:\s*(?:ORIGIN|org)\s*=\s*([^,\r\n]+)\s*,\s*(?:LENGTH|len)\s*=\s*([^,\r\n]+)', text):
            start, length = _linker_constant(match.group(2)), _linker_constant(match.group(3))
            if start is not None and length is not None and length > 0:
                regions.append({'name': match.group(1), 'start': start, 'size': length,
                                'end': start + length, 'source': str(path.resolve())})
        if regions:
            return regions
    return []


def resolve_profile(cli, config, fqbn, project=None):
    """Resolve a full FQBN from installed local board metadata only."""
    try:
        base, _options = split_fqbn(fqbn)
        vendor, architecture, board = base.split(':')
    except (ValueError, AttributeError):
        raise ValueError('Укажите полный FQBN выбранной платы.')
    platform, props, details = _board_properties(cli, config, fqbn)
    if not platform or not props or not details:
        raise ValueError('FQBN не найден среди установленных профилей: ' + fqbn)
    package_maximum = _integer(props.get('upload.maximum_size'))
    application_address = None
    flash_base, flash_size = None, None
    flash_known = False
    app_known = package_maximum is not None and package_maximum > 0
    ota = {'supported': False, 'layout': None, 'capacity': None,
           'staging_address': None, 'known': False, 'source': None}
    source = str(platform['folder'])
    if architecture == 'stm32':
        try:
            from stm32_service import board_profile
            profile = board_profile(cli, config, fqbn)
        except ValueError:
            profile = None
        if profile:
            application_address = profile['address']
            package_maximum = profile['maximum']
            app_known = True
            layout = profile.get('layout')
            if layout in STM32_OTA:
                geometry = STM32_OTA[layout]
                flash_base, flash_size = 0x08000000, geometry['flash_size']
                flash_known = True
                ota = {'supported': True, 'layout': layout,
                       'capacity': geometry['staging_address'] - geometry['application_address'],
                       'staging_address': geometry['staging_address'], 'known': True,
                       'source': 'FLProg_Network/src/service/flprogStm32OtaFlash.h'}
    partitions = {'scheme': None, 'csv': None, 'entries': [], 'known': False, 'source': None}
    if architecture in ('esp32', 'esp8266'):
        partitions = _partitions_profile(platform, props, project)
        if architecture == 'esp32' and partitions['known']:
            raw_entries = partitions['raw_entries']
            apps = [entry for entry in raw_entries if entry['type'] == 0 and entry['subtype'] in (0, 0x10, 0x11)]
            ota_data = [entry for entry in raw_entries if entry['type'] == 1 and entry['subtype'] == 0]
            slots = [entry for entry in apps if entry['subtype'] in (0x10, 0x11)]
            selected_app = next((entry for entry in apps if entry['subtype'] == 0),
                                next((entry for entry in slots if entry['subtype'] == 0x10), None))
            if selected_app:
                application_address = selected_app['offset']
                package_maximum = min(package_maximum, selected_app['size']) if package_maximum else selected_app['size']
            if len(slots) >= 2 and ota_data:
                ota = {'supported': True, 'layout': partitions['scheme'],
                       'capacity': min(entry['size'] for entry in slots),
                       'staging_address': None, 'known': True, 'source': partitions['source']}
            else:
                ota = {'supported': False, 'layout': partitions['scheme'], 'capacity': None,
                       'staging_address': None, 'known': True, 'source': partitions['source']}
            partitions['entries'] = [_partition_row(e['label'], e['offset'], e['offset'] + e['size'],
                e['label'] + ' (%s/%02X)' % ('app' if e['type'] == 0 else 'data', e['subtype'])) for e in raw_entries]
        if architecture == 'esp8266':
            ota = {'supported': bool(props.get('upload.tool') or props.get('build.flash_mode')),
                   'layout': props.get('build.flash_size'), 'capacity': None,
                   'staging_address': None, 'known': package_maximum is not None and flash_known,
                   'source': source}
    chip = (props.get('build.chip') or props.get('build.mcu', '')).casefold().replace('-', '').replace('_', '')
    if architecture == 'esp32':
        flash_size = _integer(props.get('build.flash_size'))
        flash_base = 0
        flash_known = flash_size is not None
    if architecture == 'esp8266':
        flash_size = _integer(props.get('build.flash_size') or props.get('build.flash_size_bytes'))
        flash_base = 0
        flash_known = flash_size is not None
    model = props.get('build.chip') or props.get('build.product_line') or props.get('build.mcu', '')
    if not model or '{' in model or '}' in model:
        model = props.get('build.board') or props.get('build.variant') or board
    model_raw = ' '.join((str(model), board, props.get('build.variant', ''), props.get('build.board', ''))).casefold()
    model_key = str(model).casefold().replace('-', '').replace('_', '')
    if architecture == 'mbed_nano':
        model_key = 'rp2040' if board == 'nanorp2040connect' else 'nrf52840' if board == 'nano33ble' else model_key
    if architecture == 'sam' and board in ('arduino_due_x', 'arduino_due_x_dbg'):
        model_key = 'sam3x8e'
    if architecture == 'rp2040' or model_key.startswith('rp2040'):
        if any(token in model_raw for token in ('2350', 'pico2', '2040_2')) or board.casefold().endswith('pico2'):
            model_key = 'rp2350'
        elif 'rp2040' in model_key or 'rpipico' in model_key or 'flprog_rp2040' in model_raw:
            model_key = 'rp2040'
    if architecture == 'rp2040' or model_key in ('rp2040', 'rp2350'):
        flash_size = _integer(props.get('build.flash_total') or props.get('build.flash_size'))
        flash_base = 0x10000000
        flash_known = flash_size is not None
        flash_length = _integer(props.get('build.flash_length'))
        if flash_length:
            package_maximum = min(package_maximum, flash_length) if package_maximum else flash_length
        if application_address is None:
            application_address = flash_base
    linker_regions = _linker_regions(platform, props)
    linker_app = None
    if architecture == 'sam':
        linker_app = next((region for region in linker_regions if region['name'].casefold() in ('flash', 'rom')), None)
    elif model_key == 'nrf52840':
        linker_app = next((region for region in linker_regions if region['name'].casefold() == 'flash'), None)
    elif model_key in ('rp2040', 'rp2350'):
        linker_app = next((region for region in linker_regions if region['name'].casefold() == 'flash'), None)
    elif architecture == 'esp8266':
        linker_app = next((region for region in linker_regions if region['name'].casefold().startswith('irom0_0_seg')),
                          next((region for region in linker_regions if 'flash' in region['name'].casefold()), None))
    if linker_app:
        if architecture != 'esp8266':
            application_address = linker_app['start']
        package_maximum = min(package_maximum, linker_app['size']) if package_maximum else linker_app['size']
        if architecture == 'sam':
            flash_base, flash_size, flash_known = linker_app['start'], linker_app['size'], True
        # The installed Nano RP2040 Connect package links against a board-specific
        # 16 MiB FLASH region. For this exact board that is the physical flash
        # geometry, unlike generic RP linker regions that may omit reservations.
        if architecture == 'mbed_nano' and board == 'nanorp2040connect' and linker_app['name'].casefold() == 'flash':
            flash_base, flash_size, flash_known = linker_app['start'], linker_app['size'], True
    app_known = package_maximum is not None and package_maximum > 0
    if architecture == 'esp8266':
        ota.update({'supported': True, 'capacity': None,
                    'known': bool(package_maximum and (flash_known or linker_app)),
                    'source': linker_app['source'] if linker_app else source})
    if architecture == 'avr':
        flash_size = AVR_FLASH_BYTES.get(chip)
        flash_base = 0
        flash_known = flash_size is not None
        application_address = 0 if package_maximum is not None else None
    if model_key == 'nrf52840':
        flash_base, flash_size, flash_known = 0, 1024 * 1024, True
    if architecture == 'esp32' and package_maximum and not ota['known']:
        ota = {'supported': False, 'layout': partitions.get('scheme'), 'capacity': None,
               'staging_address': None, 'known': False,
               'source': partitions.get('source')}
    upload = {'package_maximum': package_maximum,
              'package_maximum_known': package_maximum is not None}
    flash = {'base': flash_base, 'size': flash_size, 'known': flash_known,
             'source': (ota['source'] if architecture == 'stm32' and flash_known else
                       linker_app['source'] if linker_app and flash_known else None)}
    geometry_known = bool(package_maximum and ((architecture == 'avr') or
        (architecture == 'stm32' and application_address is not None) or
        (architecture == 'esp32' and partitions['known'] and flash_known) or
        (architecture == 'esp8266' and flash_known and linker_app is not None) or
        (architecture == 'sam' and linker_app is not None) or
        (architecture == 'rp2040' and flash_known) or
        (model_key in ('rp2040', 'rp2350') and linker_app is not None) or
        (model_key == 'nrf52840' and linker_app is not None and application_address is not None)))
    application = {'address': application_address, 'maximum': package_maximum,
                   'known': app_known, 'source': source if app_known else None,
                   'mcu': model_key, 'geometry_known': geometry_known}
    if architecture == 'esp8266' and linker_app:
        application['address_source'] = 'linker virtual address; not a BIN flash offset'
        application['linker_virtual_address'] = linker_app['start']
    if architecture == 'stm32' and ota.get('known'):
        geometry = STM32_OTA[ota['layout']]
        base_address = 0x08000000
        app_start = geometry['application_address']
        stage_start = geometry['staging_address']
        end_address = base_address + geometry['flash_size']
        partition_rows = [
            _partition_row('Flash', base_address, end_address, 'Аппаратная Flash'),
            _partition_row('Bootloader', base_address, app_start, 'Загрузчик FLProg OTA'),
            _partition_row('Application', app_start, stage_start, 'Слот приложения'),
            _partition_row('Staging', stage_start, end_address, 'OTA staging; первые 0x100 байт служебные'),
        ]
    else:
        partition_rows = partitions.get('entries', [])
    if architecture == 'esp8266' and linker_app:
        partition_rows = [_partition_row('Application', None, None,
            'Лимит linker irom0_0_seg: %d байт; физический BIN offset не определён' % package_maximum)]
    if linker_app and architecture in ('sam', 'mbed_nano') or (linker_app and model_key in ('nrf52840', 'rp2040', 'rp2350')):
        partition_rows = [_partition_row('Application', linker_app['start'], linker_app['end'],
            'Область приложения из linker script: ' + linker_app['source'])]
    if architecture == 'esp32' and partitions.get('raw_entries'):
        app_entries = [e for e in partitions['raw_entries'] if e['type'] == 0 and e['subtype'] in (0, 0x10, 0x11)]
        app_slot = min(app_entries, key=lambda item: item['offset']) if app_entries else None
        if app_slot:
            application_address = app_slot['offset']
            application['address'] = application_address
        flash_entry_end = max(e['offset'] + e['size'] for e in partitions['raw_entries'])
        if flash_size is not None and flash_entry_end > flash_size:
            raise ValueError('Таблица разделов выходит за пределы выбранного размера Flash.')
    if architecture == 'stm32' and application_address is not None and not ota.get('known'):
        partition_rows = [_partition_row('Application', application_address,
            application_address + package_maximum, 'Предел из upload.maximum_size; геометрия сектора не подтверждена')]
    table_entries = partitions.pop('raw_entries', [])
    uf2_family_text = props.get('build.uf2family', '')
    uf2_family_name = next((token for token in UF2_FAMILIES if token in uf2_family_text.casefold()), None)
    if uf2_family_name is None and model_key == 'rp2040':
        uf2_family_name = 'rp2040'
    protection = protection_summary({'fqbn': fqbn, 'architecture': architecture,
                                     'mcu': model_key, 'name': details['name'], 'board': board, 'known': True})
    return {'fqbn': fqbn, 'architecture': architecture, 'vendor': vendor, 'board': board,
            'name': details['name'], 'known': True, 'source': source, 'upload': upload,
            'mcu': model_key, 'uf2_family': uf2_family_name,
            'uf2_absolute_block': '--abs-block' in uf2_family_text.casefold(),
            'memory': {'flash': flash, 'application': application, 'ota': ota,
                       'partitions': dict(partitions, entries=partition_rows, table_entries=table_entries)},
            'protection': protection}


def _policy_value(policy, fqbn):
    if not isinstance(policy, dict):
        return None
    if 'firmware_memory_policies' in policy:
        policy = policy.get('firmware_memory_policies') or {}
        policy = policy.get(fqbn, {})
    value = policy.get('maximum_size') if isinstance(policy, dict) else None
    if value in (None, ''):
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError('Предел размера прошивки должен быть положительным числом байтов.')
    return value


def memory_plan(profile, policy=None):
    fqbn = profile['fqbn']
    package_maximum = profile.get('upload', {}).get('package_maximum')
    policy_maximum = _policy_value(policy, fqbn)
    if package_maximum is not None and policy_maximum is not None and policy_maximum > package_maximum:
        raise ValueError('Предел редактора не может превышать предел выбранной платы (%d байт).' % package_maximum)
    limits = [value for value in (package_maximum, policy_maximum) if value is not None]
    effective = min(limits) if limits else None
    warnings = []
    if package_maximum is None:
        warnings.append('Предел пакета для полного FQBN не подтверждён.')
    if profile['architecture'] == 'esp8266' and profile['memory']['ota'].get('supported'):
        warnings.append('Свободный OTA-размер ESP8266 зависит от состояния устройства и проверяется транспортом во время явной передачи.')
    return {'fqbn': fqbn, 'architecture': profile['architecture'],
            'package_maximum': package_maximum, 'policy_maximum': policy_maximum,
            'effective_maximum': effective, 'limit_known': effective is not None,
            'flash': profile['memory']['flash'], 'application': profile['memory']['application'],
            'ota': profile['memory']['ota'], 'partitions': profile['memory']['partitions'],
            'warnings': warnings}


def _partition_row(name, start, end, purpose):
    return {'name': name, 'start': start, 'end': end,
            'size': max(0, end - start) if start is not None and end is not None else None,
            'purpose': purpose}


def _parse_hex(data):
    upper = 0
    low = None
    high = 0
    eof = False
    records = 0
    for line in data.decode('ascii').splitlines():
        line = line.strip()
        if not line:
            continue
        if eof:
            raise ValueError('Intel HEX содержит записи после EOF.')
        if not line.startswith(':'):
            raise ValueError('Повреждён Intel HEX файл.')
        raw = bytes.fromhex(line[1:])
        if len(raw) < 5 or sum(raw) & 0xff:
            raise ValueError('Неверная контрольная сумма Intel HEX.')
        length, address, record = raw[0], int.from_bytes(raw[1:3], 'big'), raw[3]
        if length != len(raw) - 5:
            raise ValueError('Неверная длина записи Intel HEX.')
        if record == 0:
            if not length:
                raise ValueError('Пустая запись данных Intel HEX.')
            start = upper + address
            low = start if low is None else min(low, start)
            high = max(high, start + length)
            records += 1
        elif record == 1 and length == 0 and address == 0:
            eof = True
        elif record == 4 and length == 2:
            upper = int.from_bytes(raw[4:6], 'big') << 16
        elif record == 2 and length == 2:
            upper = int.from_bytes(raw[4:6], 'big') << 4
        elif record in (3, 5) and length == 4:
            pass
        else:
            raise ValueError('Неподдерживаемая или неверная запись Intel HEX.')
    if low is None or not records or not eof:
        raise ValueError('Intel HEX не содержит полных данных программы/EOF.')
    return {'address': low, 'size': high - low, 'data_size': None}


def _parse_uf2(data, allow_absolute_block=False):
    parsed = parse_uf2_data(data, allow_absolute_block)
    addresses = parsed['addresses']
    ordered = sorted(addresses)
    if any(right[0] < left[0] + left[1] for left, right in zip(ordered, ordered[1:])):
        raise ValueError('Блоки UF2 перекрывают адреса друг друга.')
    low, high = min(address for address, _ in addresses), max(address + size for address, size in addresses)
    return {'address': low, 'size': high - low, 'data_size': sum(size for _, size in addresses),
            'family_id': parsed['family_id'], 'family_ids': parsed['family_ids'],
            'absolute_block': parsed['absolute_block']}


def _artifact_measure(path, profile, data=None):
    path = Path(path)
    if data is None:
        data = path.read_bytes()
    suffix = path.suffix.casefold()
    if suffix == '.hex':
        measure = _parse_hex(data)
    elif suffix == '.uf2':
        measure = _parse_uf2(data, bool(profile.get('uf2_absolute_block')))
    else:
        measure = {'address': None, 'size': len(data), 'data_size': len(data)}
    if profile['architecture'] == 'esp32' and suffix == '.bin' and not path.name.casefold().endswith('.merged.bin'):
        if len(data) < 16 or data[0] != 0xe9:
            raise ValueError('Файл приложения ESP32 не содержит заголовок образа.')
        chip_id = struct.unpack_from('<H', data, 12)[0]
        mcu = (profile.get('memory', {}).get('application', {}).get('mcu') or '').casefold().replace('-', '')
        expected = ESP_CHIP_IDS.get(mcu)
        if expected is None:
            raise ValueError('Для модели ESP32 %s нет подтверждённой карты chip_id; загрузка заблокирована.' % (mcu or 'unknown'))
        if chip_id != expected:
            raise ValueError('Образ ESP32 предназначен для другого MCU (chip_id=%d, ожидался %d).' % (chip_id, expected))
        measure['chip_id'] = chip_id
    if profile['architecture'] == 'esp8266' and suffix == '.bin':
        from esp8266_image import validate_esp8266_image
        measure.update(validate_esp8266_image(data))
    if suffix == '.uf2':
        mcu = str(profile.get('mcu') or '').casefold().replace('-', '')
        family_name = profile.get('uf2_family') or ('rp2040' if mcu == 'rp2040' else None)
        expected_family = UF2_FAMILIES.get(family_name)
        if expected_family is None:
            raise ValueError('Для выбранной модели нет подтверждённого UF2 family ID.')
        allowed_families = {expected_family}
        if profile.get('uf2_absolute_block') and expected_family in (
                UF2_FAMILIES['rp2350-arm-s'], UF2_FAMILIES['rp2350-riscv']):
            allowed_families.add(UF2_ABSOLUTE_FAMILY_ID)
        actual_families = set(measure.get('family_ids') or ())
        if expected_family not in actual_families or not actual_families <= allowed_families:
            raise ValueError('UF2 предназначен для другого семейства плат.')
        flash = profile['memory']['flash']
        if flash.get('known') and flash.get('base') is not None and measure['address'] < flash['base']:
            raise ValueError('UF2 содержит адреса ниже Flash выбранной платы.')
        if flash.get('known') and flash.get('size') is not None and measure['address'] + measure['size'] > flash['base'] + flash['size']:
            raise ValueError('UF2 содержит адреса за пределами Flash выбранной платы.')
        application = profile['memory']['application']
        app_start, app_size = application.get('address'), application.get('maximum')
        if app_start is not None and measure['address'] < app_start:
            raise ValueError('UF2 содержит адреса ниже области приложения.')
        if app_start is not None and app_size is not None and measure['address'] + measure['size'] > app_start + app_size:
            raise ValueError('UF2 содержит адреса выше предела приложения или использует область FS/EEPROM.')
    return measure


def _role(name):
    lowered = name.casefold()
    suffix = Path(name).suffix.casefold()
    if lowered.endswith('.merged.bin'):
        return 'merged_image'
    if 'partitions' in lowered and suffix in ('.bin', '.csv'):
        return 'partition_table'
    if 'bootloader' in lowered:
        return 'bootloader'
    if suffix == '.elf':
        return 'elf'
    if suffix in ('.bin', '.hex', '.uf2'):
        return 'application'
    return 'auxiliary' if suffix in ('.json', '.map', '.txt', '.csv', '.log') else 'unknown'


def _validate_esp_partitions(folder, manifest, profile, roles):
    if profile['architecture'] != 'esp32':
        return
    binaries = [Path(folder) / item['path'] for item in roles if item['role'] == 'partition_table' and item['path'].casefold().endswith('.bin')]
    if not binaries:
        raise ValueError('Экспорт ESP32 не содержит бинарную таблицу разделов *.partitions.bin.')
    actual = parse_partition_table(binaries[0].read_bytes())
    expected = profile['memory']['partitions'].get('entries', [])
    source = profile['memory']['partitions'].get('csv')
    expected_raw = profile['memory']['partitions'].get('table_entries', [])
    if expected_raw and actual != expected_raw:
        raise ValueError('Таблица разделов в экспорте не совпадает с выбранным профилем/partitions.csv (%s).' % (source or 'пакет платы'))
    apps = [entry for entry in actual if entry['type'] == 0 and entry['subtype'] in (0, 0x10, 0x11)]
    ota_slots = [entry for entry in apps if entry['subtype'] in (0x10, 0x11)]
    ota_data = [entry for entry in actual if entry['type'] == 1 and entry['subtype'] == 0]
    if len(ota_slots) >= 2 and ota_data:
        profile['memory']['ota'].update({'supported': True, 'known': True,
            'capacity': min(entry['size'] for entry in ota_slots), 'source': source or 'export partition table'})
    else:
        profile['memory']['ota'].update({'supported': False, 'known': True, 'capacity': None,
                                         'source': source or 'export partition table'})


def validate_build_output(folder, profile, policy=None, mode='wired', sketch_name=None):
    """Validate one fresh CLI output tree before publication or any upload I/O."""
    folder = Path(folder)
    mapping = regular_files(folder)
    roles = [{'path': name, 'role': _role(name), 'extension': Path(name).suffix.lower(),
              'size': path.stat().st_size} for name, path in mapping.items()]
    _validate_esp_partitions(folder, {}, profile, roles)
    applications = [item for item in roles if item['role'] == 'application']
    if not applications:
        raise ValueError('Сборка не создала проверяемый файл приложения.')
    if mode == 'uf2' and profile.get('architecture') != 'rp2040':
        raise ValueError('Режим загрузки UF2 доступен только для семейства RP2040.')
    memory = memory_plan(profile, policy)
    measures = {}
    for item in applications:
        measure = _artifact_measure(folder / item['path'], profile)
        measures[item['path']] = measure
        if memory['effective_maximum'] is not None and measure['size'] > memory['effective_maximum']:
            raise ValueError('Размер приложения %d байт превышает предел %d байт.' %
                             (measure['size'], memory['effective_maximum']))
        start = measure.get('address')
        end = start + measure['size'] if start is not None else None
        address = profile['memory']['application'].get('address')
        maximum = profile['memory']['application'].get('maximum')
        if profile['architecture'] == 'stm32' and start is not None and address is not None and (start < address or end > address + maximum):
            raise ValueError('Адресный диапазон прошивки выходит за пределы приложения STM32.')
        if profile['architecture'] == 'avr' and end is not None and maximum is not None and end > maximum:
            raise ValueError('Intel HEX содержит адреса выше предела приложения AVR.')
    selected = None
    if mode == 'uf2':
        selected = next((item for item in applications if sketch_name and
                         item['path'].casefold() == (sketch_name + '.ino.uf2').casefold()), None)
        if selected is None:
            selected = next((item for item in applications if item['extension'] == '.uf2'), None)
        if selected is None:
            raise ValueError('Сборка выбранного ядра RP2040 не создала UF2-файл.')
    else:
        selected = next((item for item in applications if sketch_name and item['path'].casefold() == (sketch_name + '.ino.bin').casefold()), None)
    if selected is None:
        selected = next((item for item in applications if item['extension'] == '.bin' and not item['path'].casefold().endswith('.merged.bin')), None)
    selected = selected or sorted(applications, key=lambda item: item['path'].casefold())[0]
    if profile['architecture'] in ('esp32', 'esp8266') and selected['extension'] != '.bin':
        raise ValueError('Для безопасной загрузки ESP требуется BIN приложения.')
    if profile['architecture'] == 'stm32':
        if selected['extension'] != '.bin' or not any(item['role'] == 'elf' for item in roles):
            raise ValueError('Для STM32 прошивки нужны BIN и ELF именно этой сборки.')
        from stm32_service import firmware_image
        firmware_image(sketch_name or Path(selected['path']).name[:-len('.ino.bin')], folder, {
            'address': profile['memory']['application']['address'],
            'maximum': profile['memory']['application']['maximum'],
            'layout': profile['memory']['ota']['layout'], 'product': profile.get('mcu', '')})
    if mode == 'network':
        if profile['architecture'] in ('esp32', 'esp8266'):
            if selected['role'] == 'merged_image':
                raise ValueError('Полный merged-образ нельзя передавать как OTA-приложение.')
            if profile['architecture'] == 'esp32' and not profile['memory']['ota'].get('supported'):
                raise ValueError('Выбранная таблица разделов не подтверждает два OTA-слота.')
            if profile['memory']['ota'].get('capacity') and measures[selected['path']]['size'] > profile['memory']['ota']['capacity']:
                raise ValueError('Приложение не помещается в OTA-слот.')
        elif profile['architecture'] == 'stm32':
            if not profile['memory']['ota'].get('supported'):
                raise ValueError('Для выбранного FQBN нет подтверждённого FLProg STM32 OTA профиля.')
            if measures[selected['path']]['size'] > profile['memory']['ota']['capacity']:
                raise ValueError('STM32 BIN превышает исходный размер OTA-слота.')
        else:
            raise ValueError('Для этой архитектуры OTA-транспорт не реализован.')
    return {'application': selected['path'], 'size': measures[selected['path']]['size'],
            'measure': measures[selected['path']],
            'memory': memory, 'transport': {'supported': True,
                'kind': 'uf2-bootsel' if mode == 'uf2' else 'network-ota' if mode == 'network' else 'stm32-cube' if profile['architecture'] == 'stm32' else 'arduino-cli'}}


def inspect_package(folder, profile, policy=None, mode='wired'):
    """Verify a retained FLP2 export and assess the requested explicit transport."""
    if mode not in ('wired', 'network'):
        raise ValueError('Режим проверки должен быть wired или network.')
    folder = Path(folder).absolute()
    if folder.is_symlink() or getattr(folder.lstat(), 'st_file_attributes', 0) & 0x400:
        raise ValueError('Папка прошивки не должна быть ссылкой.')
    folder = folder.resolve()
    manifest_path = folder / 'flp2-export.json'
    if not manifest_path.is_file():
        raise ValueError('Не найден flp2-export.json; требуется экспорт FLP2.')
    try:
        manifest = json.loads(manifest_path.read_text(encoding='utf-8'))
    except (OSError, ValueError) as exc:
        raise ValueError('Не удалось прочитать manifest экспорта: ' + str(exc))
    if manifest.get('fqbn') != profile.get('fqbn'):
        raise ValueError('FQBN экспорта не совпадает с выбранной платой.')
    if not profile.get('known'):
        raise ValueError('Профиль выбранной платы неизвестен; пакет нельзя использовать.')
    try:
        existing = regular_files(folder)
    except ValueError as exc:
        raise ValueError(str(exc))
    manifest_file = existing.pop('flp2-export.json', None)
    if manifest_file is None or manifest_file.resolve() != manifest_path.resolve():
        raise ValueError('Manifest должен быть обычным файлом внутри папки экспорта.')
    expected = {}
    for item in manifest.get('files', []):
        name = item.get('path', '')
        relative = PurePosixPath(name)
        if not name or relative.is_absolute() or '..' in relative.parts or '\\' in name:
            raise ValueError('Manifest содержит небезопасный путь файла.')
        path = folder.joinpath(*relative.parts)
        try:
            path.resolve().relative_to(folder)
        except ValueError:
            raise ValueError('Путь файла выходит за пределы экспорта.')
        expected[name] = item
    if set(expected) != set(existing):
        raise ValueError('Состав файлов изменился после экспорта.')
    files, roles = [], []
    artifact_measures = {}
    for name, item in sorted(expected.items()):
        path = existing[name]
        role = _role(name)
        if role == 'application':
            data, size, digest = read_hashed_file(path)
        else:
            size, digest = sha256_file(path)
            data = None
        if size != item.get('size') or digest != item.get('sha256'):
            raise ValueError('Файл изменён после экспорта: ' + name)
        record = {'path': str(path), 'size': size, 'sha256': digest,
                  'extension': Path(name).suffix.lower(), 'role': role}
        files.append(record)
        roles.append(dict(record, path=name))
        if role == 'application':
            artifact_measures[name] = _artifact_measure(path, profile, data=data)
            data = None
            data = None
    _validate_esp_partitions(folder, manifest, profile, roles)
    memory = memory_plan(profile, policy)
    applications = [item for item in roles if item['role'] == 'application']
    if not applications:
        raise ValueError('В экспорте не найден файл приложения BIN/HEX/UF2.')
    source_stem = Path(str(manifest.get('source_project') or '')).name
    if source_stem:
        basename = source_stem + '.ino.'
        canonical = next((item for item in applications if item['path'].casefold() == (basename + 'bin').casefold()), None)
        if canonical is None:
            canonical = next((item for item in applications if item['path'].casefold() == (basename + 'hex').casefold()), None)
        if canonical is None:
            canonical = next((item for item in applications if item['path'].casefold() == (basename + 'uf2').casefold()), None)
    else:
        canonical = None
    application = canonical or sorted(applications, key=lambda item: item['path'].casefold())[0]
    if profile['architecture'] in ('esp32', 'esp8266') and application['extension'] != '.bin':
        raise ValueError('Для безопасной загрузки ESP требуется BIN приложения.')
    limit = memory['effective_maximum']
    measured = {candidate['path']: artifact_measures[candidate['path']]
                for candidate in applications}
    for candidate in applications:
        measure = measured[candidate['path']]
        if limit is not None and measure['size'] > limit:
            raise ValueError('Размер приложения %d байт превышает предел %d байт.' % (measure['size'], limit))
        start = measure.get('address')
        end = (start + measure['size']) if start is not None else None
        address = profile['memory']['application'].get('address')
        maximum = profile['memory']['application'].get('maximum')
        if profile['architecture'] == 'stm32' and start is not None and address is not None:
            if start < address or end > address + maximum:
                raise ValueError('Адресный диапазон прошивки выходит за пределы приложения STM32.')
        if profile['architecture'] == 'avr' and end is not None and maximum is not None and end > maximum:
            raise ValueError('Intel HEX содержит адреса выше предела приложения AVR.')
    measure = measured[application['path']]
    if not memory['application'].get('geometry_known') and mode in ('wired', 'network'):
        raise ValueError('Не подтверждена геометрия приложения; безопасная загрузка заблокирована.')
    if profile['architecture'] == 'stm32':
        if application['extension'] != '.bin' or not any(item['role'] == 'elf' for item in roles):
            raise ValueError('Для STM32 прошивки нужны BIN и ELF именно этого экспорта.')
        suffix = '.ino.bin'
        project_name = (application['path'][:-len(suffix)]
                        if application['path'].casefold().endswith(suffix) else '')
        if not project_name:
            raise ValueError('В manifest не определено имя исходного STM32 проекта.')
        from stm32_service import firmware_image
        stm_profile = {'address': profile['memory']['application']['address'],
                       'maximum': profile['memory']['application']['maximum'],
                       'layout': profile['memory']['ota']['layout'],
                       'product': profile.get('mcu', '')}
        firmware_image(project_name, folder, stm_profile)
    if mode == 'network':
        if profile['architecture'] in ('esp32', 'esp8266'):
            if application['role'] == 'merged_image':
                raise ValueError('Полный merged-образ нельзя передавать как OTA-приложение.')
            if profile['architecture'] == 'esp32' and (not profile['memory']['ota'].get('known') or not profile['memory']['ota'].get('supported')):
                raise ValueError('Выбранная таблица разделов не подтверждает два OTA-слота.')
            if profile['memory']['ota'].get('capacity') is not None and measure['size'] > profile['memory']['ota']['capacity']:
                raise ValueError('Приложение не помещается в OTA-слот.')
        elif profile['architecture'] == 'stm32':
            if not profile['memory']['ota'].get('supported'):
                raise ValueError('Для выбранного FQBN нет подтверждённого FLProg STM32 OTA профиля.')
            if measure['size'] > profile['memory']['ota']['capacity']:
                raise ValueError('STM32 BIN превышает исходный размер OTA-слота.')
        else:
            raise ValueError('Для этой архитектуры OTA-транспорт не реализован.')
    transport = {'supported': True, 'kind': ('network-ota' if mode == 'network' else
        'stm32-cube' if profile['architecture'] == 'stm32' else 'arduino-cli')}
    return {'ok': True, 'fqbn': profile['fqbn'], 'mode': mode, 'package_dir': str(folder),
            'files': files, 'application': {'path': application['path'], 'role': application['role'], 'size': measure['size'],
                'sha256': application['sha256'], **measure}, 'validation': {'errors': [], 'warnings': memory['warnings']},
            'memory': memory, 'transport': transport, 'manifest': manifest}


def inspect_package_pair(folder, profile, policy=None):
    """Verify one immutable package snapshot once, then assess wired and OTA modes."""
    wired = inspect_package(folder, profile, policy, mode='wired')
    network = copy.deepcopy(wired)
    network['mode'] = 'network'
    architecture = profile.get('architecture')
    application = network.get('application') or {}
    ota = (profile.get('memory') or {}).get('ota') or {}
    error = None
    if architecture in ('esp32', 'esp8266'):
        if application.get('role') == 'merged_image':
            error = 'Полный merged-образ нельзя передавать как OTA-приложение.'
        elif architecture == 'esp32' and (not ota.get('known') or not ota.get('supported')):
            error = 'Выбранная таблица разделов не подтверждает два OTA-слота.'
        elif ota.get('capacity') is not None and application.get('size', 0) > ota['capacity']:
            error = 'Приложение не помещается в OTA-слот.'
    elif architecture == 'stm32':
        if not ota.get('supported'):
            error = 'Для выбранного FQBN нет подтверждённого FLProg STM32 OTA профиля.'
        elif application.get('size', 0) > ota.get('capacity', 0):
            error = 'STM32 BIN превышает исходный размер OTA-слота.'
    else:
        error = 'Для этой архитектуры OTA-транспорт не реализован.'
    network['transport'] = {'supported': error is None,
                            'kind': 'network-ota' if error is None else None}
    if error:
        network['ok'] = False
        network['validation'] = dict(network.get('validation') or {}, errors=[error])
    return wired, network


def protection_summary(profile):
    architecture = profile.get('architecture', 'unknown')
    mcu = str(profile.get('mcu') or profile.get('memory', {}).get('application', {}).get('mcu') or '')
    model = mcu.casefold().replace('-', '').replace('_', '')
    key = None
    if architecture == 'mbed_nano':
        key = 'rp2040' if model == 'rp2040' else 'nrf52840' if model == 'nrf52840' else None
    elif architecture == 'rp2040':
        key = 'rp2350' if model == 'rp2350' else 'rp2040' if model == 'rp2040' else None
    elif architecture == 'stm32':
        if model.startswith('stm32f103') or model in ('f103xe', 'f103x'):
            key = 'stm32f1'
        elif model.startswith(('stm32f407', 'stm32f405')) or model in ('f407', 'f405'):
            key = 'stm32f407'
        elif model.startswith('stm32h5'):
            key = 'stm32h5'
        elif model.startswith(('stm32l5', 'stm32u5', 'stm32u3')):
            key = 'stm32trustzone'
    elif architecture == 'esp32':
        key = 'esp32' if model in ESP_CHIP_IDS else None
    elif architecture == 'esp8266':
        key = 'esp8266' if model == 'esp8266' else None
    elif architecture == 'avr':
        key = 'avr' if model in AVR_FLASH_BYTES else None
    elif architecture == 'sam':
        key = 'sam3x' if model.startswith('sam3x8') else 'sam3x' if profile.get('board') in ('arduino_due_x', 'arduino_due_x_dbg') else None
    elif model == 'nrf52840':
        key = 'nrf52840'

    entries = {
        'avr': [
            ('read_protection', 'Lock bits / boot lock bits', 'Ограничивают чтение/программирование; снятие требует chip erase.', PROTECTION_LINKS['avr'][0]),
            ('authenticity', 'Проверка подписи', 'Lock bits не подтверждают подлинность прошивки.', PROTECTION_LINKS['avr'][0]),
            ('encryption', 'Шифрование Flash', 'Lock bits не шифруют содержимое Flash.', PROTECTION_LINKS['avr'][0]),
        ],
        'esp32': [
            ('authenticity', 'Secure Boot', 'Возможность зависит от точной модели и ревизии; требуются provisioning и ключи.', PROTECTION_LINKS['esp32'][1]),
            ('read_protection', 'Flash Encryption', 'Зависит от модели/ревизии и provisioning.', PROTECTION_LINKS['esp32'][2]),
            ('configuration', 'eFuse', 'Необратимые поля eFuse здесь не читаются и не изменяются.', PROTECTION_LINKS['esp32'][2]),
        ],
        'esp8266': [
            ('authenticity', 'Подписанные OTA', 'Возможно при настройке core, приложения и ключей; это не аппаратный Secure Boot.', PROTECTION_LINKS['esp8266'][1]),
            ('encryption', 'Flash Encryption', 'Аппаратное шифрование внешней Flash отсутствует.', PROTECTION_LINKS['esp8266'][0]),
        ],
        'stm32f1': [
            ('read_protection', 'RDP', 'Снятие RDP вызывает полное стирание Flash.', PROTECTION_LINKS['stm32'][0]),
            ('write_protection', 'WRP', 'Гранулярность различается по density; не применять правила F4.', PROTECTION_LINKS['stm32'][0]),
        ],
        'stm32f407': [
            ('read_protection', 'RDP', 'Level 1 снимается с полным стиранием; Level 2 необратим.', PROTECTION_LINKS['stm32'][1]),
            ('write_protection', 'WRP', 'Защита секторная; PCROP для F407 не заявляется.', PROTECTION_LINKS['stm32'][1]),
            ('authenticity', 'Secure Boot / update', 'Требует совместимого загрузчика и provisioning ключей.', 'https://wiki.st.com/stm32mcu/wiki/Security:Introduction_to_Secure_boot_and_Secure_firmware_update'),
        ],
        'stm32h5': [
            ('configuration', 'PRODUCT_STATE / Debug Authentication', 'H5 использует PRODUCT_STATE, а не традиционный RDP.', 'https://www.st.com/content/st_com/en/technical-documents/an4992-introduction-to-secure-firmware-install-sfi-for-stm32-mcus-stmicroelectronics_asset/chunk-004-topic-an4992-sfi-firmware-image-creation-for-stl32h5.html'),
            ('read_protection', 'Debug Authentication', 'Требует точной модели и отдельно подготовленных ключей.', PROTECTION_LINKS['stm32'][3]),
        ],
        'stm32trustzone': [
            ('read_protection', 'TrustZone / RDP', 'L5/U5/U3 имеют семейные режимы и OEM исключения; состояние не считывалось.', PROTECTION_LINKS['stm32'][2]),
        ],
        'sam3x': [
            ('read_protection', 'Security bit / GPNVM', 'Подтверждено для SAM3X; защита областей зависит от модели.', PROTECTION_LINKS['sam'][0]),
        ],
        'nrf52840': [
            ('read_protection', 'APPROTECT', 'Снятие debug защиты через ERASEALL стирает устройство.', PROTECTION_LINKS['nrf52'][0]),
            ('authenticity', 'Подписанный DFU', 'Подпись DFU и защита отладочного порта независимы.', PROTECTION_LINKS['nrf52'][0]),
        ],
        'rp2040': [
            ('read_protection', 'Внешняя Flash', 'RP2040 не наследует Secure Boot/OTP RP2350.', PROTECTION_LINKS['rp2040'][0]),
            ('authenticity', 'Secure Boot', 'Для RP2040 не заявляется аппаратная функция RP2350.', PROTECTION_LINKS['rp2040'][0]),
        ],
        'rp2350': [
            ('authenticity', 'Secure Boot', 'Защищённая загрузка требует отдельного provisioning OTP и ключей.', PROTECTION_LINKS['rp2350'][0]),
            ('configuration', 'OTP / debug access', 'В этом разделе только описание; OTP и debug защита не меняются.', PROTECTION_LINKS['rp2350'][0]),
        ],
    }
    if key is None:
        items = [{'feature': 'Unknown', 'category': 'unknown', 'status': 'unknown',
                  'description': 'Для этой точной модели сведения защиты не подтверждены.', 'source': None,
                  'configured': None, 'observed': False}]
    else:
        if key == 'esp32':
            chip_name = model
            entries['esp32'] = [
                ('authenticity', 'Secure Boot', 'Возможность зависит от точной модели и ревизии; требуются provisioning и ключи.',
                 'https://docs.espressif.com/projects/esp-idf/en/stable/%s/security/secure-boot-v2.html' % chip_name),
                ('read_protection', 'Flash Encryption', 'Зависит от модели/ревизии и provisioning.',
                 'https://docs.espressif.com/projects/esp-idf/en/stable/%s/security/flash-encryption.html' % chip_name),
                ('configuration', 'eFuse', 'Необратимые поля eFuse здесь не читаются и не изменяются.',
                 'https://docs.espressif.com/projects/esp-idf/en/stable/%s/security/flash-encryption.html' % chip_name),
            ]
        items = [{'feature': feature, 'category': category, 'status': 'not_observed',
                  'description': description, 'source': source,
                  'configured': None, 'observed': False}
                 for category, feature, description, source in entries[key]]
    return {'architecture': architecture, 'model': mcu or None, 'known': key is not None,
            'items': items, 'warnings': ['Состояние платы не считывалось; справка не означает, что защита включена.']}
