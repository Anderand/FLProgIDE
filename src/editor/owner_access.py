"""Fail-closed owner-access backend facade.

The editor runtime is intentionally kept free of crypto imports. Cryptographic
operations run in the separately bundled, isolated Python 3.14 worker.
"""
from __future__ import annotations

import json
from pathlib import Path
import subprocess


class OwnerAccessError(ValueError):
    """Safe, user-displayable owner-access error."""

    def __init__(self, message, code='owner_access_error'):
        super(OwnerAccessError, self).__init__(message)
        self.code = code
        self.message = message


class UnsupportedProfile(OwnerAccessError):
    pass


class InvalidIdentity(OwnerAccessError):
    pass


class InvalidImage(OwnerAccessError):
    pass


class AdapterUnavailable(OwnerAccessError):
    pass


SUPPORTED_MCU_CODES = {
    ('esp32', 'esp32'): 1,
    ('esp32', 'esp32c3'): 2,
    ('stm32', 'stm32f407'): 100,
    ('stm32', 'stm32f407xx'): 100,
}
STM_RECOVERY_LAYOUTS = {
    'f407-recovery-512k-v1': (512 * 1024, 0x08040000, 0x20000),
    'f407-recovery-1m-v1': (1024 * 1024, 0x08040000, 0x60000),
}
ESP_RECOVERY_LAYOUTS = {
    'esp32-recovery-4m-v1': ('esp32', 4 * 1024 * 1024, 0x120000, 0x100000),
    'esp32c3-recovery-4m-v1': ('esp32c3', 4 * 1024 * 1024, 0x120000, 0x100000),
}
MAX_U32 = 0xffffffff


def get_settings(stored=None):
    """Return only the persisted opt-in bit; secret material is never settings."""
    enabled = isinstance(stored, dict) and stored.get('owner_access_enabled') is True
    return {'enabled': enabled, 'default_enabled': False}


def set_enabled(enabled):
    if type(enabled) is not bool:
        raise OwnerAccessError('Параметр включения должен быть логическим значением.', 'invalid_setting')
    return {'owner_access_enabled': enabled}


def _device_id_bytes(value):
    if isinstance(value, bytes):
        raw = value
    elif isinstance(value, bytearray):
        raw = bytes(value)
    elif isinstance(value, str) and len(value) == 64:
        try:
            raw = bytes.fromhex(value)
        except ValueError:
            raw = b''
    else:
        raw = b''
    if len(raw) != 32 or not any(raw):
        raise OwnerAccessError('ID устройства должен содержать 32 ненулевых байта в hex.', 'invalid_device_id')
    return raw


def _u32(value, label):
    if type(value) is not int or not 0 <= value <= MAX_U32:
        raise OwnerAccessError('%s должен быть числом uint32.' % label, 'invalid_profile')
    return value


def prepare_profile(fqbn, profile, device_id):
    """Prepare a local profile plan; this does not query or modify hardware."""
    if not isinstance(fqbn, str) or fqbn.count(':') < 2 or not isinstance(profile, dict) or profile.get('fqbn') != fqbn:
        raise UnsupportedProfile('Нужен точный FQBN и соответствующий локальный профиль.', 'unsupported_profile')
    architecture = str(profile.get('architecture') or '').casefold()
    model = str(profile.get('mcu') or '').casefold().replace('-', '').replace('_', '')
    code = SUPPORTED_MCU_CODES.get((architecture, model))
    if code is None:
        raise UnsupportedProfile('Для выбранной точной модели нет профиля доступа владельца.', 'unsupported_profile')
    raw_id = _device_id_bytes(device_id)
    memory = profile.get('memory') or {}
    application = memory.get('application') or {}
    if application.get('geometry_known') is not True or application.get('known') is not True:
        raise UnsupportedProfile('Для этой платы не подтверждены границы приложения.', 'unknown_geometry')
    app_start = _u32(application.get('address'), 'Начало приложения')
    app_size = _u32(application.get('maximum'), 'Размер приложения')
    if app_size <= 0 or app_start + app_size > 0x100000000:
        raise UnsupportedProfile('Область приложения пустая или выходит за uint32.', 'invalid_geometry')
    return {
        'fqbn': fqbn,
        'architecture': architecture,
        'mcu': model,
        'mcu_code': code,
        'device_id': raw_id.hex(),
        'app_start': app_start,
        'app_size': app_size,
        'adapter_ready': False,
        'production_ready': False,
        'ready': False,
        'status': 'adapter_unavailable',
        'reasons': [
            'Для этого этапа нет доверенного загрузчика и проверенного аппаратного адаптера.',
            'Состояние RDP/eFuse/lock bits не проверялось; provisioning недоступен.',
        ],
    }


def prepare_recovery_profile(fqbn, profile, device_id, layout_id, user_slot=None):
    """Build a separate v2 secure-recovery plan; never inherit legacy app bounds."""
    if not isinstance(fqbn, str) or fqbn.count(':') < 2 or not isinstance(profile, dict) or profile.get('fqbn') != fqbn:
        raise UnsupportedProfile('Нужен точный FQBN и соответствующий локальный профиль.', 'unsupported_profile')
    architecture = str(profile.get('architecture') or '').casefold()
    model = str(profile.get('mcu') or '').casefold().replace('-', '').replace('_', '')
    code = SUPPORTED_MCU_CODES.get((architecture, model))
    raw_id = _device_id_bytes(device_id)
    if code is None:
        raise UnsupportedProfile('Для выбранной точной модели нет secure-recovery профиля.', 'unsupported_profile')
    if architecture == 'stm32' and model in ('stm32f407', 'stm32f407xx'):
        layout = STM_RECOVERY_LAYOUTS.get(layout_id)
        if layout is None:
            raise UnsupportedProfile('Выберите известную secure-recovery разметку.', 'unsupported_recovery_layout')
        physical_size, start, capacity = layout
    elif architecture == 'esp32':
        layout = ESP_RECOVERY_LAYOUTS.get(layout_id)
        if layout is None or layout[0] != model:
            raise UnsupportedProfile('Выберите точную secure-recovery разметку для этого ESP MCU.', 'unsupported_recovery_layout')
        _mcu, physical_size, start, capacity = layout
        if type(user_slot) is not int or user_slot not in (0, 1):
            raise UnsupportedProfile('Для ESP recovery нужно явно выбрать OTA slot 0 или 1.', 'invalid_recovery_slot')
        start += user_slot * capacity
    else:
        raise UnsupportedProfile('Для этого MCU пока не определена secure-recovery разметка.', 'unsupported_recovery_layout')
    memory = profile.get('memory') or {}
    flash = memory.get('flash') or {}
    known_physical = flash.get('maximum') or flash.get('size') or memory.get('flash_size')
    if flash.get('known') is not True or type(known_physical) is not int or known_physical != physical_size:
        raise UnsupportedProfile('Выбранная recovery-разметка не совпадает с известным размером Flash платы.', 'layout_mismatch')
    return {'schema_version': 2, 'recovery_layout_id': layout_id, 'fqbn': fqbn,
            'architecture': architecture, 'mcu': model, 'mcu_code': code,
            'device_id': raw_id.hex(), 'physical_flash_size': physical_size,
            'physical_flash_known': True,
            'user_slot': user_slot if architecture == 'esp32' else None,
            'app_start': start, 'app_size': capacity, 'adapter_ready': False,
            'production_ready': False, 'ready': False, 'status': 'adapter_unavailable',
            'reasons': ['Профиль разметки подготовлен локально; готовность сервиса не подтверждена.']}


def _root():
    return Path(__file__).resolve().parents[2]


def _worker_paths():
    base = _root() / 'tools' / 'owner-access-python'
    runtime = base / 'runtime' / 'python.exe'
    worker = Path(__file__).resolve().with_name('owner_access_worker.py')
    if not runtime.is_file() or not worker.is_file():
        raise OwnerAccessError('Изолированный криптографический runtime не установлен.', 'runtime_unavailable')
    return runtime, worker


def _worker(action, payload, timeout=60):
    runtime, worker = _worker_paths()
    request = dict(payload)
    request['action'] = action
    encoded = json.dumps(request, ensure_ascii=True, separators=(',', ':')).encode('utf-8')
    command = [str(runtime), '-I', '-B', '-S', str(worker)]
    try:
        result = subprocess.run(command, input=encoded, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, timeout=timeout,
            creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0),
            cwd=str(runtime.parent))
    except (OSError, subprocess.TimeoutExpired):
        raise OwnerAccessError('Криптографический worker не завершил локальную операцию.', 'worker_failed')
    try:
        response = json.loads(result.stdout.decode('utf-8'))
    except (UnicodeError, ValueError):
        raise OwnerAccessError('Криптографический worker вернул некорректный ответ.', 'worker_failed')
    if result.returncode or not isinstance(response, dict) or not response.get('ok'):
        error = response.get('error') if isinstance(response, dict) else None
        codes = {'invalid_password': InvalidIdentity, 'invalid_identity': InvalidIdentity,
                 'invalid_image': InvalidImage, 'invalid_profile': UnsupportedProfile,
                 'adapter_unavailable': AdapterUnavailable}
        kind = codes.get(error, OwnerAccessError)
        raise kind(response.get('message', 'Операция криптографии отклонена.') if isinstance(response, dict) else
                   'Операция криптографии отклонена.', error or 'worker_failed')
    return response.get('result')


def generate_identity(identity_dir, password):
    if not isinstance(password, str):
        raise InvalidIdentity('Введите пароль ключа владельца.', 'invalid_password')
    return _worker('generate_identity', {'identity_dir': str(Path(identity_dir).absolute()),
                                         'password': password}, timeout=90)


def inspect_identity(identity_dir):
    return _worker('inspect_identity', {'identity_dir': str(Path(identity_dir).absolute())}, timeout=30)


load_identity = inspect_identity


def sign_image(identity_dir, image_path, *, profile_plan, firmware_version, password, output_path,
               expected_image_sha256, expected_image_size):
    if isinstance(profile_plan, dict) and profile_plan.get('schema_version') == 2:
        raise UnsupportedProfile('Обычный экспорт не собран под разметку secure recovery; пересоберите проект с отдельным recovery-профилем.',
                                 'recovery_export_mismatch')
    if not isinstance(profile_plan, dict) or profile_plan.get('status') != 'adapter_unavailable':
        raise UnsupportedProfile('Сначала подготовьте профиль точной платы.', 'invalid_profile')
    return _worker('sign_image', {
        'identity_dir': str(Path(identity_dir).absolute()),
        'profile_plan': profile_plan,
        'image_path': str(Path(image_path).absolute()),
        'firmware_version': firmware_version,
        'password': password,
        'output_path': str(Path(output_path).absolute()),
        'expected_image_sha256': expected_image_sha256,
        'expected_image_size': expected_image_size,
    }, timeout=90)


def verify_signed_image(path, owner_certificate_path, *, profile_plan):
    return _worker('verify_signed_image', {
        'path': str(Path(path).absolute()),
        'owner_certificate_path': str(Path(owner_certificate_path).absolute()),
        'profile_plan': profile_plan,
    }, timeout=30)


def ensure_device_operation_ready(plan):
    """All physical/device operations are deliberately blocked in this stage."""
    if not isinstance(plan, dict) or plan.get('adapter_ready') is not True or plan.get('production_ready') is not True:
        raise AdapterUnavailable('Операции с устройством недоступны: адаптер и прошивка не приняты для production.',
                                 'adapter_unavailable')
    raise AdapterUnavailable('Аппаратный адаптер доступа владельца не включён в этот выпуск.', 'adapter_unavailable')


class OwnerAccessClient(object):
    """Explicit mTLS recovery client. Calls are always initiated by a user action."""

    def __init__(self, identity_dir, device_ca_path, expected_device_cert_sha256):
        self.identity_dir = str(Path(identity_dir).absolute())
        self.device_ca_path = str(Path(device_ca_path).absolute())
        self.expected_device_cert_sha256 = str(expected_device_cert_sha256)

    def tls_loopback_probe(self, password, host, port):
        return _worker('tls_loopback_probe', {
            'identity_dir': self.identity_dir,
            'device_ca_path': self.device_ca_path,
            'expected_device_cert_sha256': self.expected_device_cert_sha256,
            'password': password,
            'host': host,
            'port': port,
        }, timeout=10)

    def _request(self, action, profile_plan, password, host, port, transport='tcp',
                 serial_port=None, serial_baud=115200, **extra):
        if not isinstance(password, str):
            raise InvalidIdentity('Введите пароль закрытого ключа владельца.', 'invalid_password')
        request = {
            'identity_dir': self.identity_dir, 'device_ca_path': self.device_ca_path,
            'expected_device_cert_sha256': self.expected_device_cert_sha256,
            'password': password, 'host': host, 'port': port,
            'profile_plan': profile_plan, **extra,
        }
        if transport == 'uart':
            try:
                from owner_access_serial import SerialRecoveryRelay, SerialTransportError
                relay = SerialRecoveryRelay(serial_port, serial_baud)
                return relay.run(lambda local_host, local_port: _worker(action, dict(
                    request, host=local_host, port=local_port), timeout=180))
            except ValueError as exc:
                raise OwnerAccessError(str(exc), 'invalid_transport')
            except SerialTransportError as exc:
                raise AdapterUnavailable(str(exc), 'serial_transport')
        if transport != 'tcp':
            raise OwnerAccessError('Выбран неподдерживаемый транспорт recovery.', 'invalid_transport')
        return _worker(action, request, timeout=180)

    def recovery_status(self, profile_plan, password, host, port, transport='tcp',
                        serial_port=None, serial_baud=115200):
        return self._request('recovery_status', profile_plan, password, host, port,
                             transport, serial_port, serial_baud)

    def read_application(self, profile_plan, password=None, host=None, port=None, output_path=None,
                         transport='tcp', serial_port=None, serial_baud=115200):
        if password is None or host is None or port is None or output_path is None:
            ensure_device_operation_ready(profile_plan)
        return self._request('recovery_read', profile_plan, password, host, port,
                             transport, serial_port, serial_baud,
                             output_path=str(Path(output_path).absolute()))

    def erase_application(self, profile_plan, password=None, host=None, port=None,
                          transport='tcp', serial_port=None, serial_baud=115200):
        if password is None or host is None or port is None:
            ensure_device_operation_ready(profile_plan)
        return self._request('recovery_erase', profile_plan, password, host, port,
                             transport, serial_port, serial_baud)

    def update_application(self, profile_plan, signed_image_path):
        ensure_device_operation_ready(profile_plan)
