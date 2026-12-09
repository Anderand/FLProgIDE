"""Explicit STM32 destinations, Cube CLI and FLProg OTA. No I/O at import time."""
import hashlib
import hmac
import json
from pathlib import Path
import re
import socket
import struct
import subprocess
import time
import xml.etree.ElementTree as ET
import zlib

from board_service import BoardService, split_fqbn

PROTOCOLS = ('stm32_swd', 'stm32_uart', 'stm32_dfu', 'stm32_ota')
LABELS = {'stm32_swd': 'ST-Link / SWD', 'stm32_uart': 'UART · системный загрузчик',
          'stm32_dfu': 'USB DFU', 'stm32_ota': 'FLProg STM32 OTA'}
MAGIC = b'FLPOTA2\0'
OTA_RAM_END = {1: 0x20020000, 2: 0x20020000, 3: 0x2000C000, 4: 0x20010000}


def cube_cli(root=None):
    root = Path(root) if root else Path(__file__).resolve().parents[2]
    path = root / 'tools/stm32cubeprogrammer/bin/STM32_Programmer_CLI.exe'
    if not path.is_file():
        raise ValueError('Не найден переносимый Cube CLI: ' + str(path))
    return path


def stm32_target(value):
    from port_service import network_address, upload_speed
    mode = value.get('protocol')
    if mode not in PROTOCOLS:
        raise ValueError('Неизвестный способ прошивки STM32.')
    target = {'protocol': mode, 'verify': True}
    address = str(value.get('address', '')).strip()
    if mode in ('stm32_swd', 'stm32_dfu'):
        if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_-]{1,127}', address):
            raise ValueError('Выберите устройство с уникальным серийным номером.')
        target['address'] = address.upper()
        if mode == 'stm32_swd':
            speed = str(value.get('frequency', 1800))
            if not speed.isascii() or not speed.isdecimal() or not 5 <= int(speed) <= 50000:
                raise ValueError('Частота SWD: от 5 до 50000 кГц.')
            target['frequency'] = int(speed)
            target['connect_mode'] = value.get('connect_mode', 'UR')
            if target['connect_mode'] not in ('UR', 'NORMAL', 'HOTPLUG'):
                raise ValueError('Неизвестный режим подключения ST-Link.')
    elif mode == 'stm32_uart':
        if not re.fullmatch(r'COM[1-9][0-9]*', address, re.I):
            raise ValueError('Выберите COM-порт STM32.')
        target['address'] = address.upper()
        target['speed'] = upload_speed(value.get('speed')) or 115200
    else:
        target['address'] = network_address(address)
        port = str(value.get('ota_port', 3233))
        if not port.isascii() or not port.isdecimal() or not 1 <= int(port) <= 65535:
            raise ValueError('Порт OTA: от 1 до 65535.')
        target['ota_port'] = int(port)
        password = str(value.get('password') or '')
        if len(password.encode('utf-8')) > 63 or any(c in password for c in '\0\r\n'):
            raise ValueError('Пароль OTA: не более 63 байт UTF-8, без переносов строк.')
        target['password'] = password
    return target


def run_cube(cli, arguments, emit=lambda text: None, timeout=180):
    command = [str(cli)] + list(arguments)
    emit(subprocess.list2cmdline(command) + '\n')
    try:
        result = subprocess.run(command, cwd=str(Path(cli).parent), capture_output=True,
                                text=True, encoding='utf-8', errors='replace', timeout=timeout,
                                creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
    except subprocess.TimeoutExpired:
        raise ValueError('Cube CLI: превышено время ожидания (%d с); операция остановлена, автоматический повтор запрещён.' % timeout)
    output = (result.stdout or '') + (result.stderr or '')
    emit(output + '\n')
    if result.returncode or re.search(r'^\s*Error\s*:', output, re.I | re.M):
        raise ValueError('Cube CLI: ' + output[-2500:])
    return output


def parse_cube_devices(text, protocol):
    """Keep repeated serials: ambiguity must fail, never silently deduplicate."""
    records, current = [], {}
    for line in text.splitlines():
        match = re.match(r'\s*([^:]+?)\s*:\s*(.*?)\s*$', line)
        if not match:
            continue
        key, value = match.groups()
        key = key.strip().casefold()
        if key in ('st-link probe', 'stlink probe', 'device index'):
            if current:
                records.append(current)
            current = {}
            if key == 'device index' and re.fullmatch(r'USB\d+', value, re.I):
                current['port'] = value
        if key in ('st-link sn', 'stlink sn', 'serial number'):
            if current.get('serial'):
                records.append(current)
                current = {}
            current['serial'] = value.upper()
        if key in ('port', 'usb port number'):
            current['port'] = value
        if key in ('board name', 'board', 'device name', 'description'):
            current['device'] = value
        if key in ('st-link fw', 'stlink fw', 'firmware version'):
            current['version'] = value
    if current:
        records.append(current)
    found = []
    for record in records:
        address = record.get('serial', '')
        if protocol == 'stm32_uart':
            address = record.get('port', '').upper()
            if not re.fullmatch(r'COM[1-9][0-9]*', address):
                continue
        elif not address:
            continue
        found.append({'protocol': protocol, 'address': address,
                      'port': record.get('port', ''),
                      'device': record.get('device', LABELS[protocol]),
                      'detail': record.get('version', '')})
    return found


def discover_cube(cli, protocol):
    # Never use plain `-l stlink`: it can interrogate attached targets.
    if protocol == 'stm32_uart':
        return discover_uart()
    selector = {'stm32_swd': 'stlink-only', 'stm32_dfu': 'usb'}[protocol]
    return parse_cube_devices(run_cube(cli, ['-l', selector], timeout=30), protocol)


def discover_uart():
    """Windows serial map: no COM handle is opened and DTR/RTS are untouched."""
    import winreg
    devices = []
    try:
        key = winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r'HARDWARE\DEVICEMAP\SERIALCOMM')
    except FileNotFoundError:
        return devices
    with key:
        for index in range(winreg.QueryInfoKey(key)[1]):
            name, address, _kind = winreg.EnumValue(key, index)
            if re.fullmatch(r'COM[1-9][0-9]*', address, re.I):
                devices.append(dict(protocol='stm32_uart', address=address.upper(),
                                    device=name.rsplit('\\', 1)[-1], detail='UART / COM'))
    return sorted(devices, key=lambda d: int(d['address'][3:]))


def selected_device(devices, target):
    matches = [d for d in devices if d['protocol'] == target['protocol'] and
               d['address'].casefold() == target['address'].casefold()]
    if len(matches) != 1:
        raise ValueError('Выбранное устройство отсутствует или его номер не уникален. Обновите список; запись отменена.')
    if target['protocol'] == 'stm32_dfu' and not re.fullmatch(r'USB\d+', matches[0].get('port', ''), re.I):
        raise ValueError('Cube CLI не сообщил USB-порт выбранного DFU-устройства.')
    return matches[0]


def connection(target, device=None):
    target = stm32_target(target)
    mode = target['protocol']
    if mode == 'stm32_swd':
        return ['-c', 'port=SWD', 'sn=' + target['address'],
                'freq=' + str(target['frequency']), 'mode=' + target['connect_mode']]
    if mode == 'stm32_uart':
        return ['-c', 'port=' + target['address'], 'br=' + str(target['speed']),
                'P=EVEN', 'db=8', 'sb=1', 'fc=OFF']
    if mode == 'stm32_dfu':
        if not device or not re.fullmatch(r'USB\d+', device.get('port', ''), re.I):
            raise ValueError('Нужно заново определить выбранное DFU-устройство.')
        return ['-c', 'port=' + device['port'], 'sn=' + target['address']]
    raise ValueError('OTA не использует Cube CLI.')


def board_profile(cli, config, fqbn):
    """Read only the chosen installed board, merging the same menu defaults as CLI."""
    base, selected = split_fqbn(fqbn)
    vendor, arch, board = base.split(':')
    if arch != 'stm32':
        raise ValueError('Для этих способов прошивки выберите плату STM32.')
    platform = BoardService(cli, config, Path(config).parent).installed_platforms().get(vendor + ':' + arch)
    if not platform:
        raise ValueError('Не установлен пакет STM32.')
    raw = {}
    for name in ('boards.txt', 'boards.local.txt'):
        path = platform['folder'] / name
        if path.is_file():
            for line in path.read_text(encoding='utf-8-sig').splitlines():
                if line.startswith(board + '.') and '=' in line:
                    key, value = line.split('=', 1)
                    raw[key[len(board)+1:]] = value.strip()
    if 'name' not in raw:
        raise ValueError('Не найден профиль STM32 в пакете плат.')
    menus = {}
    for key in raw:
        parts = key.split('.')
        if len(parts) == 3 and parts[0] == 'menu':
            menus.setdefault(parts[1], []).append(parts[2])
    props = {k: v for k, v in raw.items() if not k.startswith('menu.')}
    for menu, options in menus.items():
        choice = selected.get(menu, options[0])
        if choice not in options:
            raise ValueError('Неизвестное значение параметра STM32: ' + menu)
        prefix = 'menu.' + menu + '.' + choice + '.'
        props.update({k[len(prefix):]: v for k, v in raw.items() if k.startswith(prefix)})
    try:
        address = 0x08000000 + int(props.get('build.flash_offset', '0'), 0)
        maximum = int(props['upload.maximum_size'], 0)
    except (KeyError, ValueError):
        raise ValueError('В профиле платы не определены адрес и размер приложения.')
    if not 0x08000000 <= address < 0x09000000 or maximum <= 0:
        raise ValueError('Неверная разметка Flash выбранной платы.')
    flags = props.get('build.extra_flags', '')
    layout_match = re.search(r'-DFLPROG_STM32_OTA_LAYOUT=(\d+)', flags)
    layout = int(layout_match[1]) if layout_match else (1 if props.get('build.flprog_ota') == 'FLE4D_W5500' or 'FLPROG_FLE4D_30MT_OTA_PROFILE' in flags else None)
    return {'address': address, 'maximum': maximum, 'product': props.get('build.product_line', ''),
            'layout': layout, 'name': raw['name'], 'fqbn': fqbn}


def firmware_image(sketch, artifacts, profile):
    """Match fresh BIN to ELF load addresses; never guess a BIN's address."""
    stem = Path(sketch).name + '.ino'
    binary, elf = Path(artifacts) / (stem + '.bin'), Path(artifacts) / (stem + '.elf')
    if not binary.is_file() or not elf.is_file():
        raise ValueError('Нужны BIN и ELF именно текущей сборки STM32.')
    image, data = binary.read_bytes(), elf.read_bytes()
    if len(data) < 52 or data[:7] != b'\x7fELF\x01\x01\x01' or struct.unpack_from('<H', data, 18)[0] != 40:
        raise ValueError('Неверный ELF STM32 (ожидается ARM, ELF32 little-endian).')
    table = struct.unpack_from('<I', data, 28)[0]
    width, count = struct.unpack_from('<HH', data, 42)
    if width < 32 or not count or table + width * count > len(data):
        raise ValueError('Повреждена таблица загрузки ELF.')
    segments = []
    for i in range(count):
        kind, offset, virtual, address, length, memory, flags, align = struct.unpack_from('<8I', data, table + i * width)
        if kind != 1 or not length:
            continue
        if not 0x08000000 <= address < address + length <= 0x09000000 or offset + length > len(data):
            raise ValueError('ELF содержит загружаемые данные вне поддерживаемой внутренней Flash.')
        segments.append((address, data[offset:offset+length]))
    if not segments:
        raise ValueError('ELF не содержит приложения во Flash.')
    start = min(a for a, _ in segments)
    end = max(a + len(b) for a, b in segments)
    if start != profile['address'] or end-start != len(image) or not 8 <= len(image) <= profile['maximum']:
        raise ValueError('Адрес или размер BIN/ELF не соответствует выбранному профилю платы.')
    for address, block in segments:
        if image[address-start:address-start+len(block)] != block:
            raise ValueError('BIN не соответствует ELF текущей сборки.')
    stack, reset = struct.unpack_from('<II', image)
    ram_end = OTA_RAM_END.get(profile.get('layout'))
    stack_valid = (stack & 7) == 0 and 0x20000000 < stack <= ram_end if ram_end else 0x20000000 <= stack <= 0x40000000
    if not stack_valid or not reset & 1 or not start <= (reset & ~1) < end:
        raise ValueError('Некорректная таблица векторов STM32.')
    return binary, image


def verify_cube_target(output, cli, profile, image_size):
    device = re.search(r'Device ID\s*:\s*(0x[0-9a-f]+)', output, re.I)
    flash = re.search(r'Flash size\s*:\s*(\d+)\s*([KM])(?:Bytes|B|iB)?', output, re.I)
    if not device or not flash:
        raise ValueError('Не подтверждены Device ID и объём Flash; запись не начата.')
    db = Path(cli).parent.parent / 'Data_Base' / ('STM32_Prog_DB_0x%03X.xml' % int(device[1], 16))
    if not db.is_file():
        # Windows is case insensitive; this also supports case sensitive test hosts.
        db = next((p for p in db.parent.glob('*.xml') if p.name.casefold() == db.name.casefold()), db)
    try:
        name = ET.parse(str(db)).findtext('.//Device/Name', '')
    except (OSError, ET.ParseError):
        raise ValueError('Нет описания обнаруженного Device ID в базе Cube CLI.')
    flash_bytes = int(flash[1]) * (1024 if flash[2].upper() == 'K' else 1024 * 1024)
    product = str(profile.get('product', '')).strip().upper()
    db_families, anchors = [], []
    # Model names in Cube DB are alternatives, with some suffixes abbreviated:
    #   STM32G0B0xx/B1xx/C1xx, STM32H533/523, STM32WB5x/35xx.
    # Hyphens also encode explicit density alternatives (xB-xC, x4-x6-x8).
    # Expand only from the preceding complete DB model, never from product.
    for raw_part in name.split('/'):
        part = raw_part.strip().upper().split()[0] if raw_part.strip() else ''
        if not part:
            continue
        if part.startswith('STM32'):
            hyphen_parts = part.split('-')
            variants = [hyphen_parts[0]]
            suffix = re.match(r'^(.*?)(X[A-Z0-9]+)$', hyphen_parts[0])
            if suffix:
                variants.extend(suffix[1] + alternative for alternative in hyphen_parts[1:]
                                if re.fullmatch(r'X[A-Z0-9]+', alternative))
            db_families.extend(variants)
            anchors = variants
            continue

        variants = []
        for anchor in anchors:
            tail = anchor[5:]
            if part[0].isdigit():
                # Numeric model alternatives inherit the alphabetic series:
                # H533/523 -> STM32H523, WB5x/35xx -> STM32WB35xx.
                stem = re.match(r'[A-Z]+', tail)
                if stem:
                    variants.append('STM32' + stem[0] + part)
            elif part[0].isalpha():
                # Full family letter alternatives (F101/F103) and suffix
                # alternatives (G0B0xx/B1xx) inherit only the prior model.
                if len(part) == 1 and part.isalpha():
                    variants.append(anchor[:-1] + part)
                elif part[0] == tail[0]:
                    variants.append('STM32' + part)
                elif len(part) <= len(anchor) and re.match(r'^[A-Z][0-9]', part):
                    variants.append(anchor[:-len(part)] + part)
        db_families.extend(variants)
        anchors = variants
    def family_pattern_matches(pattern):
        escaped = re.escape(pattern).replace('X', '[A-Z0-9]')
        return re.match(escaped, product, re.I) is not None
    if not product.startswith('STM32') or not any(family_pattern_matches(family) for family in db_families):
        raise ValueError('Обнаруженный MCU не соответствует профилю: ' + name)
    if profile['address'] + image_size > 0x08000000 + flash_bytes:
        raise ValueError('Прошивка не помещается во Flash выбранного контроллера.')


def receive_exact(sock, count, timeout=None, deadline=None):
    """Read exactly count bytes, with a deadline that slow trickles cannot reset."""
    if count < 0:
        raise ValueError('Размер ответа STM32 не может быть отрицательным.')
    gettimeout = getattr(sock, 'gettimeout', None)
    original_timeout = gettimeout() if gettimeout else None
    if timeout is None:
        timeout = original_timeout
    now = time.monotonic()
    if timeout is not None and timeout > 0:
        operation_deadline = now + timeout
        deadline = min(deadline, operation_deadline) if deadline is not None else operation_deadline
    data = bytearray()
    try:
        while len(data) < count:
            if deadline is not None:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise socket.timeout('Истёк общий срок ожидания ответа STM32.')
                sock.settimeout(remaining)
            block = sock.recv(count-len(data))
            if deadline is not None and time.monotonic() >= deadline:
                raise socket.timeout('Истёк общий срок ожидания ответа STM32.')
            if not block:
                raise ConnectionError('STM32 закрыл соединение до полного ответа.')
            data.extend(block)
        return bytes(data)
    finally:
        if gettimeout:
            sock.settimeout(original_timeout)


def _ota_transfer_deadline(image_size):
    """Bound total OTA wall time while allowing for image size and block writes."""
    blocks = (image_size + 1023) // 1024
    allowance = 45 + image_size / 8192.0 + blocks * 0.15
    return time.monotonic() + allowance


def _ota_set_deadline(sock, deadline, operation_timeout=45):
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise socket.timeout('Истёк общий срок передачи OTA.')
    sock.settimeout(min(operation_timeout, remaining))


def ota_info(host, port=3233, timeout=3):
    # No legacy invalid-header fallback: only the read-only identification query.
    with socket.create_connection((host, port), timeout=timeout) as sock:
        sock.settimeout(timeout)
        deadline = time.monotonic() + timeout
        sock.sendall(b'FLPINFO?')
        data = receive_exact(sock, 24, timeout=timeout, deadline=deadline)
        if data[:8] != MAGIC:
            raise ValueError('Устройство не подтвердило протокол FLProg STM32 OTA.')
        layout, flash, address, maximum = struct.unpack('<4I', data[8:])
        if layout not in (1, 2, 3, 4) or not 0x08000000 < address < address+maximum <= 0x08000000+flash:
            raise ValueError('Некорректная разметка OTA в ответе контроллера.')
        model, version = '', ''
        try:
            extra = receive_exact(sock, 84, timeout=timeout, deadline=deadline)
            if extra[:4] == b'ID01':
                model = extra[4:52].split(b'\0', 1)[0].decode('utf-8', 'replace')
                version = extra[52:84].split(b'\0', 1)[0].decode('utf-8', 'replace')
        except (socket.timeout, ConnectionError):
            pass
    return dict(layout=layout, flash=flash, address=address, maximum=maximum, model=model, version=version)


def validate_ota(profile, info, image):
    if profile['layout'] not in (1, 2, 3, 4):
        raise ValueError('Выберите STM32 OTA-профиль с FLPROG_STM32_OTA_LAYOUT. Обычный BIN не подходит.')
    if any(profile[k] != info[k] for k in ('layout', 'address', 'maximum')) or len(image) > info['maximum']:
        raise ValueError('OTA-разметка контроллера не совпадает с профилем сборки; образ не отправлен.')


def send_ota(target, image, emit):
    if not 8 <= len(image) <= 0xffffffff:
        raise ValueError('Размер OTA-образа вне поддерживаемых пределов.')
    prefix = MAGIC + struct.pack('<II', len(image), zlib.crc32(image) & 0xffffffff)
    secret = target['password'].encode('utf-8')
    header_tag = hmac.new(secret, prefix, hashlib.sha256).digest()
    image_tag = hmac.new(secret, prefix + image, hashlib.sha256).digest()
    with socket.create_connection((target['address'], target['ota_port']), timeout=45) as sock:
        sock.settimeout(45)
        deadline = _ota_transfer_deadline(len(image))
        _ota_set_deadline(sock, deadline)
        sock.sendall(prefix + header_tag)
        if receive_exact(sock, 4, timeout=45, deadline=deadline) != b'RDY1':
            raise ValueError('STM32 отклонил OTA-запрос: проверьте пароль и готовность.')
        last_percent = -1
        for offset in range(0, len(image), 1024):
            block = image[offset:offset+1024]
            _ota_set_deadline(sock, deadline)
            sock.sendall(struct.pack('<H', len(block)) + block)
            accepted = struct.unpack('<I', receive_exact(sock, 4, timeout=45, deadline=deadline))[0]
            if accepted != offset+len(block):
                raise ValueError('Неверное подтверждение блока OTA; автоматический повтор запрещён.')
            percent = accepted * 100 // len(image)
            if percent // 10 != last_percent // 10:
                emit('OTA: %d%% (%d / %d байт)\n' % (percent, accepted, len(image)))
                last_percent = percent
        _ota_set_deadline(sock, deadline)
        sock.sendall(image_tag)
        if receive_exact(sock, 4, timeout=45, deadline=deadline) != b'OKAY':
            raise ValueError('STM32 не подтвердил проверку и сохранение OTA-образа.')
    emit('OTA: образ проверен и принят в staging. Установка выполняется загрузчиком после перезапуска.\n'
         'Ответ OKAY подтверждает приём, но ещё не запуск новой программы.\n')


def execute_upload(cli, config, fqbn, sketch, artifacts, target, emit):
    target = stm32_target(target)
    profile = board_profile(cli, config, fqbn)
    binary, image = firmware_image(sketch, artifacts, profile)
    emit('STM32: %s; приложение 0x%08X, %d байт; SHA-256 %s\n' %
         (profile['product'], profile['address'], len(image), hashlib.sha256(image).hexdigest()))
    if target['protocol'] == 'stm32_ota':
        if not profile['layout']:
            raise ValueError('Для STM32 OTA требуется отдельный OTA-профиль сборки.')
        info = ota_info(target['address'], target['ota_port'])
        validate_ota(profile, info, image)
        emit('OTA-контроллер: %s, версия %s; разметка подтверждена.\n' % (info['model'], info['version']))
        send_ota(target, image, emit)
        return 0
    programmer = cube_cli()
    device = selected_device(discover_cube(programmer, target['protocol']), target)
    connect = connection(target, device)
    # Identification is explicit and only happens after the user pressed upload.
    report = run_cube(programmer, connect, emit)
    verify_cube_target(report, programmer, profile, len(image))
    # Never mass erase, change option bytes or remove read protection.
    report = run_cube(programmer, connect + ['-w', str(binary), '0x%08X' % profile['address'], '-v'], emit)
    if 'download verified successfully' not in report.casefold():
        raise ValueError('Cube CLI не подтвердил проверку записи.')
    if target['protocol'] == 'stm32_swd':
        restarted = run_cube(programmer, connect + ['-rst', '-run'], emit, timeout=60)
        if 'core run' not in restarted.casefold():
            raise ValueError('Приложение записано и проверено, но Cube CLI не подтвердил запуск ядра.')
    else:
        emit('Запись проверена. Выйдите из системного загрузчика: верните BOOT0 и выполните RESET.\n')
    return 0
