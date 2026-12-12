"""Explicit, read-only-at-the-protocol-level board identity probes.

Port discovery never opens serial ports. A probe is run only after a direct user
request and receives one explicit device address.
"""
import os
import re
import stat
import subprocess
from pathlib import Path

PROBE_TIMEOUT = 12
_COM = re.compile(r'^COM[1-9][0-9]{0,3}$', re.I)


def parse_esptool_report(text):
    """Extract only fields explicitly returned by esptool."""
    def first(patterns):
        for pattern in patterns:
            match = re.search(pattern, text, re.I | re.M)
            if match:
                return match.group(1).strip()
        return None
    return {
        'chip': first((r'Chip type:\s*(.*?)(?:\s*\(revision\s+[^)]*\))?\s*$',
                       r'Chip is ([^\r\n]+)',
                       r'Detecting chip type\.\.\.\s*([^\r\n]+)')),
        'revision': first((r'Chip type:[^\r\n]*\(revision\s+([^\)]+)\)',
                           r'Chip is [^\r\n]*?\(revision\s+([^\)]+)\)',
                           r'Chip revision:\s*([^\r\n]+)', r'Revision:\s*([^\r\n]+)')),
        'mac': first((r'MAC:\s*([0-9a-f:]{17})',)),
        'features': first((r'Features:\s*([^\r\n]+)',)),
        'flash': first((r'Detected flash size:\s*([^\r\n]+)', r'Flash size:\s*([^\r\n]+)')),
        'flash_marking': first((r'Embedded Flash\s+([^,;\r\n]+)',)),
        'flash_manufacturer': first((r'Manufacturer:\s*(0x[0-9a-f]+|[0-9a-f]+)',)),
        'flash_device': first((r'Device:\s*(0x[0-9a-f]+|[0-9a-f]+)',)),
        'crystal': first((r'Crystal is\s*([^\r\n]+)', r'Crystal frequency:\s*([^\r\n]+)')),
    }


def parse_stm32_report(text):
    """Parse identity fields that Cube CLI prints during connection only."""
    def find(pattern):
        match = re.search(pattern, text, re.I | re.M)
        return match.group(1).strip() if match else None
    return {'device_id': find(r'Device ID\s*:\s*(0x[0-9a-f]+)'),
            'name': find(r'Device name\s*:\s*([^\r\n]+)'),
            'flash': find(r'Flash size\s*:\s*([^\r\n]+)'),
            'uid': find(r'UID\s*:\s*([0-9a-f][0-9a-f :\-]{7,})')}


def _pnp_value(winreg, key, name, default=''):
    try:
        return winreg.QueryValueEx(key, name)[0]
    except OSError:
        return default


def discover_serial_adapters(winreg_module=None):
    """Inspect Windows PnP registry and serial map without opening any device."""
    if os.name != 'nt' and winreg_module is None:
        return []
    if winreg_module is None:
        import winreg as winreg_module
    winreg = winreg_module
    ports = {}
    try:
        serial_key = winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE,
                                    r'HARDWARE\DEVICEMAP\SERIALCOMM')
        with serial_key:
            for index in range(winreg.QueryInfoKey(serial_key)[1]):
                name, port, _kind = winreg.EnumValue(serial_key, index)
                if _COM.match(str(port)):
                    ports[str(port).upper()] = {'protocol': 'serial', 'address': str(port).upper(),
                                                'description': str(name).rsplit('\\', 1)[-1],
                                                'vid': None, 'pid': None, 'serial': None,
                                                'manufacturer': None}
    except OSError:
        pass
    try:
        root = winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE,
                              r'SYSTEM\CurrentControlSet\Enum\USB')
    except OSError:
        root = None
    if root is not None:
        with root:
            for device_index in range(winreg.QueryInfoKey(root)[0]):
                try:
                    device_id = winreg.EnumKey(root, device_index)
                except OSError:
                    continue
                match = re.match(r'VID_([0-9A-F]{4})&PID_([0-9A-F]{4})', device_id, re.I)
                if not match:
                    continue
                try:
                    device = winreg.OpenKey(root, device_id)
                except OSError:
                    continue
                with device:
                    for instance_index in range(winreg.QueryInfoKey(device)[0]):
                        try:
                            instance = winreg.OpenKey(device, winreg.EnumKey(device, instance_index))
                        except OSError:
                            continue
                        with instance:
                            description = str(_pnp_value(winreg, instance, 'FriendlyName') or
                                              _pnp_value(winreg, instance, 'DeviceDesc') or '')
                            manufacturer = str(_pnp_value(winreg, instance, 'Mfg') or '')
                            serial = str(_pnp_value(winreg, instance, 'DeviceID') or '')
                            try:
                                parameters = winreg.OpenKey(instance, 'Device Parameters')
                                with parameters:
                                    port = str(_pnp_value(winreg, parameters, 'PortName') or '').upper()
                            except OSError:
                                port = ''
                        if not _COM.match(port):
                            continue
                        # Only enrich ports currently present in SERIALCOMM. Enum\USB
                        # also contains disconnected devices and must not resurrect them.
                        record = ports.get(port)
                        if record is None:
                            continue
                        metadata = {'description': description or record.get('description', ''),
                                    'vid': match.group(1).upper(), 'pid': match.group(2).upper(),
                                    'serial': serial or None, 'manufacturer': manufacturer or None}
                        if record.get('_usb_match'):
                            # Two PnP records claim one COM port: do not guess.
                            record.update({'vid': None, 'pid': None, 'serial': None,
                                           'manufacturer': None, '_ambiguous': True})
                        elif not record.get('_ambiguous'):
                            record.update(metadata)
                            record['_usb_match'] = True
    return [{key: value for key, value in ports[port].items()
             if not key.startswith('_')} for port in sorted(ports, key=lambda p: int(p[3:]))]


def device_key(device):
    """Stable identity used to revalidate a selection on the worker thread."""
    key = (device.get('protocol'), str(device.get('address', '')).casefold(),
           str(device.get('vid') or '').casefold(), str(device.get('pid') or '').casefold(),
           str(device.get('serial') or '').casefold(), str(device.get('port') or '').casefold())
    if device.get('protocol') == 'rp_bootsel':
        return key + (str(device.get('bootsel_family') or '').casefold(),
                      str(device.get('board_id') or '').casefold())
    return key


def resolve_current_device(devices, key):
    matches = [item for item in devices if item.get('address') and device_key(item) == key]
    if len(matches) != 1:
        raise ValueError('Выбранное устройство исчезло или неоднозначно. Обновите список устройств.')
    return matches[0]


def _run(command, timeout=PROBE_TIMEOUT, runner=None, cwd=None):
    if not isinstance(command, (list, tuple)) or not command:
        raise ValueError('Пустая команда чтения устройства.')
    result = (runner or subprocess.run)(list(map(str, command)), capture_output=True,
        text=True, encoding='utf-8', errors='replace', timeout=timeout, cwd=str(cwd) if cwd else None,
        creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
    output = (getattr(result, 'stdout', '') or '') + '\n' + (getattr(result, 'stderr', '') or '')
    if getattr(result, 'returncode', 1):
        raise ValueError((output.strip() or 'Команда чтения платы завершилась ошибкой.')[-2500:])
    return output


def _esp_command(esptool, port):
    if not _COM.fullmatch(str(port)):
        raise ValueError('Выберите один явный COM-порт.')
    return [str(esptool), '--chip', 'auto', '--port', str(port).upper(),
            '--no-stub', 'flash-id']


def resolve_esptool_path(root, packages, vendor):
    """Prefer the bundled v5 tool; only accept v5 core tools as fallback."""
    root = Path(root)
    packages = Path(packages)
    bundled = root / 'tools' / 'owner-provisioning-tools' / 'esptool.exe'
    if bundled.is_file():
        return bundled
    tool_root = packages / vendor / 'tools' / 'esptool_py'
    candidates = [path for path in tool_root.glob('*/esptool.exe')
                  if re.match(r'^5(?:\.|$)', path.parent.name)]
    candidates.sort(key=lambda path: path.parent.name)
    return candidates[-1] if candidates else bundled


def probe_esp(port, esptool, runner=None):
    """Run the explicitly confirmed esptool v5 flash-id command."""
    binary = Path(esptool)
    if not binary.is_file():
        raise ValueError('Не найден штатный esptool: ' + str(binary))
    output = _run(_esp_command(binary, port), runner=runner, cwd=binary.parent)
    report = parse_esptool_report(output)
    if not report.get('chip') and not report.get('flash'):
        raise ValueError('esptool не вернул данные о контроллере и Flash.')
    return report


def probe_stm32(target, device, programmer, runner=None):
    """Connect in SWD hotplug mode, with no read/write/erase operation."""
    from stm32_service import connection, run_cube
    if target.get('protocol') == 'stm32_swd':
        target = dict(target, connect_mode='HOTPLUG')
    arguments = connection(target, device)
    if runner is None:
        output = run_cube(programmer, arguments, timeout=PROBE_TIMEOUT)
    else:
        output = _run([str(programmer)] + arguments, timeout=PROBE_TIMEOUT,
                      runner=runner, cwd=Path(programmer).parent)
    report = parse_stm32_report(output)
    if not any(report.values()):
        raise ValueError('Cube CLI подключился, но не вывел идентификатор или Flash контроллера.')
    return report


def discover_devices(architecture, programmer=None, winreg_module=None):
    """Return safe-to-list targets. This never probes a serial adapter."""
    devices = discover_serial_adapters(winreg_module)
    for item in devices:
        item['protocol'] = 'stm32_uart' if architecture.casefold() == 'stm32' else 'serial'
        item['device_type'] = ('STM32 UART / USB adapter' if architecture.casefold() == 'stm32'
                               else 'USB adapter' if item.get('vid') else 'Serial adapter')
    if architecture.casefold() != 'stm32':
        return devices
    if not programmer:
        devices.append({'protocol': 'stm32_swd', 'address': '', 'device_type': 'STM32',
                        'error': 'Не найден STM32CubeProgrammer; доступны только обнаруженные COM-порты.'})
        return devices
    from stm32_service import parse_cube_devices, run_cube
    for protocol, selector in (('stm32_swd', 'stlink-only'), ('stm32_dfu', 'usb')):
        try:
            output = run_cube(programmer, ['-l', selector], timeout=8)
            found = parse_cube_devices(output, protocol)
            devices.extend(dict(item, device_type=item.get('device', protocol))
                           for item in found)
        except Exception as exc:
            devices.append({'protocol': protocol, 'address': '', 'device': '',
                            'device_type': protocol, 'error': str(exc)})
    return devices


def probe_avr(port, avrdude, config, part, programmer='arduino', baud=115200, runner=None):
    """Ask avrdude for signature only, enforcing its no-write mode."""
    if not _COM.fullmatch(str(port)) or not re.fullmatch(r'[A-Za-z0-9_-]{1,40}', str(part)):
        raise ValueError('Неверный COM-порт или идентификатор AVR.')
    if programmer not in ('arduino', 'wiring', 'stk500v1'):
        raise ValueError('Для AVR разрешены только serial bootloader.')
    if not str(baud).isascii() or not str(baud).isdecimal() or not 300 <= int(baud) <= 1000000:
        raise ValueError('Неверная скорость serial bootloader.')
    if not Path(avrdude).is_file() or not Path(config).is_file():
        raise ValueError('Не найден штатный avrdude или avrdude.conf.')
    command = [str(avrdude), '-n', '-u', '-v', '-p', str(part), '-c', str(programmer),
               '-P', str(port).upper(), '-b', str(int(baud)), '-C', str(config)]
    result = (runner or subprocess.run)(command, capture_output=True, text=True,
        encoding='utf-8', errors='replace', timeout=PROBE_TIMEOUT,
        cwd=str(Path(avrdude).parent),
        creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
    output = (getattr(result, 'stdout', '') or '') + '\n' + (getattr(result, 'stderr', '') or '')
    signature = re.search(r'Device signature\s*=\s*0x([0-9a-f]{6})', output, re.I)
    if not signature:
        reason = 'avrdude не вернул сигнатуру микроконтроллера.'
        raise ValueError(((output.strip() + '\n') if output.strip() else '') + reason)
    if signature.group(1).casefold() in ('000000', 'ffffff'):
        raise ValueError('avrdude вернул недостоверную сигнатуру 0x%s.' % signature.group(1).upper())
    result_data = {'signature': signature.group(1).upper()}
    expected_identity = {}
    try:
        from board_comparison import (avr_identity_from_config,
                                      avr_profile_identity_from_config)
        identity = avr_identity_from_config(config, result_data['signature'])
        expected_identity = avr_profile_identity_from_config(config, part)
    except (ImportError, OSError):
        identity = {}
    if identity:
        result_data['avr_identity'] = identity
        result_data['mcu'] = identity.get('mcu')
        result_data['physical_flash_bytes'] = identity.get('physical_flash_bytes')
    if expected_identity:
        result_data['expected_avr_identity'] = expected_identity
    return result_data


def _safe_bootsel_info(root, explicit=False):
    root = Path(root)
    if not explicit and not re.fullmatch(r'[A-Za-z]:\\?', str(root)):
        raise ValueError('BOOTSEL доступен только на локальном томе Windows.')
    root_info = root.lstat()
    if stat.S_ISLNK(root_info.st_mode) or (getattr(root_info, 'st_file_attributes', 0) & 0x400):
        raise ValueError('Путь BOOTSEL указывает на ссылку.')
    info_path = root / 'INFO_UF2.TXT'
    before = info_path.lstat()
    if stat.S_ISLNK(before.st_mode) or (getattr(before, 'st_file_attributes', 0) & 0x400):
        raise ValueError('INFO_UF2.TXT является ссылкой или точкой повторной обработки.')
    if not stat.S_ISREG(before.st_mode) or before.st_size > 16384:
        raise ValueError('INFO_UF2.TXT отсутствует или превышает 16 КиБ.')
    flags = os.O_RDONLY | getattr(os, 'O_BINARY', 0) | getattr(os, 'O_NOFOLLOW', 0)
    descriptor = os.open(str(info_path), flags)
    try:
        opened = os.fstat(descriptor)
        if (not stat.S_ISREG(opened.st_mode) or opened.st_size > 16384 or
                (before.st_ino and opened.st_ino and before.st_ino != opened.st_ino)):
            raise ValueError('INFO_UF2.TXT изменился во время чтения.')
        with os.fdopen(descriptor, 'rb', closefd=False) as source:
            data = source.read(16385)
    finally:
        os.close(descriptor)
    if len(data) > 16384:
        raise ValueError('INFO_UF2.TXT превышает 16 КиБ.')
    return data.decode('utf-8-sig', errors='replace')


def parse_bootsel_info(text):
    """Recognize only the standard RP2040/RP2350 BOOTSEL identity fields."""
    fields = {}
    for line in str(text or '').splitlines():
        key, separator, value = line.partition(':')
        if separator:
            fields[key.strip().casefold()] = value.strip()
    board_id = fields.get('board-id', '').upper()
    model = fields.get('model', '')
    model_key = re.sub(r'\s+', ' ', model).casefold()
    has_uf2_bootloader = any(line.strip().casefold().startswith('uf2 bootloader')
                             for line in str(text or '').splitlines())
    if not has_uf2_bootloader:
        return None
    if board_id == 'RPI-RP2' and model_key == 'raspberry pi rp2':
        family = 'RP2040'
    elif board_id == 'RP2350' and model_key == 'raspberry pi rp2350':
        family = 'RP2350'
    else:
        return None
    return {'bootsel_family': family, 'model': model, 'board_id': board_id,
            'source': 'INFO_UF2.TXT'}


def discover_bootsel_targets(roots=None):
    """List only locally mounted RP BOOTSEL volumes after an explicit refresh."""
    explicit_roots = roots is not None
    if roots is None:
        if os.name != 'nt':
            return []
        from uf2_service import _windows_roots
        roots = _windows_roots()  # excludes network and optical drives
    targets = []
    for root in roots:
        try:
            info = parse_bootsel_info(_safe_bootsel_info(root, explicit=explicit_roots))
        except (OSError, ValueError):
            continue
        if not info:
            continue
        target = {'protocol': 'rp_bootsel', 'address': str(Path(root)),
                  'description': info['model'], 'device_type': info['bootsel_family'] + ' BOOTSEL'}
        target.update(info)
        targets.append(target)
    return targets


def probe_bootsel(target):
    """Re-read a selected BOOTSEL INFO file; it never reports exact silicon or flash."""
    if not isinstance(target, dict) or target.get('protocol') != 'rp_bootsel':
        raise ValueError('Выберите том BOOTSEL.')
    if os.name == 'nt':
        from uf2_service import _windows_roots
        current_roots = {os.path.normcase(os.path.normpath(root)) for root in _windows_roots()}
        if os.path.normcase(os.path.normpath(str(target.get('address', '')))) not in current_roots:
            raise ValueError('Выбранный локальный том больше не доступен как локальный диск.')
    info = parse_bootsel_info(_safe_bootsel_info(target.get('address', '')))
    if not info:
        raise ValueError('Выбранный том больше не сообщает сведения RP BOOTSEL.')
    if (info.get('bootsel_family') != target.get('bootsel_family') or
            info.get('board_id') != target.get('board_id')):
        raise ValueError('Семейство BOOTSEL изменилось после выбора.')
    return info


def parse_bossac_report(text):
    """Parse the read-only --info output emitted by BOSSA 1.6.1-arduino."""
    fields = {}
    capabilities = []
    for line in str(text or '').splitlines():
        key, separator, value = line.partition(':')
        if not separator:
            continue
        key = re.sub(r'\s+', ' ', key.strip()).casefold()
        value = value.strip()
        if key == 'arduino':
            if value:
                capabilities.append(value)
        elif key and value:
            fields[key] = value

    def integer(name, base=10):
        value = fields.get(name)
        if value is None:
            return None
        match = re.fullmatch(r'(0x[0-9a-f]+|[0-9]+)', value, re.I)
        if not match:
            return None
        try:
            return int(match.group(1), 0 if match.group(1).lower().startswith('0x') else base)
        except ValueError:
            return None

    def flag(name):
        value = fields.get(name)
        if value is None:
            return None
        value = value.casefold()
        return value if value in ('true', 'false') else None

    page_count = integer('pages')
    page_size_match = re.fullmatch(r'([0-9]+)\s+bytes?', fields.get('page size', ''), re.I)
    page_size = int(page_size_match.group(1)) if page_size_match else None
    total_match = re.fullmatch(r'([0-9]+)\s*KB', fields.get('total size', ''), re.I)
    total_size = int(total_match.group(1)) * 1024 if total_match else None
    if total_size is None and page_count and page_size:
        total_size = page_count * page_size
    report = {
        'device': fields.get('device'),
        'chip_id': fields.get('chip id'),
        'version': fields.get('version'),
        'address': integer('address'),
        'pages': page_count,
        'page_size_bytes': page_size,
        'physical_flash_bytes': total_size,
        'planes': integer('planes'),
        'lock_regions': integer('lock regions'),
        'locked': fields.get('locked'),
        'security': flag('security'),
        'boot_flash': flag('boot flash'),
        'bod': flag('bod'),
        'bor': flag('bor'),
    }
    if capabilities:
        report['capabilities'] = ', '.join(capabilities)
    return report


def _bossac_command(bossac, port):
    if not _COM.fullmatch(str(port)):
        raise ValueError('Для SAM-BA выберите явный COM-порт.')
    # Strictly only BOSSA's info operation and one explicit port.
    return [str(bossac), '--port=' + str(port).upper(), '--info']


def probe_sam(port, bossac, runner=None):
    """Read already-available SAM-BA identity with BOSSA --info only."""
    binary = Path(bossac)
    if not binary.is_file():
        raise ValueError('Не найден штатный bossac 1.6.1-arduino: ' + str(binary))
    output = _run(_bossac_command(binary, port), runner=runner,
                  timeout=PROBE_TIMEOUT, cwd=binary.parent)
    report = parse_bossac_report(output)
    if (not report.get('device') or not report.get('chip_id') or
            not report.get('physical_flash_bytes')):
        raise ValueError('BOSSA --info не вернул модель, Chip ID и размер Flash.')
    return report
