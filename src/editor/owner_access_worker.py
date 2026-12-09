"""Isolated crypto and explicit owner-recovery client worker.

This module runs under the dedicated Python 3.14 runtime. It accepts no device
action except a user-invoked, pinned mTLS recovery request.
"""
from __future__ import annotations

import hashlib
import ipaddress
import json
import os
from pathlib import Path
import secrets
import select
import socket
import ssl
import struct
import sys
import tempfile
from datetime import datetime, timedelta, timezone
import time
import uuid


def _configure_temporary_directory():
    """Keep any worker-managed scratch files in the current user's IDE data."""
    roaming = Path(os.environ.get('APPDATA') or Path.home() / 'AppData' / 'Roaming')
    folder = roaming / 'flprog' / 'ide' / 'security' / 'owner-access'
    folder.mkdir(parents=True, exist_ok=True)
    tempfile.tempdir = str(folder)
    for name in ('TEMP', 'TMP', 'TMPDIR'):
        os.environ[name] = str(folder)


_configure_temporary_directory()

from cryptography import x509
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature, encode_dss_signature
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID


MAGIC = b'FLPIMG1\0'
HEADER_SIZE = 128
SIGNATURE_SIZE = 64
MCU_CODES = {'esp32': 1, 'esp32c3': 2, 'stm32f407': 100}
MCU_PAIRS = {('esp32', 'esp32'): 1, ('esp32', 'esp32c3'): 2,
             ('stm32', 'stm32f407'): 100, ('stm32', 'stm32f407xx'): 100}
RIGHTS_READ = 1
RIGHTS_ERASE = 2
RIGHTS_UPDATE = 4
HELLO_MAGIC = b'FLPOWN1\0'
REQUEST_MAGIC = HELLO_MAGIC
RESPONSE_MAGIC = HELLO_MAGIC
MAX_CHUNK = 4096
MAX_TTL = 120
RECOVERY_STATUS_MAGIC = b'FLPRCV1\0'
RECOVERY_STATUS_SIZE = 128
RECOVERY_FLAG_MASK = 0x7f
TIME_CHALLENGE_MAGIC = b'FLPTMC1\0'
TIME_RESPONSE_MAGIC = b'FLPTMS1\0'
TIME_CHALLENGE_SIZE = 112
TIME_RESPONSE_SIZE = 192
OWNER_TIME_MIN = 1577836800
OWNER_TIME_MAX = 4102444800
OWNER_TIME_CHALLENGE_TTL = 15.0
RECOVERY_ERASE_TIMEOUT = 90.0
RECOVERY_LAYOUTS = {
    'f407-recovery-512k-v1': ('stm32', 'stm32f407', 512 * 1024, 0x08040000, 0x20000, None),
    'f407-recovery-1m-v1': ('stm32', 'stm32f407', 1024 * 1024, 0x08040000, 0x60000, None),
    'esp32-recovery-4m-v1': ('esp32', 'esp32', 4 * 1024 * 1024, 0x120000, 0x100000, 1),
    'esp32c3-recovery-4m-v1': ('esp32', 'esp32c3', 4 * 1024 * 1024, 0x120000, 0x100000, 1),
}


class WorkerFailure(Exception):
    def __init__(self, code, message):
        super(WorkerFailure, self).__init__(message)
        self.code = code
        self.message = message


def _password_bytes(password):
    if not isinstance(password, str) or len(password) < 12 or len(password.encode('utf-8')) > 1024:
        raise WorkerFailure('invalid_password', 'Пароль ключа должен содержать не менее 12 символов.')
    if any(ch in password for ch in ('\0', '\r', '\n')):
        raise WorkerFailure('invalid_password', 'Пароль ключа содержит недопустимый управляющий символ.')
    return password.encode('utf-8')


def _safe_file(path, must_exist=False):
    value = Path(path)
    if value.is_symlink():
        raise WorkerFailure('invalid_identity', 'Символьные ссылки для файлов ключа и образа запрещены.')
    if must_exist and not value.is_file():
        raise WorkerFailure('invalid_identity', 'Не найден локальный файл идентификатора или образа.')
    return value


def _bounded_read(path, maximum):
    path = _safe_file(path, must_exist=True)
    try:
        size = path.stat().st_size
        if size <= 0 or size > maximum:
            raise WorkerFailure('invalid_image', 'Размер файла пустой или превышает допустимый предел.')
        with path.open('rb') as stream:
            data = stream.read(maximum + 1)
    except WorkerFailure:
        raise
    except OSError:
        raise WorkerFailure('invalid_image', 'Не удалось прочитать локальный файл.')
    if len(data) != size or len(data) > maximum:
        raise WorkerFailure('invalid_image', 'Размер файла изменился во время проверки.')
    return path, data


def _write_new(path, data, mode=0o600):
    path = Path(path)
    if path.exists() or path.is_symlink():
        raise WorkerFailure('invalid_identity', 'Файл назначения уже существует.')
    path.parent.mkdir(parents=True, exist_ok=True)
    # This is publication staging beside a user-selected output, not a build
    # workspace. Keep it on the target volume so no-clobber rename/link remains
    # atomic, including when an owner key is exported to removable media.
    fd, temporary = tempfile.mkstemp(prefix='.owner-access-', dir=str(path.parent))
    try:
        try:
            os.chmod(temporary, mode)
        except OSError:
            pass
        with os.fdopen(fd, 'wb') as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        try:
            # Windows rename is atomic on the same volume and refuses an
            # existing target; it also works on removable FAT/exFAT media.
            # POSIX uses a no-clobber hard link, never replace().
            if os.name == 'nt':
                os.rename(temporary, str(path))
            else:
                os.link(temporary, str(path))
                os.unlink(temporary)
        except FileExistsError:
            raise WorkerFailure('invalid_identity', 'Файл назначения уже существует.')
        except OSError:
            raise WorkerFailure('invalid_identity', 'Не удалось безопасно опубликовать файл назначения.')
        try:
            os.chmod(str(path), mode)
        except OSError:
            pass
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def generate_identity(identity_dir, password):
    secret = _password_bytes(password)
    folder = Path(identity_dir)
    if folder.is_symlink():
        raise WorkerFailure('invalid_identity', 'Каталог ключей не может быть символьной ссылкой.')
    folder.mkdir(parents=True, exist_ok=True)
    key_path = folder / 'owner-key.pem'
    cert_path = folder / 'owner-cert.pem'
    if key_path.exists() or key_path.is_symlink() or cert_path.exists() or cert_path.is_symlink():
        raise WorkerFailure('invalid_identity', 'Идентификатор уже существует; перезапись запрещена.')
    private_key = ec.generate_private_key(ec.SECP256R1())
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME,
                                         'FLP2 Owner ' + str(uuid.uuid4()))])
    certificate = (x509.CertificateBuilder()
        .subject_name(name).issuer_name(name)
        .public_key(private_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now).not_valid_after(now + timedelta(days=3650))
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(x509.KeyUsage(digital_signature=True, content_commitment=False,
            key_encipherment=False, data_encipherment=False, key_agreement=False,
            key_cert_sign=False, crl_sign=False, encipher_only=False, decipher_only=False), critical=True)
        .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.CLIENT_AUTH,
                                             ExtendedKeyUsageOID.CODE_SIGNING]), critical=False)
        .sign(private_key, hashes.SHA256()))
    encrypted_key = private_key.private_bytes(serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.BestAvailableEncryption(secret))
    cert_pem = certificate.public_bytes(serialization.Encoding.PEM)
    # Write certificate first and remove it if key publication fails; existing
    # destination files are never replaced.
    _write_new(cert_path, cert_pem, 0o644)
    try:
        _write_new(key_path, encrypted_key, 0o600)
    except Exception:
        try:
            cert_path.unlink()
        except OSError:
            pass
        raise
    return {'owner_certificate_path': str(cert_path.resolve()),
            'public_certificate_path': str(cert_path.resolve()),
            'private_key_path': str(key_path.resolve()),
            'owner_certificate_sha256': certificate.fingerprint(hashes.SHA256()).hex(),
            'curve': 'secp256r1'}


def _load_identity(identity_dir, password):
    secret = _password_bytes(password)
    folder = Path(identity_dir)
    key_path = _safe_file(folder / 'owner-key.pem', must_exist=True)
    cert_path = _safe_file(folder / 'owner-cert.pem', must_exist=True)
    try:
        _, key_bytes = _bounded_read(key_path, 128 * 1024)
        _, cert_bytes = _bounded_read(cert_path, 128 * 1024)
        private_key = serialization.load_pem_private_key(key_bytes, password=secret)
        certificate = x509.load_pem_x509_certificate(cert_bytes)
    except (ValueError, TypeError):
        raise WorkerFailure('invalid_password', 'Пароль неверен или файл ключа повреждён.')
    if not isinstance(private_key, ec.EllipticCurvePrivateKey) or not isinstance(private_key.curve, ec.SECP256R1):
        raise WorkerFailure('invalid_identity', 'Закрытый ключ должен быть ECDSA P-256.')
    _validate_owner_certificate(certificate)
    if private_key.public_key().public_numbers() != certificate.public_key().public_numbers():
        raise WorkerFailure('invalid_identity', 'Сертификат не соответствует закрытому ключу.')
    return private_key, certificate


def _validate_owner_certificate(certificate):
    public_key = certificate.public_key()
    if not isinstance(public_key, ec.EllipticCurvePublicKey) or not isinstance(public_key.curve, ec.SECP256R1):
        raise WorkerFailure('invalid_identity', 'Сертификат владельца должен содержать ключ ECDSA P-256.')
    try:
        usages = certificate.extensions.get_extension_for_class(x509.ExtendedKeyUsage).value
        key_usage = certificate.extensions.get_extension_for_class(x509.KeyUsage).value
    except x509.ExtensionNotFound:
        raise WorkerFailure('invalid_identity', 'В сертификате отсутствуют назначения владельца.')
    if (ExtendedKeyUsageOID.CLIENT_AUTH not in usages or ExtendedKeyUsageOID.CODE_SIGNING not in usages or
            not key_usage.digital_signature):
        raise WorkerFailure('invalid_identity', 'Назначение сертификата владельца не соответствует контракту.')
    now = datetime.now(timezone.utc)
    if now < certificate.not_valid_before_utc or now >= certificate.not_valid_after_utc:
        raise WorkerFailure('invalid_identity', 'Срок действия сертификата владельца истёк или ещё не начался.')
    if certificate.subject != certificate.issuer:
        raise WorkerFailure('invalid_identity', 'Сертификат владельца должен быть самоподписанным.')
    try:
        public_key.verify(certificate.signature, certificate.tbs_certificate_bytes,
                          ec.ECDSA(certificate.signature_hash_algorithm))
    except (InvalidSignature, ValueError, TypeError):
        raise WorkerFailure('invalid_identity', 'Подпись сертификата владельца неверна.')


def inspect_identity(identity_dir):
    folder = Path(identity_dir)
    cert_path = _safe_file(folder / 'owner-cert.pem', must_exist=True)
    _safe_file(folder / 'owner-key.pem', must_exist=True)
    try:
        _, cert_bytes = _bounded_read(cert_path, 128 * 1024)
        certificate = x509.load_pem_x509_certificate(cert_bytes)
        public_key = certificate.public_key()
    except (ValueError, TypeError, OSError):
        raise WorkerFailure('invalid_identity', 'Сертификат владельца повреждён.')
    _validate_owner_certificate(certificate)
    return {'owner_certificate_path': str(cert_path.resolve()),
            'public_certificate_path': str(cert_path.resolve()),
            'private_key_path': str((folder / 'owner-key.pem').resolve()),
            'owner_certificate_sha256': certificate.fingerprint(hashes.SHA256()).hex(),
            'curve': 'secp256r1'}


def _validate_plan(plan):
    if not isinstance(plan, dict):
        raise WorkerFailure('invalid_profile', 'План профиля не задан.')
    fqbn = plan.get('fqbn')
    architecture = plan.get('architecture')
    mcu = plan.get('mcu')
    expected_code = MCU_PAIRS.get((architecture, mcu))
    if expected_code is None or plan.get('mcu_code') != expected_code:
        raise WorkerFailure('invalid_profile', 'FQBN не соответствует поддерживаемой точной модели MCU.')
    if not isinstance(fqbn, str) or fqbn.count(':') < 2:
        raise WorkerFailure('invalid_profile', 'FQBN выбранной платы некорректен.')
    fqbn_parts = fqbn.split(':')
    if fqbn_parts[1].casefold() != architecture:
        raise WorkerFailure('invalid_profile', 'Архитектура в FQBN не соответствует профилю MCU.')
    if architecture == 'esp32' and fqbn_parts[0].casefold() != 'esp32':
        raise WorkerFailure('invalid_profile', 'FQBN ESP32 не соответствует установленному vendor пакету.')
    if architecture == 'stm32' and fqbn_parts[0].casefold() != 'stmicroelectronics':
        raise WorkerFailure('invalid_profile', 'FQBN STM32 не соответствует установленному vendor пакету.')
    if plan.get('status') != 'adapter_unavailable' or plan.get('production_ready') is not False:
        raise WorkerFailure('invalid_profile', 'Профиль содержит недостоверное состояние готовности адаптера.')
    raw_device = plan.get('device_id')
    try:
        device_id = bytes.fromhex(raw_device) if isinstance(raw_device, str) else b''
    except ValueError:
        device_id = b''
    if len(device_id) != 32 or not any(device_id):
        raise WorkerFailure('invalid_profile', 'ID устройства должен содержать 32 ненулевых байта.')
    start, size = plan.get('app_start'), plan.get('app_size')
    if type(start) is not int or type(size) is not int or start < 0 or size <= 0 or size > 32 * 1024 * 1024 or start + size > 0x100000000:
        raise WorkerFailure('invalid_profile', 'Границы приложения некорректны.')
    return expected_code, device_id, start, size


def _validate_recovery_plan(plan):
    code, device_id, start, size = _validate_plan(plan)
    if not isinstance(plan, dict) or type(plan.get('schema_version')) is not int or plan['schema_version'] != 2:
        raise WorkerFailure('invalid_profile', 'Для операций нужен отдельный профиль secure recovery schema 2.')
    layout = RECOVERY_LAYOUTS.get(plan.get('recovery_layout_id'))
    if layout is None:
        raise WorkerFailure('invalid_profile', 'Профиль secure recovery содержит неизвестную разметку.')
    architecture, model, physical_size, slot0_start, capacity, esp_slots = layout
    slot = plan.get('user_slot')
    model_ok = plan.get('mcu') == model or (model == 'stm32f407' and plan.get('mcu') == 'stm32f407xx')
    if (plan.get('architecture') != architecture or not model_ok or
            plan.get('mcu_code') != code or plan.get('physical_flash_size') != physical_size or
            plan.get('physical_flash_known') is not True):
        raise WorkerFailure('invalid_profile', 'Профиль secure recovery не подтверждает точную MCU/Flash разметку.')
    if esp_slots is None:
        if slot is not None or (start, size) != (slot0_start, capacity):
            raise WorkerFailure('invalid_profile', 'Диапазон STM32 не совпадает с канонической secure recovery разметкой.')
    else:
        if type(slot) is not int or slot not in (0, 1) or (start, size) != (slot0_start + slot * capacity, capacity):
            raise WorkerFailure('invalid_profile', 'ESP recovery требует точный user slot и его канонический диапазон.')
    return code, device_id, start, size


def _header(mcu_code, device_id, app_start, image, firmware_version):
    if type(firmware_version) is not int or not 0 <= firmware_version <= 0xffffffff:
        raise WorkerFailure('invalid_image', 'Версия прошивки должна быть uint32.')
    if not image or len(image) > 0xffffffff or app_start + len(image) > 0x100000000:
        raise WorkerFailure('invalid_image', 'BIN пустой или выходит за адресное пространство.')
    fields = struct.pack('>8sII32sIIII', MAGIC, 1, mcu_code, device_id,
                         app_start, len(image), firmware_version, 0)
    return fields + hashlib.sha256(image).digest() + bytes(32)


def sign_image(profile_plan, image_path, firmware_version, password, output_path,
               expected_image_sha256=None, expected_image_size=None):
    if isinstance(profile_plan, dict) and profile_plan.get('schema_version') == 2:
        raise WorkerFailure('invalid_profile',
            'Обычный экспорт не собран под разметку secure recovery; требуется отдельная сборка профиля.')
    mcu_code, device_id, app_start, app_size = _validate_plan(profile_plan)
    source = Path(image_path)
    destination = Path(output_path)
    if source.is_symlink() or destination.is_symlink() or source.resolve() == destination.resolve():
        raise WorkerFailure('invalid_image', 'Выходной файл должен отличаться от исходного BIN.')
    if source.suffix.casefold() != '.bin':
        raise WorkerFailure('invalid_image', 'Подписывается только явно выбранный BIN-файл.')
    if expected_image_size is None or type(expected_image_size) is not int or expected_image_size <= 0 or expected_image_size > app_size:
        raise WorkerFailure('invalid_image', 'До подписи нужен размер BIN из проверенного экспорта.')
    if not isinstance(expected_image_sha256, str) or len(expected_image_sha256) != 64:
        raise WorkerFailure('invalid_image', 'До подписи нужен SHA-256 BIN из проверенного экспорта.')
    source, image = _bounded_read(source, app_size)
    if len(image) != expected_image_size or not secrets.compare_digest(hashlib.sha256(image).hexdigest(), expected_image_sha256.casefold()):
        raise WorkerFailure('invalid_image', 'BIN изменился после проверки экспорта.')
    if not image or len(image) > app_size:
        raise WorkerFailure('invalid_image', 'BIN пустой или превышает область приложения.')
    private_key, certificate = _load_identity(profile_plan['identity_dir'], password)
    header = _header(mcu_code, device_id, app_start, image, firmware_version)
    der = private_key.sign(header, ec.ECDSA(hashes.SHA256()))
    r, s = decode_dss_signature(der)
    signature = r.to_bytes(32, 'big') + s.to_bytes(32, 'big')
    result = header + signature + image
    _write_new(destination, result, 0o644)
    return {'path': str(destination.resolve()), 'size': len(result),
            'sha256': hashlib.sha256(result).hexdigest(), 'signature_format': 'r||s',
            'header_version': 1, 'mcu_code': mcu_code,
            'fqbn': profile_plan['fqbn'], 'owner_certificate_sha256': certificate.fingerprint(hashes.SHA256()).hex()}


def verify_signed_image(path, owner_certificate_path, profile_plan):
    mcu_code, expected_device, expected_app_start, expected_app_size = _validate_plan(profile_plan)
    source = Path(path)
    cert_path = _safe_file(owner_certificate_path, must_exist=True)
    if source.is_symlink():
        raise WorkerFailure('invalid_image', 'Файл образа не может быть символьной ссылкой.')
    maximum = HEADER_SIZE + SIGNATURE_SIZE + expected_app_size
    source, data = _bounded_read(source, maximum)
    if len(data) < HEADER_SIZE + SIGNATURE_SIZE + 1:
        raise WorkerFailure('invalid_image', 'Подписанный образ усечён или пуст.')
    header = data[:HEADER_SIZE]
    signature = data[HEADER_SIZE:HEADER_SIZE + SIGNATURE_SIZE]
    image = data[HEADER_SIZE + SIGNATURE_SIZE:]
    magic, version, actual_mcu_code, device_id, start, length, firmware_version, flags = struct.unpack_from('>8sII32sIIII', header)
    expected_code = mcu_code
    if magic != MAGIC or version != 1 or flags != 0 or any(header[96:128]):
        raise WorkerFailure('invalid_image', 'Заголовок образа имеет неизвестный формат, версию, флаги или резерв.')
    if actual_mcu_code != expected_code or device_id != expected_device:
        raise WorkerFailure('invalid_image', 'Подписанный образ предназначен для другого MCU или устройства.')
    if start != expected_app_start or length != len(image) or length <= 0 or length > expected_app_size:
        raise WorkerFailure('invalid_image', 'Образ выходит за выбранную область приложения.')
    if start + length > 0x100000000 or not hashlib.sha256(image).digest() == header[64:96]:
        raise WorkerFailure('invalid_image', 'Адрес, длина или SHA-256 образа неверны.')
    try:
        _, cert_bytes = _bounded_read(cert_path, 128 * 1024)
        certificate = x509.load_pem_x509_certificate(cert_bytes)
        _validate_owner_certificate(certificate)
        public_key = certificate.public_key()
        if not isinstance(public_key, ec.EllipticCurvePublicKey) or not isinstance(public_key.curve, ec.SECP256R1):
            raise WorkerFailure('invalid_identity', 'Сертификат владельца не содержит ключ ECDSA P-256.')
        r, s = int.from_bytes(signature[:32], 'big'), int.from_bytes(signature[32:], 'big')
        public_key.verify(encode_dss_signature(r, s), header, ec.ECDSA(hashes.SHA256()))
    except InvalidSignature:
        raise WorkerFailure('invalid_image', 'Подпись образа неверна.')
    except (ValueError, TypeError):
        raise WorkerFailure('invalid_identity', 'Сертификат владельца повреждён.')
    return {'valid': True, 'fqbn': profile_plan['fqbn'], 'device_id': device_id.hex(),
            'app_start': start, 'image_size': length, 'firmware_version': firmware_version,
            'mcu_code': actual_mcu_code, 'sha256': hashlib.sha256(data).hexdigest()}


def make_tls_client_context(identity_dir, password, device_ca_path, expected_device_cert_sha256):
    """Create a TLS 1.2+ mTLS client context; no connection is initiated here."""
    if not isinstance(expected_device_cert_sha256, str) or len(expected_device_cert_sha256) != 64:
        raise WorkerFailure('invalid_identity', 'Нужен SHA-256 отпечаток сертификата устройства.')
    try:
        bytes.fromhex(expected_device_cert_sha256)
    except ValueError:
        raise WorkerFailure('invalid_identity', 'Отпечаток сертификата должен быть hex SHA-256.')
    _load_identity(identity_dir, password)
    private_path = _safe_file(Path(identity_dir) / 'owner-key.pem', must_exist=True)
    cert_path = _safe_file(Path(identity_dir) / 'owner-cert.pem', must_exist=True)
    ca_path = _safe_file(device_ca_path, must_exist=True)
    if ca_path.stat().st_size > 128 * 1024:
        raise WorkerFailure('invalid_identity', 'Файл сертификата устройства превышает допустимый размер.')
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    context.check_hostname = False
    context.verify_mode = ssl.CERT_REQUIRED
    context.load_verify_locations(cafile=str(ca_path))
    context.load_cert_chain(certfile=str(cert_path), keyfile=str(private_path), password=password)
    return context


def open_loopback_mtls(host, port, context, expected_device_cert_sha256, timeout=3.0):
    """Test-only local TLS helper. Non-loopback destinations are rejected."""
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        raise WorkerFailure('adapter_unavailable', 'Для тестового TLS разрешён только IP loopback.')
    if not address.is_loopback or type(port) is not int or not 1 <= port <= 65535:
        raise WorkerFailure('adapter_unavailable', 'TLS-соединение с устройством недоступно на этом этапе.')
    raw = socket.create_connection((str(address), port), timeout=timeout)
    try:
        wrapped = context.wrap_socket(raw, server_hostname=None)
        peer = wrapped.getpeercert(binary_form=True)
        actual = hashlib.sha256(peer).hexdigest()
        if not secrets.compare_digest(actual, expected_device_cert_sha256.casefold()):
            wrapped.close()
            raise WorkerFailure('invalid_identity', 'Отпечаток сертификата устройства не совпадает.')
        return wrapped
    except Exception:
        try:
            raw.close()
        except OSError:
            pass
        raise


def _build_owner_time_response(challenge, identity_dir, password, profile_plan,
                               expected_device_cert_sha256, unix_seconds=None):
    """Validate the native one-shot challenge and sign the owner-time payload."""
    expected_mcu, device_id, _start, _size = _validate_recovery_plan(profile_plan)
    if not isinstance(challenge, bytes) or len(challenge) != TIME_CHALLENGE_SIZE:
        raise WorkerFailure('invalid_identity', 'Time-bootstrap challenge имеет неверную длину.')
    version, mcu = struct.unpack_from('>II', challenge, 8)
    challenged_id, nonce, server_pin = challenge[16:48], challenge[48:80], challenge[80:112]
    try:
        expected_pin = bytes.fromhex(expected_device_cert_sha256)
    except (TypeError, ValueError):
        expected_pin = b''
    if (challenge[:8] != TIME_CHALLENGE_MAGIC or version != 1 or mcu != expected_mcu or
            challenged_id != device_id or not any(nonce) or len(expected_pin) != 32 or
            not secrets.compare_digest(server_pin, expected_pin)):
        raise WorkerFailure('invalid_identity', 'Time-bootstrap challenge не совпал с профилем или pin сервера.')
    seconds = int(time.time()) if unix_seconds is None else unix_seconds
    if type(seconds) is not int or not OWNER_TIME_MIN <= seconds < OWNER_TIME_MAX:
        raise WorkerFailure('invalid_identity', 'Время ПК вне разрешённого диапазона 2020–2100.')
    payload = (TIME_RESPONSE_MAGIC + struct.pack('>II', 1, mcu) + challenged_id + nonce +
               struct.pack('>Q', seconds) + server_pin + bytes(8))
    private_key, _certificate = _load_identity(identity_dir, password)
    signature_der = private_key.sign(payload, ec.ECDSA(hashes.SHA256()))
    r, s = decode_dss_signature(signature_der)
    return payload + r.to_bytes(32, 'big') + s.to_bytes(32, 'big')


def _recv_exact_until(channel, size, deadline):
    data = bytearray()
    while len(data) < size:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise WorkerFailure('adapter_unavailable', 'Time-bootstrap challenge истёк по monotonic deadline.')
        channel.settimeout(remaining)
        block = channel.recv(size - len(data))
        if not block:
            raise WorkerFailure('invalid_identity', 'Time-bootstrap challenge усечён.')
        data.extend(block)
    return bytes(data)


def _finish_tls_handshake(channel, deadline):
    channel.setblocking(False)
    while True:
        if time.monotonic() >= deadline:
            raise WorkerFailure('adapter_unavailable', 'mTLS handshake превысил общий monotonic deadline.')
        try:
            channel.do_handshake()
            if time.monotonic() >= deadline:
                raise WorkerFailure('adapter_unavailable', 'mTLS handshake превысил общий monotonic deadline.')
            return
        except ssl.SSLWantReadError:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise WorkerFailure('adapter_unavailable', 'mTLS handshake превысил общий monotonic deadline.')
            readable, _, _ = select.select([channel], [], [], remaining)
            if not readable or time.monotonic() >= deadline:
                raise WorkerFailure('adapter_unavailable', 'mTLS handshake превысил общий monotonic deadline.')
        except ssl.SSLWantWriteError:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise WorkerFailure('adapter_unavailable', 'mTLS handshake превысил общий monotonic deadline.')
            _, writable, _ = select.select([], [channel], [], remaining)
            if not writable or time.monotonic() >= deadline:
                raise WorkerFailure('adapter_unavailable', 'mTLS handshake превысил общий monotonic deadline.')


def open_device_mtls(host, port, context, expected_device_cert_sha256, timeout=5.0,
                     identity_dir=None, password=None, profile_plan=None):
    """Bootstrap signed owner time, then establish mTLS on the same TCP socket."""
    if not isinstance(host, str) or not host or len(host) > 253 or type(port) is not int or not 1 <= port <= 65535:
        raise WorkerFailure('adapter_unavailable', 'Адрес или порт сервиса recovery некорректен.')
    raw = None
    wrapped = None
    try:
        deadline = time.monotonic() + OWNER_TIME_CHALLENGE_TTL
        raw = socket.create_connection((host, port), timeout=min(timeout, OWNER_TIME_CHALLENGE_TTL))
        challenge = _recv_exact_until(raw, TIME_CHALLENGE_SIZE, deadline)
        response = _build_owner_time_response(challenge, identity_dir, password,
                                               profile_plan, expected_device_cert_sha256)
        if time.monotonic() >= deadline:
            raise WorkerFailure('adapter_unavailable', 'Time-bootstrap challenge истёк до отправки подписи.')
        raw.settimeout(max(0.001, deadline - time.monotonic()))
        raw.sendall(response)
        raw.settimeout(min(timeout, max(0.001, deadline - time.monotonic())))
        wrapped = context.wrap_socket(raw, server_hostname=None, do_handshake_on_connect=False)
        _finish_tls_handshake(wrapped, deadline)
        if time.monotonic() >= deadline:
            raise WorkerFailure('adapter_unavailable', 'Time-bootstrap и mTLS handshake превысили общий срок ожидания.')
        actual = hashlib.sha256(wrapped.getpeercert(binary_form=True)).hexdigest()
        if not secrets.compare_digest(actual, expected_device_cert_sha256.casefold()):
            wrapped.close()
            raise WorkerFailure('invalid_identity', 'Отпечаток сертификата сервиса не совпадает.')
        return wrapped
    except WorkerFailure:
        if wrapped is not None:
            try:
                wrapped.close()
            except OSError:
                pass
        elif raw is not None:
            try:
                raw.close()
            except OSError:
                pass
        raise
    except (ssl.SSLError, OSError, socket.timeout):
        if wrapped is not None:
            try:
                wrapped.close()
            except OSError:
                pass
        elif raw is not None:
            try:
                raw.close()
            except OSError:
                pass
        raise WorkerFailure('adapter_unavailable', 'Не удалось установить взаимное TLS-соединение с сервисом recovery.')
    except Exception:
        if wrapped is not None:
            try:
                wrapped.close()
            except OSError:
                pass
        elif raw is not None:
            try:
                raw.close()
            except OSError:
                pass
        raise WorkerFailure('adapter_unavailable', 'Не удалось установить взаимное TLS-соединение с сервисом recovery.')


def tls_loopback_probe(identity_dir, device_ca_path, expected_device_cert_sha256,
                       password, host, port):
    context = make_tls_client_context(identity_dir, password, device_ca_path,
                                      expected_device_cert_sha256)
    channel = open_loopback_mtls(host, port, context, expected_device_cert_sha256)
    try:
        hello_buffer = bytearray()
        while len(hello_buffer) < 64:
            block = channel.recv(64 - len(hello_buffer))
            if not block:
                raise WorkerFailure('invalid_image', 'После mTLS не получен профильный Hello устройства.')
            hello_buffer.extend(block)
        hello = bytes(hello_buffer)
        app_start, app_size = struct.unpack_from('>2I', hello, 40)
        hello_data = parse_hello(hello, app_start, app_size)
        result = {'tls_version': channel.version(),
                  'peer_certificate_sha256': hashlib.sha256(
                      channel.getpeercert(binary_form=True)).hexdigest(),
                  'client_certificate_sha256': inspect_identity(identity_dir)['owner_certificate_sha256'],
                  'authenticated_hello': True, 'app_start': hello_data['app_start'],
                  'app_size': hello_data['app_size'], 'rights': hello_data['rights']}
        channel.shutdown(socket.SHUT_RDWR)
        return result
    finally:
        channel.close()


def pack_hello(nonce, app_start, app_size, rights, max_chunk, ttl_seconds):
    if not isinstance(nonce, bytes) or len(nonce) != 32 or not any(nonce):
        raise WorkerFailure('invalid_profile', 'Nonce должен быть криптографическим и содержать 32 байта.')
    values = (app_start, app_size, rights, max_chunk, ttl_seconds, 0)
    if any(type(v) is not int or not 0 <= v <= 0xffffffff for v in values):
        raise WorkerFailure('invalid_profile', 'Поля hello должны быть uint32.')
    if app_size == 0 or rights & ~(RIGHTS_READ | RIGHTS_ERASE | RIGHTS_UPDATE) or not rights:
        raise WorkerFailure('invalid_profile', 'Права или размер приложения некорректны.')
    if app_start + app_size > 0x100000000 or not 1 <= max_chunk <= MAX_CHUNK or not 1 <= ttl_seconds <= MAX_TTL:
        raise WorkerFailure('invalid_profile', 'Границы hello, max chunk или TTL превышают контракт.')
    return HELLO_MAGIC + nonce + struct.pack('>6I', *values)


def pack_request(nonce, sequence, operation, offset, length):
    if not isinstance(nonce, bytes) or len(nonce) != 32 or not any(nonce):
        raise WorkerFailure('invalid_profile', 'Nonce запроса некорректен.')
    if type(sequence) is not int or sequence < 1 or sequence > 0xffffffff:
        raise WorkerFailure('invalid_profile', 'Номер запроса должен начинаться с единицы.')
    if operation not in (1, 2, 3, 4, 5, 6) or any(type(v) is not int or not 0 <= v <= 0xffffffff for v in (offset, length)):
        raise WorkerFailure('invalid_profile', 'Операция, смещение или длина некорректны.')
    if offset + length > 0x100000000:
        raise WorkerFailure('invalid_profile', 'Диапазон запроса переполняет uint32.')
    return REQUEST_MAGIC + nonce + struct.pack('>4I', sequence, operation, offset, length) + bytes(8)


def parse_hello(data, expected_app_start, expected_app_size):
    if not isinstance(data, bytes) or len(data) != 64:
        raise WorkerFailure('invalid_image', 'Hello должен содержать ровно 64 байта.')
    magic, nonce = data[:8], data[8:40]
    app_start, app_size, rights, max_chunk, ttl_seconds, reserved = struct.unpack_from('>6I', data, 40)
    if magic != HELLO_MAGIC or not any(nonce) or reserved != 0:
        raise WorkerFailure('invalid_image', 'Hello имеет неверную сигнатуру, nonce или резерв.')
    if (app_start != expected_app_start or app_size != expected_app_size or
            app_size <= 0 or app_start + app_size > 0x100000000):
        raise WorkerFailure('invalid_profile', 'Hello сообщает другую область приложения.')
    if (rights == 0 or rights & ~(RIGHTS_READ | RIGHTS_ERASE | RIGHTS_UPDATE) or
            not 1 <= max_chunk <= MAX_CHUNK or not 1 <= ttl_seconds <= MAX_TTL):
        raise WorkerFailure('invalid_image', 'Права, max chunk или TTL Hello не соответствуют контракту.')
    return {'nonce': nonce, 'app_start': app_start, 'app_size': app_size,
            'rights': rights, 'max_chunk': max_chunk, 'ttl_seconds': ttl_seconds}


class OwnerProtocolSession(object):
    """Client-side sequence, expiry and rights guard for one authenticated TLS session."""

    def __init__(self, hello, app_start, app_size, clock=None):
        self.clock = clock or time.monotonic
        parsed = parse_hello(hello, app_start, app_size)
        self.nonce = parsed['nonce']
        self.app_start = parsed['app_start']
        self.app_size = parsed['app_size']
        self.rights = parsed['rights']
        self.max_chunk = parsed['max_chunk']
        self.expires_at = self.clock() + parsed['ttl_seconds']
        self.sequence = 1
        self.pending = False
        self.closed = False

    def _check_open(self):
        if self.closed:
            raise WorkerFailure('invalid_image', 'Сеанс доступа закрыт.')
        if self.clock() >= self.expires_at:
            self.closed = True
            raise WorkerFailure('invalid_image', 'Срок авторизованного сеанса истёк.')

    def build_request(self, operation, offset, length):
        self._check_open()
        if self.pending:
            raise WorkerFailure('invalid_image', 'Нельзя отправить повторный запрос до ответа.')
        right = {1: RIGHTS_READ, 2: RIGHTS_ERASE, 3: RIGHTS_UPDATE,
                 4: RIGHTS_UPDATE, 5: RIGHTS_UPDATE}.get(operation)
        if operation != 6 and (right is None or not self.rights & right):
            raise WorkerFailure('invalid_image', 'У сеанса нет права на эту операцию.')
        if type(offset) is not int or type(length) is not int or offset < 0 or length < 0:
            raise WorkerFailure('invalid_image', 'Смещение и длина должны быть неотрицательными числами.')
        if offset + length > self.app_size or offset + length > 0xffffffff:
            raise WorkerFailure('invalid_image', 'Запрос выходит за область приложения.')
        if operation == 6 and (offset != 0 or length != 0):
            raise WorkerFailure('invalid_image', 'GET_RECOVERY_STATUS не содержит диапазон данных.')
        if operation == 1 and (length == 0 or length > self.max_chunk):
            raise WorkerFailure('invalid_image', 'READ превышает max chunk или имеет нулевую длину.')
        if operation == 2 and (offset != 0 or length != self.app_size):
            raise WorkerFailure('invalid_image', 'ERASE_APPLICATION должен покрывать ровно всё приложение.')
        if operation == 3 and (offset != 0 or length != HEADER_SIZE + SIGNATURE_SIZE):
            raise WorkerFailure('invalid_image', 'BEGIN_UPDATE должен содержать заголовок и подпись.')
        if operation == 4 and (length == 0 or length > self.max_chunk):
            raise WorkerFailure('invalid_image', 'WRITE_UPDATE имеет недопустимый размер чанка.')
        if operation == 5 and (offset != 0 or length != 0):
            raise WorkerFailure('invalid_image', 'COMMIT_UPDATE не содержит диапазон данных.')
        request = pack_request(self.nonce, self.sequence, operation, offset, length)
        self.pending = True
        return request

    def accept_response(self, data, expected_payload_length=None):
        self._check_open()
        if not self.pending:
            raise WorkerFailure('invalid_image', 'Ответ не ожидается.')
        try:
            payload = parse_response(data, self.sequence, expected_payload_length)
        except WorkerFailure:
            self.closed = True
            raise
        self.sequence += 1
        self.pending = False
        return payload


class OwnerLoopbackRpcClient(object):
    """Bounded RPC client; loopback-only dialing is the default for tests."""

    def __init__(self, identity_dir, password, device_ca_path, expected_device_cert_sha256,
                 host, port, profile_plan, timeout=3.0, loopback_only=True):
        if not loopback_only:
            _validate_recovery_plan(profile_plan)
        _mcu_code, _device_id, app_start, app_size = _validate_plan(profile_plan)
        self._profile_plan = dict(profile_plan)
        self._plan_binding = _plan_binding(profile_plan)
        self._deadline = time.monotonic() + timeout
        self._graceful_close_allowed = False
        try:
            context = make_tls_client_context(identity_dir, password, device_ca_path,
                                              expected_device_cert_sha256)
            dial = open_loopback_mtls if loopback_only else open_device_mtls
            if loopback_only:
                self.socket = dial(host, port, context, expected_device_cert_sha256, timeout)
            else:
                self.socket = dial(host, port, context, expected_device_cert_sha256, timeout,
                    identity_dir=identity_dir, password=password, profile_plan=profile_plan)
        except WorkerFailure:
            raise
        except (ssl.SSLError, OSError, socket.timeout):
            raise WorkerFailure('invalid_identity', 'Взаимная TLS-аутентификация не пройдена.')
        # Bootstrap and TLS each had one absolute 15s bound. Start a fresh
        # bounded deadline for the post-handshake protocol Hello.
        self._deadline = time.monotonic() + timeout
        self.socket.settimeout(timeout)
        self.app_start, self.app_size = app_start, app_size
        self.timeout = timeout
        try:
            hello = self._recv_exact(64)
            self.session = OwnerProtocolSession(hello, app_start, app_size)
            self._graceful_close_allowed = True
        except WorkerFailure:
            self.close()
            raise
        except (ssl.SSLError, OSError, socket.timeout):
            self.close()
            raise WorkerFailure('invalid_identity', 'Сервер не прошёл взаимную TLS-аутентификацию.')
        except Exception:
            self.close()
            raise

    def _recv_exact(self, size):
        if type(size) is not int or size < 0 or size > MAX_CHUNK + 24:
            raise WorkerFailure('invalid_image', 'Запрошен недопустимый размер сетевого кадра.')
        chunks = []
        remaining = size
        while remaining:
            deadline = getattr(self, '_deadline', time.monotonic() + self.timeout)
            remaining_time = deadline - time.monotonic()
            if remaining_time <= 0:
                self.close()
                raise WorkerFailure('adapter_unavailable', 'Истёк общий срок ожидания сетевого кадра.')
            self.socket.settimeout(remaining_time)
            data = self.socket.recv(remaining)
            if not data:
                raise WorkerFailure('invalid_image', 'TLS-канал завершился на усечённом кадре.')
            chunks.append(data)
            remaining -= len(data)
        return b''.join(chunks)

    def _exchange(self, operation, offset, length, payload=b'', expected_response_length=0):
        request_sent = False
        try:
            if (operation in (3, 4) and len(payload) != length) or (operation not in (3, 4) and payload):
                raise WorkerFailure('invalid_image', 'Длина тела запроса не совпадает с заголовком.')
            request = self.session.build_request(operation, offset, length)
            self._deadline = min(time.monotonic() + self.timeout, self.session.expires_at)
            self.socket.settimeout(max(0.001, self._deadline - time.monotonic()))
            request_sent = True
            self.socket.sendall(request)
            if payload:
                self.socket.sendall(payload)
            header = self._recv_exact(24)
            magic, sequence, status, payload_len, reserved = struct.unpack('>8sIIII', header)
            if (magic != RESPONSE_MAGIC or sequence != self.session.sequence or reserved != 0 or
                    payload_len > self.session.max_chunk):
                raise WorkerFailure('invalid_image', 'Ответ RPC не соответствует запросу.')
            body = self._recv_exact(payload_len)
            response_payload = self.session.accept_response(header + body, expected_response_length)
            if status != 0:
                raise WorkerFailure('adapter_unavailable', 'Контроллер отказал в выполнении операции.')
            return response_payload
        except Exception as exc:
            self.session.closed = True
            self._graceful_close_allowed = False
            self.close()
            if isinstance(exc, WorkerFailure):
                if operation == 2 and request_sent and exc.code == 'invalid_image':
                    raise WorkerFailure('erase_state_unknown',
                        'Стирание было отправлено, но подтверждение не получено; состояние устройства неизвестно. Не повторяйте автоматически.')
                raise
            if isinstance(exc, (ssl.SSLError, OSError, socket.timeout)):
                if operation == 2 and request_sent:
                    raise WorkerFailure('erase_state_unknown',
                        'Срок ожидания стирания истёк; состояние устройства неизвестно. Не повторяйте команду автоматически.')
                raise WorkerFailure('adapter_unavailable', 'Сетевой кадр не получен в установленный срок.')
            raise

    def read_range(self, offset, length):
        if type(offset) is not int or type(length) is not int or offset < 0 or length < 0:
            raise WorkerFailure('invalid_image', 'Смещение и длина диапазона некорректны.')
        if offset + length > self.app_size:
            raise WorkerFailure('invalid_image', 'Диапазон чтения выходит за область приложения.')
        result = bytearray()
        while len(result) < length:
            amount = min(self.session.max_chunk, length - len(result))
            result.extend(self._exchange(1, offset + len(result), amount,
                                         expected_response_length=amount))
        return bytes(result)

    def recovery_status(self):
        try:
            raw = self._exchange(6, 0, 0, expected_response_length=RECOVERY_STATUS_SIZE)
            if len(raw) != RECOVERY_STATUS_SIZE or raw[:8] != RECOVERY_STATUS_MAGIC:
                raise WorkerFailure('invalid_profile', 'Статус recovery имеет неверный формат.')
            version, mcu = struct.unpack_from('>II', raw, 8)
            device_id = raw[16:48]
            app_start, app_size, generation, boot_state, flags, rights = struct.unpack_from('>6I', raw, 48)
            if version != 1 or any(raw[72:]) or flags & ~RECOVERY_FLAG_MASK or not any(device_id):
                raise WorkerFailure('invalid_profile', 'Статус recovery содержит неизвестные или резервные значения.')
            expected_mcu, expected_id, expected_start, expected_size = _validate_recovery_plan(self._profile_plan)
            if (mcu, device_id, app_start, app_size) != (expected_mcu, expected_id, expected_start, expected_size):
                raise WorkerFailure('invalid_profile', 'Статус recovery не совпадает с MCU, ID или областью профиля.')
            if (rights & ~(RIGHTS_READ | RIGHTS_ERASE | RIGHTS_UPDATE) or
                    not rights & (RIGHTS_READ | RIGHTS_ERASE) or rights != self.session.rights):
                raise WorkerFailure('invalid_profile', 'Права статуса recovery отличаются от mTLS-сеанса.')
            names = ('recovery_execution_verified', 'trusted_boot_verified', 'protected_config_verified',
                     'entropy_ready', 'trusted_time_ready', 'hardware_read_protection_observed',
                     'external_erase_blocked_observed')
            result = dict(zip(names, (bool(flags & (1 << i)) for i in range(7))))
            result.update({'version': version, 'mcu_code': mcu, 'device_id': device_id.hex(),
                           'app_start': app_start, 'app_size': app_size, 'generation': generation,
                           'boot_state': boot_state, 'supported_rights': rights})
            result['ready_for_service'] = all(result[key] for key in names[:5]) and boot_state == 1
            result['ready'] = result['ready_for_service']
            result['erase_available'] = result['ready'] and bool(rights & RIGHTS_ERASE)
            return result
        except Exception:
            self._graceful_close_allowed = False
            self.close()
            raise

    def read_recovery_application(self):
        status = self.recovery_status()
        if not status['ready'] or not status['supported_rights'] & RIGHTS_READ:
            self.close()
            raise WorkerFailure('adapter_unavailable', 'Сервис recovery не подтвердил безопасную готовность и чтение.')
        return self.read_application()

    def erase_recovery_application(self):
        status = self.recovery_status()
        if not status['erase_available']:
            self.close()
            raise WorkerFailure('adapter_unavailable', 'Сервис recovery не подтвердил безопасную готовность и стирание.')
        previous_timeout = self.timeout
        self.timeout = RECOVERY_ERASE_TIMEOUT
        try:
            confirmation = self._exchange(2, 0, self.app_size, expected_response_length=8)
        finally:
            self.timeout = previous_timeout
        if confirmation != b'FLPERA1\0':
            self.close()
            raise WorkerFailure('erase_state_unknown',
                'Ответ erase не подтвердил завершение; состояние устройства неизвестно. Не повторяйте команду автоматически.')
        client_readback = False
        if status['supported_rights'] & RIGHTS_READ:
            offset = 0
            while offset < self.app_size:
                try:
                    chunk = self._exchange(1, offset, min(self.session.max_chunk, self.app_size - offset),
                                           expected_response_length=min(self.session.max_chunk, self.app_size - offset))
                except WorkerFailure:
                    self.close()
                    raise WorkerFailure('erase_state_unknown',
                        'Сервис подтвердил erase, но клиентская readback-проверка не завершилась; состояние устройства неизвестно.')
                if any(byte != 0xff for byte in chunk):
                    self.close()
                    raise WorkerFailure('adapter_unavailable', 'Проверка после стирания обнаружила данные приложения.')
                offset += len(chunk)
            client_readback = True
        return {'erased': True, 'server_confirmed': True, 'client_readback_verified': client_readback,
                'device_id': status['device_id'],
                'app_start': status['app_start'], 'app_size': status['app_size']}

    def read_application(self):
        result = bytearray()
        offset = 0
        while offset < self.app_size:
            amount = min(self.session.max_chunk, self.app_size - offset)
            result.extend(self._exchange(1, offset, amount, expected_response_length=amount))
            offset += amount
        return bytes(result)

    def erase_application(self):
        confirmation = self._exchange(2, 0, self.app_size, expected_response_length=None)
        if confirmation not in (b'', b'FLPERA1\0'):
            raise WorkerFailure('invalid_image', 'Ответ erase не соответствует совместимому протоколу.')
        return True

    def update_application(self, signed_image_path, owner_certificate_path, profile_plan):
        if _plan_binding(profile_plan) != self._plan_binding:
            raise WorkerFailure('invalid_profile', 'План профиля отличается от плана, для которого открыт TLS-сеанс.')
        verification = verify_signed_image(signed_image_path, owner_certificate_path, profile_plan)
        image_path, signed = _bounded_read(signed_image_path,
            HEADER_SIZE + SIGNATURE_SIZE + self.app_size)
        if not secrets.compare_digest(hashlib.sha256(signed).hexdigest(), verification['sha256']):
            raise WorkerFailure('invalid_image', 'Подписанный образ изменился после проверки.')
        image = signed[HEADER_SIZE + SIGNATURE_SIZE:]
        if len(image) != verification['image_size']:
            raise WorkerFailure('invalid_image', 'Размер подписанного образа изменился перед передачей.')
        header_signature = signed[:HEADER_SIZE + SIGNATURE_SIZE]
        self._exchange(3, 0, len(header_signature), payload=header_signature,
                       expected_response_length=0)
        offset = 0
        while offset < len(image):
            amount = min(self.session.max_chunk, len(image) - offset)
            chunk = image[offset:offset + amount]
            self._exchange(4, offset, amount, payload=chunk, expected_response_length=0)
            offset += amount
        self._exchange(5, 0, 0, payload=b'', expected_response_length=0)
        return {'updated': True, 'image_size': len(image), 'firmware_version': verification['firmware_version']}

    def close(self):
        session = getattr(self, 'session', None)
        if session is not None:
            session.closed = True
        try:
            channel = self.socket
            if getattr(self, '_graceful_close_allowed', False):
                channel.settimeout(1.0)
                try:
                    raw = channel.unwrap()
                    raw.close()
                except (ssl.SSLError, OSError, socket.timeout):
                    channel.close()
            else:
                channel.close()
        except (AttributeError, OSError, ssl.SSLError):
            pass

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        self.close()


def _plan_binding(plan):
    code, device_id, app_start, app_size = _validate_plan(plan)
    return (plan.get('fqbn'), str(plan.get('architecture')).casefold(),
            str(plan.get('mcu')).casefold().replace('-', '').replace('_', ''),
            code, device_id, app_start, app_size)


def parse_response(data, expected_sequence, expected_payload_length=None):
    if not isinstance(data, bytes) or len(data) < 24:
        raise WorkerFailure('invalid_image', 'Ответ протокола усечён.')
    magic, sequence, status, payload_len, reserved = struct.unpack_from('>8sIIII', data)
    if magic != RESPONSE_MAGIC or sequence != expected_sequence or reserved != 0:
        raise WorkerFailure('invalid_image', 'Ответ протокола не соответствует запросу.')
    if payload_len > MAX_CHUNK or len(data) != 24 + payload_len:
        raise WorkerFailure('invalid_image', 'Длина ответа превышает контракт.')
    if expected_payload_length is not None and payload_len != expected_payload_length:
        raise WorkerFailure('invalid_image', 'Размер данных ответа отличается от ожидаемого.')
    if status != 0:
        raise WorkerFailure('adapter_unavailable', 'Устройство отказало в выполнении операции.')
    return data[24:]


def _dispatch(request):
    action = request.get('action')
    if action == 'generate_identity':
        return generate_identity(request['identity_dir'], request['password'])
    if action == 'inspect_identity':
        return inspect_identity(request['identity_dir'])
    if action == 'sign_image':
        plan = dict(request['profile_plan'])
        plan['identity_dir'] = request['identity_dir']
        return sign_image(plan, request['image_path'], request['firmware_version'],
                          request['password'], request['output_path'],
                          request['expected_image_sha256'], request['expected_image_size'])
    if action == 'verify_signed_image':
        return verify_signed_image(request['path'], request['owner_certificate_path'],
                                   request['profile_plan'])
    if action == 'tls_loopback_probe':
        return tls_loopback_probe(request['identity_dir'], request['device_ca_path'],
            request['expected_device_cert_sha256'], request['password'],
            request['host'], request['port'])
    if action in ('recovery_status', 'recovery_read', 'recovery_erase'):
        _validate_recovery_plan(request['profile_plan'])
        output = None
        if action == 'recovery_read':
            if not isinstance(request.get('output_path'), str) or not request['output_path']:
                raise WorkerFailure('invalid_image', 'Нужно выбрать путь нового файла дампа.')
            output = Path(request['output_path'])
            if output.exists() or output.is_symlink():
                raise WorkerFailure('invalid_image', 'Файл дампа уже существует; перезапись запрещена.')
        # Reject a bad password before opening TCP or letting a UART relay accept
        # and open the explicitly selected COM port.
        _load_identity(request['identity_dir'], request['password'])
        client = OwnerLoopbackRpcClient(
            request['identity_dir'], request['password'], request['device_ca_path'],
            request['expected_device_cert_sha256'], request['host'], request['port'],
            request['profile_plan'], timeout=5.0, loopback_only=False)
        try:
            if action == 'recovery_status':
                return client.recovery_status()
            if action == 'recovery_read':
                data = client.read_recovery_application()
                _write_new(output, data)
                return {'path': str(output), 'size': len(data), 'device_id': client._profile_plan['device_id']}
            return client.erase_recovery_application()
        finally:
            client.close()
    raise WorkerFailure('adapter_unavailable', 'Запрошенная операция worker не поддерживается.')


def main():
    try:
        request = json.loads(sys.stdin.buffer.read().decode('utf-8'))
        result = _dispatch(request)
        response = {'ok': True, 'result': result}
    except WorkerFailure as exc:
        response = {'ok': False, 'error': exc.code, 'message': exc.message}
    except Exception:
        # Never emit a traceback or exception repr: either may contain secrets.
        response = {'ok': False, 'error': 'worker_failed', 'message': 'Локальная криптографическая операция не выполнена.'}
    sys.stdout.write(json.dumps(response, ensure_ascii=True, separators=(',', ':')))


if __name__ == '__main__':
    main()
