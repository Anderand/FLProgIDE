"""USB/OTA discovery, validated upload targets and command construction."""
import errno
import hashlib
import ipaddress
import json
import msvcrt
from pathlib import Path
import re
import subprocess
import sys
import threading
import time
from board_service import BoardService, split_fqbn
from owned_process import close_owned_tree, spawn_owned_process, terminate_owned_tree


DISCOVERY_TIMEOUT_SECONDS = 8.0
_NETWORK_DISCOVERY_LOCK = threading.Lock()


class DiscoveryCancelled(Exception):
    """The caller cancelled an in-progress port discovery request."""


class DiscoveryTimeout(ValueError):
    """A network discovery request exceeded its shared deadline."""


class DiscoveryError(ValueError):
    """Network discovery failed without returning a valid device list."""


def ota_default_port(fqbn):
    arch = fqbn.split(':')[1] if ':' in fqbn else ''
    return {'esp32': 3232, 'esp8266': 8266}.get(arch, '')


def network_address(value):
    address = str(value).strip().rstrip('.')
    try:
        return str(ipaddress.IPv4Address(address))
    except ipaddress.AddressValueError:
        if re.fullmatch(r'[0-9.]+', address):
            raise ValueError('Некорректный IPv4-адрес контроллера.')
    try:
        address = address.encode('idna').decode('ascii').lower()
    except UnicodeError:
        address = ''
    if not address or len(address) > 253 or any(not re.fullmatch(r'[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?', part) for part in address.split('.')):
        raise ValueError('Укажите IPv4-адрес или имя контроллера, например 192.168.1.50 или esp32.local, без http:// и номера порта.')
    return address


def upload_speed(value):
    speed = str(value or '').strip()
    if not speed:
        return None
    if not speed.isascii() or not speed.isdecimal() or not 300 <= int(speed) <= 8000000:
        raise ValueError('Скорость прошивки должна быть числом от 300 до 8000000 бод.')
    return int(speed)


def upload_target(value):
    if not isinstance(value, dict):
        raise ValueError('Выберите порт контроллера перед прошивкой.')
    protocol = value.get('protocol', 'serial')
    if protocol.startswith('stm32_'):
        from stm32_service import stm32_target
        return stm32_target(value)
    target = {'protocol': protocol, 'verify': bool(value.get('verify', False))}
    if protocol == 'serial':
        target['address'] = str(value.get('address', '')).strip().upper()
        if not re.fullmatch(r'COM[1-9][0-9]*', target['address']):
            raise ValueError('Укажите COM-порт контроллера, например COM3.')
        speed = upload_speed(value.get('speed'))
        if speed is not None:
            target['speed'] = speed
    elif protocol == 'network':
        target['address'] = network_address(value.get('address', ''))
        port = str(value.get('ota_port', '')).strip()
        if not port.isascii() or not port.isdecimal() or not 1 <= int(port) <= 65535:
            raise ValueError('Укажите порт OTA от 1 до 65535.')
        target['ota_port'] = int(port)
        password = str(value.get('password') or '')
        if any(char in password for char in ('\0', '\r', '\n')):
            raise ValueError('Пароль OTA не должен содержать переносы строк или нулевой символ.')
        if len(password.encode('utf-8')) > 4096:
            raise ValueError('Пароль OTA превышает допустимый размер (4096 байт UTF-8).')
        target['password'] = password
    else:
        raise ValueError('Выберите режим USB/COM или OTA.')
    return target


def public_target(target):
    return {key: value for key, value in target.items() if key != 'password'}


def redact_upload_text(text, target):
    password = (target or {}).get('password', '')
    if password:
        forms = {password, json.dumps(password, ensure_ascii=False)[1:-1], json.dumps(password)[1:-1],
                 repr(password)[1:-1], subprocess.list2cmdline([password]).strip('"')}
        for secret in sorted(forms, key=len, reverse=True):
            if secret:
                text = text.replace(secret, '***')
    return text


def upload_command(cli, config, fqbn, sketch, artifacts, target, verbose=False):
    target = upload_target(target)
    if target['protocol'] == 'network':
        base, _options = split_fqbn(fqbn)
        vendor, arch, _board = base.split(':')
        if arch not in ('esp32', 'esp8266'):
            raise ValueError('OTA в этой версии поддерживается для ESP32 и ESP8266.')
        platform = BoardService(cli, config, Path(config).parent / 'unused-logs').installed_platforms().get(vendor + ':' + arch)
        if not platform:
            raise ValueError('Не найден установленный пакет выбранной платы для OTA.')
        binary = Path(artifacts) / (Path(sketch).name + '.ino.bin')
        if not binary.is_file():
            raise ValueError('Сборка не создала файл программы для OTA: ' + binary.name)
        executable = platform['folder'] / 'tools/espota.exe'
        script = platform['folder'] / 'tools/espota.py'
        if target['password']:
            if not script.is_file():
                raise ValueError('Для ESP OTA с паролем требуется espota.py; пароль не передан в espota.exe.')
            runtime = Path(sys.executable)
            if runtime.name.casefold() == 'pythonw.exe':
                runtime = runtime.with_name('python.exe')
            elif runtime.name.casefold() != 'python.exe':
                candidate = runtime.with_name('python.exe')
                if candidate.is_file():
                    runtime = candidate
            if runtime.name.casefold() != 'python.exe' or not runtime.is_file():
                raise ValueError('Для безопасной ESP OTA с паролем требуется штатный python.exe.')
            helper = Path(__file__).resolve().with_name('esp_ota_runner.py')
            if not helper.is_file():
                raise ValueError('В комплекте отсутствует безопасный помощник ESP OTA.')
            command = [str(runtime), '-I', '-B', str(helper), str(script)]
        elif executable.is_file():
            command = [str(executable)]
        elif script.is_file():
            runtime = Path(sys.executable)
            if runtime.name.casefold() == 'pythonw.exe':
                runtime = runtime.with_name('python.exe')
            command = [str(runtime), '-I', '-B', str(script)]
        else:
            raise ValueError('В выбранном ядре отсутствует espota.exe или espota.py.')
        # The vendor uploader accepts explicit IP/hostname without requiring mDNS.
        command.extend(['-i', target['address'], '-p', str(target['ota_port'])])
        if not target['password']:
            command.append('--auth=')
        command.extend(['-f', str(binary)])
        return command
    command = [str(cli), 'upload', '--config-file', str(config), '--fqbn', fqbn,
               '--input-dir', str(artifacts), '--port', target['address'], str(sketch)]
    if target['verify']:
        command.append('--verify')
    if verbose:
        command.append('--verbose')
    if target['protocol'] == 'serial' and target.get('speed'):
        command.extend(['--upload-property', 'upload.speed=' + str(target['speed'])])
    return command


def discovered_ports(data):
    if not isinstance(data, dict):
        raise ValueError('Arduino CLI вернул неизвестный формат списка портов.')
    found = {}
    for item in data.get('detected_ports', []) or []:
        port = item.get('port', {})
        if port.get('protocol') not in ('serial', 'network'):
            continue
        properties = port.get('properties') or {}
        try:
            target = public_target(upload_target(dict(port, ota_port=properties.get('port', ''))))
        except ValueError:
            continue
        device = port.get('protocol_label') or port.get('label') or 'Последовательный порт'
        if properties.get('vid') and properties.get('pid'):
            device += ' · %s:%s' % (properties['vid'], properties['pid'])
        boards = ', '.join(board.get('name', '') for board in item.get('matching_boards', []) if board.get('name'))
        identity = (target['protocol'], target['address'], target.get('ota_port'))
        found[identity] = dict(target, device=device, boards=boards or 'Не определена')
    return sorted(found.values(), key=lambda port: (0, int(port['address'][3:]), '') if port['protocol'] == 'serial' else (1, 0, port['address']))


def serial_ports(data):
    return [port for port in discovered_ports(data) if port['protocol'] == 'serial']


def _is_cancelled(cancel_event):
    return bool(cancel_event is not None and cancel_event.is_set())


def _check_cancelled(cancel_event):
    if _is_cancelled(cancel_event):
        raise DiscoveryCancelled('Поиск портов отменён.')


def _cleanup_discovery_process(process):
    """Stop only this owned process tree and close/reap its output pipes promptly."""
    try:
        terminate_owned_tree(process)
    except Exception:
        pass
    try:
        process.communicate(timeout=0.5)
        return
    except Exception:
        pass
    try:
        process.kill()
    except Exception:
        pass
    for stream in (getattr(process, 'stdout', None), getattr(process, 'stderr', None)):
        if stream is not None:
            try:
                stream.close()
            except Exception:
                pass
    try:
        process.wait(timeout=0.5)
    except Exception:
        pass


def _serial_registry_ports():
    """Read the Windows serial map only; never opens a COM device."""
    import winreg
    try:
        key = winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r'HARDWARE\DEVICEMAP\SERIALCOMM')
    except FileNotFoundError:
        return []
    found = {}
    with key:
        for index in range(winreg.QueryInfoKey(key)[1]):
            name, address, _kind = winreg.EnumValue(key, index)
            if not isinstance(address, str) or not re.fullmatch(r'COM[1-9][0-9]*', address, re.I):
                continue
            address = address.upper()
            found.setdefault(address, {
                'protocol': 'serial', 'address': address, 'device': str(name).rsplit('\\', 1)[-1],
                'boards': 'Не определена', 'verify': False,
            })
    return sorted(found.values(), key=lambda port: int(port['address'][3:]))


def _network_ports(cli, config, cancel_event):
    deadline = time.monotonic() + DISCOVERY_TIMEOUT_SECONDS
    acquired = False
    process = None
    completed = False
    try:
        while not acquired:
            _check_cancelled(cancel_event)
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise DiscoveryTimeout('Истёк общий срок поиска устройств OTA (8 с).')
            acquired = _NETWORK_DISCOVERY_LOCK.acquire(timeout=min(0.05, remaining))

        _check_cancelled(cancel_event)
        command = [str(cli), 'board', 'list', '--config-file', str(config),
                   '--discovery-timeout', '2s', '--json']
        process = spawn_owned_process(command, popen_factory=subprocess.Popen,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding='utf-8', errors='replace',
            creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
        while True:
            _check_cancelled(cancel_event)
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise DiscoveryTimeout('Истёк общий срок поиска устройств OTA (8 с).')
            try:
                stdout, stderr = process.communicate(timeout=min(0.1, remaining))
                break
            except subprocess.TimeoutExpired:
                continue

        _check_cancelled(cancel_event)
        completed = True
        if process.returncode:
            raise DiscoveryError('Не удалось получить устройства OTA: ' + (stderr or stdout or '').strip()[:2000])
        try:
            return [port for port in discovered_ports(json.loads(stdout)) if port['protocol'] == 'network']
        except (TypeError, ValueError, AttributeError, KeyError) as exc:
            raise DiscoveryError('Не удалось разобрать ответ поиска устройств OTA.') from exc
    except OSError as exc:
        raise DiscoveryError('Не удалось запустить поиск устройств OTA: ' + str(exc)) from exc
    finally:
        try:
            if process is not None and not completed:
                # Kill the owned tree even if the original CLI parent exited
                # but a child still holds its output pipe open.
                _cleanup_discovery_process(process)
        finally:
            try:
                if process is not None:
                    close_owned_tree(process)
            finally:
                if acquired:
                    _NETWORK_DISCOVERY_LOCK.release()


def discover_ports(cli, config, protocol='serial', cancel_event=None):
    """Discover local COM ports immediately or OTA devices on explicit request.

    Cancellation raises DiscoveryCancelled. Network search owns at most one
    subprocess tree and uses an eight-second deadline including lock wait.
    """
    _check_cancelled(cancel_event)
    if protocol == 'serial':
        ports = _serial_registry_ports()
        _check_cancelled(cancel_event)
        return ports
    if protocol == 'network':
        return _network_ports(cli, config, cancel_event)
    raise ValueError('Неизвестный протокол поиска портов: ' + str(protocol))


class UploadPortLock:
    """Prevent concurrent uploads to an identical explicit destination."""
    def __init__(self, folder, target):
        self.folder = Path(folder)
        target = upload_target(target)
        self.address = target['address']
        identity = '%s|%s|%s' % (target['protocol'], self.address, target.get('ota_port', ''))
        if target['protocol'] in ('serial', 'stm32_uart'):
            normalized_address = str(self.address).strip().upper()
            if not re.fullmatch(r'COM[1-9][0-9]*', normalized_address):
                raise ValueError('Некорректный адрес COM-порта для блокировки.')
            self.filename = 'port-' + normalized_address + '.lock'
        else:
            self.filename = hashlib.sha256(identity.encode('utf-8')).hexdigest() + '.lock'
        self.stream = None

    def __enter__(self):
        lock_path = self.folder / self.filename
        try:
            self.folder.mkdir(parents=True, exist_ok=True)
            self.stream = lock_path.open('a+b')
        except OSError as exc:
            raise _contextual_upload_lock_error(exc, 'создать файл блокировки', lock_path) from exc
        lock_attempted = False
        try:
            self.stream.seek(0)
            lock_attempted = True
            msvcrt.locking(self.stream.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError as exc:
            try:
                self.stream.close()
            finally:
                self.stream = None
            if lock_attempted and _is_upload_lock_contention(exc):
                raise ValueError('Адрес %s уже используется другим окном редактора для прошивки.' % self.address) from exc
            raise _contextual_upload_lock_error(exc, 'заблокировать адрес', lock_path) from exc
        except BaseException:
            try:
                self.stream.close()
            finally:
                self.stream = None
            raise
        return self

    def __exit__(self, *_args):
        if self.stream:
            stream = self.stream
            self.stream = None
            lock_path = self.folder / self.filename
            operation_error = None
            try:
                stream.seek(0)
                msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
            except OSError as exc:
                operation_error = exc
            finally:
                try:
                    stream.close()
                except OSError as exc:
                    operation_error = operation_error or exc
            if operation_error:
                raise _contextual_upload_lock_error(operation_error, 'освободить блокировку', lock_path) from operation_error


def _contextual_upload_lock_error(exc, operation, lock_path):
    """Add localized operation context while retaining errno/winerror."""
    message = 'Не удалось %s для адреса/файла %s' % (operation, lock_path)
    wrapped = OSError(getattr(exc, 'errno', None), message, str(lock_path))
    winerror = getattr(exc, 'winerror', None)
    if winerror is not None:
        wrapped.winerror = winerror
    return wrapped


def _is_upload_lock_contention(exc):
    """Return whether the Windows CRT reported a byte-range lock conflict.

    The CRT documents EACCES for a nonblocking lock held by another process.
    Some Python/Windows combinations also preserve the native Win32 error.
    When present, that native code is authoritative so access and I/O failures
    are not mistaken for an active upload.
    """
    winerror = getattr(exc, 'winerror', None)
    if winerror is not None:
        return winerror == 33  # ERROR_LOCK_VIOLATION
    return exc.errno == errno.EACCES
