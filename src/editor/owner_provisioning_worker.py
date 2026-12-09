"""Isolated Python 3.14 crypto worker for local FLP2 provisioning."""
from __future__ import annotations

import base64
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import struct
import subprocess
import sys
import tempfile
import zlib
from datetime import datetime, timedelta, timezone

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, rsa
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.scrypt import Scrypt
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID


class Failure(Exception):
    def __init__(self, code, message):
        self.code, self.message = code, message


def _provisioning_work_root():
    roaming = os.environ.get('APPDATA') or str(Path.home() / 'AppData/Roaming')
    folder = Path(roaming) / 'flprog/ide/security/provisioning-work'
    folder.mkdir(parents=True, exist_ok=True)
    return folder


def _secure_temp_acl(folder):
    if os.name != 'nt':
        fail('secure_temp_unavailable', 'Windows private-temp ACL is required for secret-bearing files.')
    system_root = Path(os.environ.get('SystemRoot', r'C:\Windows')) / 'System32'
    whoami = system_root / 'whoami.exe'
    icacls = system_root / 'icacls.exe'
    if not whoami.is_file() or not icacls.is_file():
        fail('secure_temp_unavailable', 'Cannot establish a Windows private temporary directory.')
    try:
        result = subprocess.run([str(whoami), '/user', '/fo', 'csv', '/nh'], capture_output=True,
            text=True, errors='replace', timeout=15, creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
    except (OSError, subprocess.TimeoutExpired):
        fail('secure_temp_unavailable', 'Cannot determine the current Windows user SID.')
    match = re.search(r'(S-1-[0-9-]+)', result.stdout or '')
    if result.returncode or not match:
        fail('secure_temp_unavailable', 'Cannot determine the current Windows user SID.')
    try:
        result = subprocess.run([str(icacls), str(folder), '/inheritance:r', '/grant:r',
            '*' + match.group(1) + ':(OI)(CI)F', '*S-1-5-18:(OI)(CI)F'], capture_output=True,
            text=True, errors='replace', timeout=15, creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
    except (OSError, subprocess.TimeoutExpired):
        fail('secure_temp_unavailable', 'Cannot restrict the private temporary directory ACL.')
    # icacls emits the English summary "Failed processing 0 files" even on
    # success; its exit status is the reliable failure signal.
    if result.returncode:
        fail('secure_temp_unavailable', 'Cannot restrict the private temporary directory ACL.')


@contextmanager
def private_workdir(prefix, base=None):
    """Create an ACL-protected temp directory before writing any private bytes."""
    if os.name != 'nt':
        fail('secure_temp_unavailable', 'Secret-bearing local preparation requires the reviewed Windows ACL.')
    if base is None:
        base = _provisioning_work_root()
    base = Path(base)
    base.mkdir(parents=True, exist_ok=True)
    if base.is_symlink() or any(part.is_symlink() for part in (base,) + tuple(base.parents)):
        fail('secure_temp_unavailable', 'Private temporary directory cannot traverse symbolic links.')
    folder = Path(tempfile.mkdtemp(prefix=prefix, dir=str(base)))
    try:
        _secure_temp_acl(folder)
        yield folder
    except Exception:
        import shutil
        try:
            shutil.rmtree(str(folder))
        except OSError:
            fail('secure_temp_cleanup_failed', 'Private temporary files could not be removed.')
        if folder.exists():
            fail('secure_temp_cleanup_failed', 'Private temporary files could not be removed.')
        raise
    else:
        import shutil
        try:
            shutil.rmtree(str(folder))
        except OSError:
            fail('secure_temp_cleanup_failed', 'Private temporary files could not be removed.')


MAGIC = b'FLP2PROV1'
MAX_BUNDLE = 8 * 1024 * 1024
ESP = {'esp32-recovery-4m-v1': ('esp32', 1, 0x120000, 0x220000, 0x100000),
       'esp32c3-recovery-4m-v1': ('esp32c3', 2, 0x120000, 0x220000, 0x100000)}
STM = {'f407-recovery-512k-v1': (512 * 1024, 0x08040000, 0x20000),
       'f407-recovery-1m-v1': (1024 * 1024, 0x08040000, 0x60000)}


def fail(code, message):
    raise Failure(code, message)


def password_bytes(value):
    if not isinstance(value, str) or len(value) < 12 or len(value.encode('utf-8')) > 1024 or any(c in value for c in '\0\r\n'):
        fail('invalid_password', 'Пароль комплекта должен содержать не менее 12 символов.')
    return value.encode('utf-8')


def bounded(path, limit=131072):
    p = Path(path)
    if p.is_symlink() or not p.is_file() or p.stat().st_size <= 0 or p.stat().st_size > limit:
        fail('invalid_identity', 'Файл идентификатора отсутствует, небезопасен или слишком велик.')
    data = p.read_bytes()
    if len(data) != p.stat().st_size:
        fail('invalid_identity', 'Файл изменился во время чтения.')
    return data


def load_owner(req):
    folder = Path(req.get('owner_identity_dir', ''))
    key_raw, cert_raw = bounded(folder / 'owner-key.pem'), bounded(folder / 'owner-cert.pem')
    try:
        owner_key = serialization.load_pem_private_key(key_raw, password=password_bytes(req.get('owner_password')))
        owner_cert = x509.load_pem_x509_certificate(cert_raw)
    except (ValueError, TypeError):
        fail('invalid_password', 'Пароль владельца неверен или идентификатор повреждён.')
    if not isinstance(owner_key, ec.EllipticCurvePrivateKey) or not isinstance(owner_key.curve, ec.SECP256R1):
        fail('invalid_identity', 'Ключ владельца должен быть ECDSA P-256.')
    if owner_key.public_key().public_numbers() != owner_cert.public_key().public_numbers():
        fail('invalid_identity', 'Сертификат владельца не соответствует ключу.')
    try:
        usages = owner_cert.extensions.get_extension_for_class(x509.ExtendedKeyUsage).value
        ku = owner_cert.extensions.get_extension_for_class(x509.KeyUsage).value
        now = datetime.now(timezone.utc)
        if (ExtendedKeyUsageOID.CLIENT_AUTH not in usages or ExtendedKeyUsageOID.CODE_SIGNING not in usages or
                not ku.digital_signature or owner_cert.subject != owner_cert.issuer or
                now < owner_cert.not_valid_before_utc or now >= owner_cert.not_valid_after_utc):
            fail('invalid_identity', 'Сертификат владельца не соответствует назначению или сроку действия.')
        owner_key.public_key().verify(owner_cert.signature, owner_cert.tbs_certificate_bytes,
                                     ec.ECDSA(owner_cert.signature_hash_algorithm))
    except x509.ExtensionNotFound:
        fail('invalid_identity', 'В сертификате владельца отсутствуют необходимые назначения.')
    except Exception as exc:
        if isinstance(exc, Failure):
            raise
        fail('invalid_identity', 'Подпись сертификата владельца неверна.')
    return owner_key, owner_cert


def plan(req):
    if not isinstance(req, dict):
        fail('invalid_request', 'Не заданы параметры подготовки.')
    fqbn, arch, mcu = req.get('fqbn'), req.get('architecture'), str(req.get('mcu', '')).casefold()
    profile = req.get('profile') or {}
    if (not isinstance(fqbn, str) or fqbn.count(':') < 2 or profile.get('fqbn') != fqbn or
            profile.get('architecture') != arch or str(profile.get('mcu', '')).casefold().replace('-', '').replace('_', '') != mcu.replace('-', '').replace('_', '')):
        fail('invalid_profile', 'Нужен точный FQBN и согласованный профиль платы.')
    parts = fqbn.split(':')
    if arch == 'esp32':
        if parts[0].casefold() != 'esp32' or parts[1].casefold() != 'esp32' or mcu not in ('esp32', 'esp32c3'):
            fail('invalid_profile', 'Поддерживаются только точные профили ESP32 и ESP32-C3.')
        if req.get('layout_id') not in ESP or ESP[req.get('layout_id')][0] != mcu:
            fail('invalid_profile', 'Разметка ESP не соответствует выбранной модели.')
        flash = (profile.get('memory') or {}).get('flash') or {}
        if flash.get('known') is not True or flash.get('maximum', flash.get('size')) != 4 * 1024 * 1024:
            fail('invalid_profile', 'Для ESP требуется подтверждённая Flash 4 МиБ.')
        try:
            mac = bytes.fromhex(str(req.get('device_mac', '')).replace(':', '').replace('-', ''))
        except ValueError:
            mac = b''
        if len(mac) != 6 or not any(mac) or mac == b'\xff' * 6 or mac[0] & 1:
            fail('invalid_identity', 'Введите корректный индивидуальный заводской unicast MAC из 6 байт.')
        device_id = hashlib.sha256(b'FLP2-ESP-DEVICE-ID-v1' + mac).digest()
        slot = req.get('user_slot')
        if type(slot) is not int or slot not in (0, 1):
            fail('invalid_profile', 'Нужно явно выбрать OTA slot 0 или 1.')
        _model, code, slot0, slot1, size = ESP[req['layout_id']]
        start, staging = ((slot0, slot1) if slot == 0 else (slot1, slot0))
        physical, protected_start, protected_size = 4 * 1024 * 1024, 0x1c000, 0x4000
        if profile.get('secure_boot') is True:
            pass
    elif arch == 'stm32':
        if parts[0].casefold() != 'stmicroelectronics' or parts[1].casefold() != 'stm32' or mcu not in ('stm32f407', 'stm32f407xx'):
            fail('invalid_profile', 'Поддерживается только STM32F407.')
        layout = req.get('layout_id')
        if layout not in STM:
            fail('invalid_profile', 'Выберите разметку F407 на 512 КиБ или 1 МиБ.')
        physical, start, size = STM[layout]
        flash = (profile.get('memory') or {}).get('flash') or {}
        if flash.get('known') is not True or flash.get('maximum', flash.get('size')) != physical:
            fail('invalid_profile', 'Размер Flash не совпадает с выбранной разметкой F407.')
        try:
            device_id = bytes.fromhex(req.get('device_id', ''))
        except (ValueError, TypeError):
            device_id = b''
        if len(device_id) != 32 or not any(device_id):
            fail('invalid_identity', 'F407 требует явный 32-байтовый уникальный ID конфигурации.')
        code, staging, protected_start, protected_size = 100, start + size, 0x08004000, 0x4000
    else:
        fail('invalid_profile', 'Эта архитектура не поддерживается.')
    if arch == 'esp32' and (not isinstance(req.get('wifi_ssid'), str) or not 1 <= len(req['wifi_ssid'].encode('utf-8')) <= 32 or '\0' in req['wifi_ssid']):
        fail('invalid_request', 'SSID ESP должен занимать 1–32 байта UTF-8 без NUL.')
    if arch == 'esp32' and (not isinstance(req.get('wifi_password'), str) or len(req['wifi_password'].encode('utf-8')) > 64 or '\0' in req['wifi_password']):
        fail('invalid_request', 'Пароль Wi-Fi ESP должен занимать не более 64 байт UTF-8 и не содержать NUL.')
    return {'fqbn': fqbn, 'architecture': arch, 'mcu': mcu, 'mcu_code': code,
            'layout_id': req['layout_id'], 'device_id': device_id.hex(), 'physical_flash_size': physical,
            'app_start': start, 'app_size': size, 'staging_start': staging,
            'staging_size': size,
            'protected_start': protected_start, 'protected_size': protected_size,
            'recovery_profile_version': 2, 'user_slot': req.get('user_slot') if arch == 'esp32' else None}


def _der(key):
    return key.private_bytes(serialization.Encoding.DER, serialization.PrivateFormat.PKCS8,
                             serialization.NoEncryption())


def make_config(pl, owner_key, owner_cert, ca_cert, dev_cert, dev_key, req):
    owner_der = owner_cert.public_bytes(serialization.Encoding.DER)
    owner_pub = owner_key.public_key().public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)
    pin = hashlib.sha256(owner_der).digest()
    if pl['architecture'] == 'esp32':
        # This field is the trust anchor for the owner's client certificate.
        # Device service CA is exported separately for the host-side TLS client.
        ca = owner_cert.public_bytes(serialization.Encoding.PEM)
        cert = dev_cert.public_bytes(serialization.Encoding.PEM)
        key = dev_key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
        ssid, wifi = req['wifi_ssid'].encode(), req['wifi_password'].encode()
        fixed = bytearray(197)
        fixed[0:8] = b'OACFG2\0\0'; fixed[8:12] = struct.pack('>I', 1)
        signed_len = 197 + len(ca) + len(cert) + len(key) + len(ssid) + len(wifi)
        if signed_len > 16 * 1024: fail('invalid_profile', 'Конфигурация OACFG2 превышает лимит firmware.')
        fixed[12:16] = struct.pack('>I', signed_len); fixed[16:20] = struct.pack('>I', pl['mcu_code'])
        fixed[20:52] = bytes.fromhex(pl['device_id'])
        vals = [pl['app_start'], pl['app_size'], 4096, pl['staging_start'], pl['staging_size'],
                pl['protected_start'], pl['protected_size'], 3, 4096, 120]
        for i, v in enumerate(vals): fixed[52 + 4*i:56 + 4*i] = struct.pack('>I', v)
        fixed[92:157] = owner_pub; fixed[157:189] = pin
        fixed[189:195] = struct.pack('>HHH', len(ca), len(cert), len(key)); fixed[195:197] = bytes((len(ssid), len(wifi)))
        return bytes(fixed) + ca + cert + key + ssid + wifi
    cert = dev_cert.public_bytes(serialization.Encoding.DER)
    key = _der(dev_key)
    lengths = [len(cert), len(key), len(owner_der)]
    if max(lengths) > 65535: fail('invalid_profile', 'Сертификат или ключ превышает лимит FLPCFG1.')
    raw = bytearray(176)
    raw[:8] = b'FLPCFG1\0'; raw[8:12] = struct.pack('>I', 1); raw[12:16] = struct.pack('>I', 100)
    raw[16:48] = bytes.fromhex(pl['device_id']); raw[48:113] = owner_pub; raw[113:145] = pin
    raw[145:149] = struct.pack('>I', 3); raw[149:153] = struct.pack('>I', 4096); raw[153:157] = struct.pack('>I', 120)
    raw[160:164] = struct.pack('>I', zlib.crc32(raw[:160]) & 0xffffffff)
    raw[164:170] = struct.pack('>HHH', *lengths)
    result = bytes(raw) + cert + key + owner_der
    if len(result) > 16 * 1024: fail('invalid_profile', 'Конфигурация FLPCFG1 превышает S1.')
    return result


def encrypt_bundle(bundle, password):
    pw = password_bytes(password)
    salt, nonce = secrets.token_bytes(16), secrets.token_bytes(12)
    key = Scrypt(salt=salt, length=32, n=2**14, r=8, p=1).derive(pw)
    plain = json.dumps(bundle, ensure_ascii=True, separators=(',', ':')).encode()
    return MAGIC + salt + nonce + AESGCM(key).encrypt(nonce, plain, MAGIC)


def espsecure(args, timeout=180):
    tool = Path(__file__).resolve().parents[2] / 'tools' / 'owner-provisioning-tools' / 'espsecure.exe'
    expected_hash = '15c75dc41f427405df2228d0ddcd8b6c8ef79364eeaa51ce70a0e203ac4d769d'
    if not tool.is_file() or hashlib.sha256(tool.read_bytes()).hexdigest() != expected_hash:
        fail('espsecure_unavailable', 'Установленный ESP-IDF espsecure не найден.')
    try:
        result = subprocess.run([str(tool)] + [str(item) for item in args], stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL, timeout=timeout, creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
    except (OSError, subprocess.TimeoutExpired):
        fail('espsecure_failed', 'Установленный espsecure не завершил локальную операцию.')
    if result.returncode:
        fail('espsecure_failed', 'Установленный espsecure отклонил recovery image.')


def _secure_sign_file(source, key, output):
    espsecure(['sign_data', '--version', '2', '--keyfile', key, '--output', output, source])
    if not output.is_file() or output.stat().st_size <= source.stat().st_size:
        fail('espsecure_failed', 'Подпись ESP Secure Boot v2 не создана.')
    espsecure(['verify_signature', '--version', '2', '--keyfile', key, output])
    return output.read_bytes()


def _flash_encrypt_decrypt(source, key, address, output, mcu):
    switch = ['--aes_xts'] if mcu == 'esp32c3' else []
    espsecure(['encrypt_flash_data'] + switch + ['--keyfile', key, '--address', hex(address), '--output', output, source])
    encrypted = output.read_bytes()
    plain_back = output.with_name(output.stem + '.roundtrip.bin')
    espsecure(['decrypt_flash_data'] + switch + ['--keyfile', key, '--address', hex(address), '--output', plain_back, output])
    original = Path(source).read_bytes()
    if plain_back.read_bytes() != original:
        fail('espsecure_failed', 'Flash Encryption round-trip не совпал с исходным содержимым.')
    return encrypted


def _make_catalog(pl, temp_root):
    import importlib.util
    helper_path = Path(__file__).resolve().with_name('prepare_provisioning_assets.py')
    if not helper_path.is_file():
        fail('assets_unavailable', 'Нет source-pinned локального каталога firmware assets.')
    spec = importlib.util.spec_from_file_location('provisioning_assets', str(helper_path))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    out = temp_root / 'catalog'
    try:
        catalog = module.prepare_asset_catalog(pl['layout_id'], out)
    except Exception:
        fail('invalid_image', 'Локальные firmware assets не совпали с закреплёнными источниками.')
    blobs = {}
    for role, record in catalog['assets'].items():
        if not isinstance(record.get('file'), str) or '/' in record['file'] or '\\' in record['file']:
            fail('invalid_image', 'Каталог содержит небезопасное имя asset.')
        path = out / record['file']
        if path.is_symlink() or not path.is_file() or path.stat().st_size != record['size']:
            fail('invalid_image', 'Локальный firmware asset повреждён.')
        data = path.read_bytes()
        if hashlib.sha256(data).hexdigest() != record['sha256']:
            fail('invalid_image', 'Хеш firmware asset не совпал с source catalog.')
        blobs[role] = data
    return catalog, blobs


def _sign_encrypt_esp_assets(pl, catalog, blobs, signing_key, flash_key, config_payload, workdir):
    variant = pl['mcu']
    key, flash = workdir/'sbv2.pem', workdir/'flash.key'
    key.write_bytes(signing_key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
    flash.write_bytes(flash_key)
    try:
        os.chmod(str(key), 0o600); os.chmod(str(flash), 0o600)
    except OSError:
        pass
    final = {}
    updated = dict(catalog['assets'])
    for role, address in [('esp_bootloader', 0x1000 if variant == 'esp32' else 0x0), ('esp_app', 0x20000)]:
        if role not in blobs: fail('invalid_image', 'В source catalog отсутствует required ESP asset.')
        source = workdir/(role + '.bin'); signed = workdir/(role + '.signed.bin'); encrypted = workdir/(role + '.encrypted.bin')
        source.write_bytes(blobs[role])
        signed_bytes = _secure_sign_file(source, key, signed)
        if len(signed_bytes) > updated[role]['maximum']:
            fail('invalid_image', 'Подписанный ESP asset выходит за проверенный диапазон Flash.')
        enc = _flash_encrypt_decrypt(signed, flash, address, encrypted, variant)
        final[role] = enc
        updated[role] = dict(updated[role], size=len(enc), sha256=hashlib.sha256(enc).hexdigest(),
            signed_sha256=hashlib.sha256(signed_bytes).hexdigest(), encrypted=True,
            signature='secure_boot_v2_verified', address=address)
    for role in ('esp_partition_table', 'esp_otadata'):
        record = updated[role]
        source = workdir/(role + '.bin'); encrypted = workdir/(role + '.encrypted.bin')
        source.write_bytes(blobs[role])
        enc = _flash_encrypt_decrypt(source, flash, record['address'], encrypted, variant)
        final[role] = enc
        updated[role] = dict(record, size=len(enc), sha256=hashlib.sha256(enc).hexdigest(), encrypted=True)
    config_source = workdir/'config.signed.bin'; config_source.write_bytes(config_payload)
    signed_config = _secure_sign_file(config_source, key, workdir/'config.sbv2.bin')
    if len(signed_config) > 0x4000: fail('invalid_profile', 'Signed owner config не помещается в partition.')
    padded = signed_config + b'\xff' * (0x4000 - len(signed_config))
    padded_path = workdir/'config.partition.bin'; padded_path.write_bytes(padded)
    config_enc = _flash_encrypt_decrypt(padded_path, flash, 0x1c000, workdir/'config.encrypted.bin', variant)
    final['esp_config'] = config_enc
    updated['esp_config'] = {'file': 'owner-config.bin', 'size': len(config_enc),
        'sha256': hashlib.sha256(config_enc).hexdigest(), 'source_sha256': hashlib.sha256(config_payload).hexdigest(),
        'address': 0x1c000, 'maximum': 0x4000, 'format': 'encrypted_oacfg2_secure_boot_v2',
        'signature': 'secure_boot_v2_verified', 'encrypted': True}
    catalog = dict(catalog, assets=updated, qualification='software_review_only',
        signing='ESP Secure Boot v2 offline signature verified with generated RSA-3072 key',
        encryption='Flash Encryption offline encrypt/decrypt round-trips verified; no eFuse state asserted')
    return catalog, final, signed_config


def decrypt_bundle(path, password):
    p = Path(path)
    if p.is_symlink() or not p.is_file() or p.stat().st_size > MAX_BUNDLE or p.stat().st_size < 65:
        fail('invalid_bundle', 'Файл комплекта отсутствует, небезопасен или имеет неверный размер.')
    raw = p.read_bytes()
    if not raw.startswith(MAGIC): fail('invalid_bundle', 'Версия комплекта не поддерживается.')
    salt, nonce, cipher = raw[9:25], raw[25:37], raw[37:]
    try:
        key = Scrypt(salt=salt, length=32, n=2**14, r=8, p=1).derive(password_bytes(password))
        value = json.loads(AESGCM(key).decrypt(nonce, cipher, MAGIC).decode('utf-8'))
    except Exception:
        fail('invalid_password', 'Пароль комплекта неверен или данные изменены.')
    if (not isinstance(value, dict) or set(value) != {'schema', 'manifest', 'entries', 'secrets'} or
            value.get('schema') != 'FLP2-PROVISIONING-1' or not isinstance(value.get('manifest'), dict) or
            value['manifest'].get('schema') != 'FLP2-PROVISIONING-1' or
            value['manifest'].get('authenticated') is not True or value['manifest'].get('ready') is not False):
        fail('invalid_bundle', 'Содержимое комплекта не соответствует схеме.')
    common_entries = {'config.bin', 'device-ca.pem', 'device-cert.pem', 'recovery-profile.json', 'owner-cert-sha256.txt'}
    allowed = common_entries | ({'config.payload.bin', 'esp-secureboot-public.pem'} if value['manifest'].get('profile', {}).get('architecture') == 'esp32' else set())
    entries = value.get('entries')
    manifest_entries = value['manifest'].get('entries')
    if not isinstance(entries, dict) or not isinstance(manifest_entries, dict) or set(entries) != set(manifest_entries) or set(entries) != allowed:
        fail('invalid_bundle', 'Комплект содержит неожиданные внутренние файлы.')
    for name, info in manifest_entries.items():
        if (not isinstance(name, str) or not isinstance(info, dict) or set(info) != {'size', 'sha256'} or
                type(info.get('size')) is not int or not 0 < info['size'] <= 4 * 1024 * 1024 or
                not isinstance(info.get('sha256'), str) or len(info['sha256']) != 64):
            fail('invalid_bundle', 'Описание внутреннего файла имеет неверную схему.')
        try: data = base64.b64decode(entries[name], validate=True)
        except Exception: fail('invalid_bundle', 'Внутренний файл комплекта повреждён.')
        if len(data) != info['size'] or hashlib.sha256(data).hexdigest() != info['sha256']:
            fail('invalid_bundle', 'Контрольная сумма файла комплекта неверна.')
    assets = value['manifest'].get('assets')
    profile = value['manifest'].get('profile')
    if not isinstance(assets, dict) or not isinstance(profile, dict) or profile.get('recovery_profile_version') != 2:
        fail('invalid_bundle', 'Каталог firmware assets или профиль комплекта отсутствует.')
    validate_manifest_profile(profile)
    validate_asset_map(profile, assets)
    try: artifact = json.loads(base64.b64decode(entries['recovery-profile.json'], validate=True).decode('utf-8'))
    except Exception: fail('invalid_bundle', 'Recovery profile artifact повреждён.')
    expected_artifact = make_recovery_artifact(profile)
    if artifact != expected_artifact:
        fail('invalid_bundle', 'Recovery profile artifact не совпадает с authenticated manifest.')
    for role, item in assets.items():
        if role == 'stm_journal_s2_s3':
            continue
        if (not isinstance(role, str) or not isinstance(item, dict) or type(item.get('address')) is not int or
                type(item.get('maximum')) is not int or item['address'] < 0 or item['maximum'] <= 0 or
                not isinstance(item.get('sha256'), str) or len(item['sha256']) != 64 or
                type(item.get('size')) is not int or item['size'] < 0 or item['size'] > item['maximum']):
            fail('invalid_bundle', 'Каталог содержит неверную firmware asset запись.')
    return value


def validate_asset_map(pl, assets):
    if pl['architecture'] == 'esp32':
        boot_addr = 0x1000 if pl['mcu'] == 'esp32' else 0
        boot_max = 0xf000 if pl['mcu'] == 'esp32' else 0x10000
        expected = {'esp_bootloader': (boot_addr, boot_max), 'esp_partition_table': (0x10000, 0x1000),
            'esp_otadata': (0x14000, 0x2000), 'esp_app': (0x20000, 0x100000), 'esp_config': (0x1c000, 0x4000)}
    else:
        expected = {'stm_s0': (0x08000000, 0x4000), 'stm_config_s1': (0x08004000, 0x4000),
            'stm_journal_s2_s3': (0x08008000, 0x8000), 'stm_s4_s5': (0x08010000, 0x30000)}
    if set(assets) != set(expected):
        fail('invalid_bundle', 'Комплект не содержит полного разрешённого firmware asset набора.')
    for role, (address, maximum) in expected.items():
        item = assets[role]
        if role == 'stm_journal_s2_s3':
            if item != {'kind': 'erase_only', 'address': address, 'size': maximum}:
                fail('invalid_bundle', 'STM journal role должен описывать только безопасный erase range.')
            continue
        if (item.get('address') != address or item.get('maximum') != maximum or
                type(item.get('size')) is not int or item.get('size') > maximum):
            fail('invalid_bundle', 'Firmware asset выходит за allowlisted диапазон.')
        name = item.get('file')
        if name is not None and (not isinstance(name, str) or Path(name).name != name):
            fail('invalid_bundle', 'Firmware asset содержит небезопасное имя файла.')


def make_recovery_artifact(pl):
    return {'schema_version': 2, 'recovery_layout_id': pl['layout_id'], 'fqbn': pl['fqbn'],
        'mcu': pl['mcu'], 'mcu_code': pl['mcu_code'], 'device_id': pl['device_id'],
        'physical_flash_size': pl['physical_flash_size'], 'physical_flash_known': True,
        'user_slot': pl['user_slot'], 'app_start': pl['app_start'], 'app_size': pl['app_size']}


def validate_manifest_profile(pl):
    fields = {'fqbn', 'architecture', 'mcu', 'mcu_code', 'layout_id', 'device_id',
        'physical_flash_size', 'app_start', 'app_size', 'staging_start', 'staging_size',
        'protected_start', 'protected_size', 'recovery_profile_version', 'user_slot'}
    if set(pl) != fields or pl.get('recovery_profile_version') != 2:
        fail('invalid_bundle', 'Профиль комплекта содержит непредусмотренные поля.')
    try: device_id = bytes.fromhex(pl['device_id'])
    except Exception: device_id = b''
    if len(device_id) != 32 or not any(device_id):
        fail('invalid_bundle', 'Профиль содержит неверный device ID.')
    if pl['layout_id'] in ESP:
        fqbn_parts = str(pl['fqbn']).split(':')
        mcu, code, s0, s1, size = ESP[pl['layout_id']]
        slot = pl['user_slot']
        if (len(fqbn_parts) < 3 or not all(fqbn_parts[:3]) or fqbn_parts[0].casefold() != 'esp32' or fqbn_parts[1].casefold() != 'esp32' or
            pl['architecture'] != 'esp32' or pl['mcu'] != mcu or pl['mcu_code'] != code or
            pl['physical_flash_size'] != 4 * 1024 * 1024 or type(slot) is not int or slot not in (0,1)):
            fail('invalid_bundle', 'Профиль ESP не совпадает с allowlist разметки.')
        start, stage = ((s0, s1) if slot == 0 else (s1, s0))
        expected = (start, size, stage, size, 0x1c000, 0x4000)
    elif pl['layout_id'] in STM:
        fqbn_parts = str(pl['fqbn']).split(':')
        physical, start, size = STM[pl['layout_id']]
        if (len(fqbn_parts) < 3 or not all(fqbn_parts[:3]) or fqbn_parts[0].casefold() != 'stmicroelectronics' or fqbn_parts[1].casefold() != 'stm32' or
            pl['architecture'] != 'stm32' or pl['mcu'] not in ('stm32f407', 'stm32f407xx') or
            pl['mcu_code'] != 100 or pl['physical_flash_size'] != physical or pl['user_slot'] is not None):
            fail('invalid_bundle', 'Профиль F407 не совпадает с allowlist разметки.')
        expected = (start, size, start + size, size, 0x08004000, 0x4000)
    else:
        fail('invalid_bundle', 'Неизвестная разметка recovery profile.')
    actual = (pl['app_start'], pl['app_size'], pl['staging_start'], pl['staging_size'], pl['protected_start'], pl['protected_size'])
    if actual != expected:
        fail('invalid_bundle', 'Диапазоны профиля расходятся с firmware allowlist.')


def validate_external_assets(bundle_path, value):
    parent = Path(bundle_path).parent
    asset_root = parent / 'firmware-assets'
    manifest_path = asset_root / 'manifest.json'
    if manifest_path.is_symlink() or not manifest_path.is_file() or manifest_path.stat().st_size > 256 * 1024:
        fail('invalid_bundle', 'Не найден внешний firmware-assets manifest комплекта.')
    try:
        public = json.loads(manifest_path.read_text(encoding='utf-8'))
    except Exception:
        fail('invalid_bundle', 'Firmware-assets manifest повреждён.')
    if public.get('assets') != value['manifest']['assets']:
        fail('invalid_bundle', 'Внешний firmware-assets manifest изменён относительно зашифрованного комплекта.')
    if (public.get('schema') != value['manifest'].get('asset_catalog_schema') or
            public.get('profile_id') != value['manifest']['profile'].get('layout_id') or
            public.get('qualification') != value['manifest'].get('asset_qualification') or
            public.get('source_firmware_sha256') != value['manifest'].get('source_firmware_sha256')):
        fail('invalid_bundle', 'Внешний firmware-assets manifest не соответствует source-reviewed схеме.')
    for role, record in value['manifest']['assets'].items():
        filename = record.get('file')
        if filename is None:
            continue
        if not isinstance(filename, str) or Path(filename).name != filename:
            fail('invalid_bundle', 'Firmware asset filename небезопасен.')
        item_path = asset_root / filename
        if item_path.is_symlink() or not item_path.is_file() or item_path.stat().st_size != record['size']:
            fail('invalid_bundle', 'Внешний firmware asset отсутствует или имеет неверный размер.')
        if hashlib.sha256(item_path.read_bytes()).hexdigest() != record['sha256']:
            fail('invalid_bundle', 'Внешний firmware asset изменён.')
    expected_files = {'manifest.json'} | {r['file'] for r in value['manifest']['assets'].values() if isinstance(r.get('file'), str)}
    actual_files = {p.name for p in asset_root.iterdir() if p.is_file()}
    if actual_files != expected_files:
        fail('invalid_bundle', 'Каталог firmware-assets содержит лишние или отсутствующие файлы.')
    for filename in ('device-ca.pem', 'owner-cert-sha256.txt', 'recovery-profile.json'):
        record = value['manifest']['entries'].get(filename)
        candidate = parent / filename
        if not record or candidate.is_symlink() or not candidate.is_file() or candidate.stat().st_size != record['size'] or hashlib.sha256(candidate.read_bytes()).hexdigest() != record['sha256']:
            fail('invalid_bundle', 'Публичный файл комплекта изменён или отсутствует.')


def _entry_bytes(value, name):
    try: return base64.b64decode(value['entries'][name], validate=True)
    except Exception: fail('invalid_bundle', 'Обязательный файл комплекта отсутствует.')


def _private(secret, key):
    try: return serialization.load_pem_private_key(base64.b64decode(secret[key], validate=True), password=None)
    except Exception: fail('invalid_bundle', 'Закрытый ключ комплекта повреждён.')


def _certificate(raw, pem=True):
    try: return x509.load_pem_x509_certificate(raw) if pem else x509.load_der_x509_certificate(raw)
    except Exception: fail('invalid_bundle', 'Сертификат комплекта повреждён.')


def _verify_cert_signature(cert, issuer):
    try:
        issuer.public_key().verify(cert.signature, cert.tbs_certificate_bytes,
                                   ec.ECDSA(cert.signature_hash_algorithm))
    except Exception: fail('invalid_bundle', 'Сертификат устройства не подписан своей CA.')


def _run_espsecure_safely(args):
    tool = Path(__file__).resolve().parents[2] / 'tools' / 'owner-provisioning-tools' / 'espsecure.exe'
    expected = '15c75dc41f427405df2228d0ddcd8b6c8ef79364eeaa51ce70a0e203ac4d769d'
    if not tool.is_file() or hashlib.sha256(tool.read_bytes()).hexdigest() != expected:
        fail('espsecure_unavailable', 'ESP Secure Boot verifier не совпадает с закреплённой версией.')
    try:
        result = subprocess.run([str(tool)] + [str(x) for x in args], stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL, timeout=120, creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
    except (OSError, subprocess.TimeoutExpired): fail('espsecure_failed', 'ESP signature verification не завершилась.')
    if result.returncode: fail('invalid_bundle', 'ESP Secure Boot signature не прошла проверку.')


def _esp_decrypt(ciphertext, flash_key, address, mcu, workdir, label):
    cipher_path, key_path, out_path = workdir/(label+'.cipher'), workdir/(label+'.key'), workdir/(label+'.clear')
    cipher_path.write_bytes(ciphertext); key_path.write_bytes(flash_key)
    try: os.chmod(str(key_path), 0o600)
    except OSError: pass
    xts = ['--aes_xts'] if mcu == 'esp32c3' else []
    _run_espsecure_safely(['decrypt_flash_data'] + xts + ['--keyfile', key_path, '--address', hex(address), '--output', out_path, cipher_path])
    return out_path.read_bytes()


def _verify_signed(data, key_path, workdir, label):
    signed_path = workdir/(label+'.signed')
    signed_path.write_bytes(data)
    _run_espsecure_safely(['verify_signature', '--version', '2', '--keyfile', key_path, signed_path])


def validate_bundle_contents(bundle_path, value):
    entries = value['entries']; secrets_map = value['secrets']; pl = value['manifest']['profile']
    required = {'owner_private_key_pem', 'owner_certificate_pem', 'service_ca_private_key_pem', 'device_private_key_pem',
                'esp_secure_boot_rsa3072_private_key_pem', 'esp_flash_encryption_key'}
    if not isinstance(secrets_map, dict) or set(secrets_map) != required:
        fail('invalid_bundle', 'Набор секретов комплекта неполон или содержит лишние значения.')
    if any(not isinstance(v, (str, type(None))) or (isinstance(v, str) and len(v) > 512 * 1024) for v in secrets_map.values()):
        fail('invalid_bundle', 'Секрет комплекта имеет неверный тип или размер.')
    owner_key = _private(secrets_map, 'owner_private_key_pem')
    # Certificate is carried as a base64 secret to keep all identity material in the authenticated bundle.
    try: owner_cert = x509.load_pem_x509_certificate(base64.b64decode(secrets_map['owner_certificate_pem'], validate=True))
    except Exception: fail('invalid_bundle', 'Сертификат владельца в комплекте повреждён.')
    if owner_key.public_key().public_numbers() != owner_cert.public_key().public_numbers():
        fail('invalid_bundle', 'Сертификат владельца не соответствует закрытому ключу.')
    try:
        owner_usages = owner_cert.extensions.get_extension_for_class(x509.ExtendedKeyUsage).value
        owner_usage = owner_cert.extensions.get_extension_for_class(x509.KeyUsage).value
        now = datetime.now(timezone.utc)
        if (owner_cert.subject != owner_cert.issuer or ExtendedKeyUsageOID.CLIENT_AUTH not in owner_usages or
                ExtendedKeyUsageOID.CODE_SIGNING not in owner_usages or not owner_usage.digital_signature or
                now < owner_cert.not_valid_before_utc or now >= owner_cert.not_valid_after_utc):
            fail('invalid_bundle', 'Сертификат владельца не соответствует роли или сроку действия.')
        owner_key.public_key().verify(owner_cert.signature, owner_cert.tbs_certificate_bytes,
                                     ec.ECDSA(owner_cert.signature_hash_algorithm))
    except x509.ExtensionNotFound: fail('invalid_bundle', 'Сертификат владельца не содержит необходимые расширения.')
    except Failure: raise
    except Exception: fail('invalid_bundle', 'Самоподпись сертификата владельца неверна.')
    owner_pin = hashlib.sha256(owner_cert.public_bytes(serialization.Encoding.DER)).hexdigest()
    if _entry_bytes(value, 'owner-cert-sha256.txt').decode('ascii').strip().casefold() != owner_pin:
        fail('invalid_bundle', 'Owner certificate pin не соответствует сертификату владельца.')
    ca_cert = _certificate(_entry_bytes(value, 'device-ca.pem'))
    ca_key = _private(secrets_map, 'service_ca_private_key_pem')
    if not isinstance(ca_key, ec.EllipticCurvePrivateKey) or not isinstance(ca_key.curve, ec.SECP256R1):
        fail('invalid_bundle', 'Device CA ключ должен быть ECDSA P-256.')
    if ca_key.public_key().public_numbers() != ca_cert.public_key().public_numbers():
        fail('invalid_bundle', 'Device CA сертификат не соответствует закрытому ключу CA.')
    device_cert = _certificate(_entry_bytes(value, 'device-cert.pem'))
    device_key = _private(secrets_map, 'device_private_key_pem')
    if not isinstance(device_key, ec.EllipticCurvePrivateKey) or not isinstance(device_key.curve, ec.SECP256R1):
        fail('invalid_bundle', 'Device TLS ключ должен быть ECDSA P-256.')
    if device_key.public_key().public_numbers() != device_cert.public_key().public_numbers() or device_cert.issuer != ca_cert.subject:
        fail('invalid_bundle', 'Сертификат устройства не соответствует закрытому ключу или CA.')
    _verify_cert_signature(device_cert, ca_cert)
    ca_basic = ca_cert.extensions.get_extension_for_class(x509.BasicConstraints).value
    if ca_basic.ca is not True or ca_cert.subject != ca_cert.issuer:
        fail('invalid_bundle', 'Удостоверение сервиса не является CA сертификатом.')
    ca_key.public_key().verify(ca_cert.signature, ca_cert.tbs_certificate_bytes, ec.ECDSA(ca_cert.signature_hash_algorithm))
    try:
        device_usages = device_cert.extensions.get_extension_for_class(x509.ExtendedKeyUsage).value
        if ExtendedKeyUsageOID.SERVER_AUTH not in device_usages:
            fail('invalid_bundle', 'Сервисный сертификат не имеет назначения TLS server.')
    except x509.ExtensionNotFound: fail('invalid_bundle', 'Сервисный сертификат не имеет TLS ExtendedKeyUsage.')
    server_hash = device_cert.fingerprint(hashes.SHA256()).hex()
    config = _entry_bytes(value, 'config.bin')
    verified_assets = []
    with tempfile.TemporaryDirectory(prefix='flp2-pinned-', dir=str(_provisioning_work_root())) as temp:
        pinned_catalog, pinned_blobs = _make_catalog(pl, Path(temp))
    if (value['manifest'].get('asset_catalog_schema') != pinned_catalog.get('schema') or
            value['manifest'].get('source_firmware_sha256') != pinned_catalog.get('source_firmware_sha256')):
        fail('invalid_bundle', 'Комплект не соответствует закреплённому firmware source catalog.')
    if pl['architecture'] == 'stm32':
        if (config[:8] != b'FLPCFG1\0' or struct.unpack('>I', config[8:12])[0] != 1 or
                struct.unpack('>I', config[12:16])[0] != 100 or config[16:48] != bytes.fromhex(pl['device_id']) or
                config[48:113] != owner_key.public_key().public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint) or
                config[113:145] != hashlib.sha256(owner_cert.public_bytes(serialization.Encoding.DER)).digest() or
                struct.unpack('>I', config[145:149])[0] != 3 or struct.unpack('>I', config[149:153])[0] != 4096 or
                struct.unpack('>I', config[153:157])[0] != 120 or config[157:160] != b'\0\0\0' or
                struct.unpack('>I', config[160:164])[0] != (zlib.crc32(config[:160]) & 0xffffffff) or config[170:176] != b'\0'*6):
            fail('invalid_bundle', 'FLPCFG1 поля или CRC не соответствуют профилю и сертификату владельца.')
        cert_len, key_len, owner_len = struct.unpack('>HHH', config[164:170])
        if 176 + cert_len + key_len + owner_len != len(config): fail('invalid_bundle', 'FLPCFG1 длины DER выходят за область конфигурации.')
        c = _certificate(config[176:176+cert_len], pem=False)
        try: k = serialization.load_der_private_key(config[176+cert_len:176+cert_len+key_len], password=None)
        except Exception: fail('invalid_bundle', 'FLPCFG1 DER ключ устройства повреждён.')
        owner_der = config[176+cert_len+key_len:]
        if (c.fingerprint(hashes.SHA256()) != device_cert.fingerprint(hashes.SHA256()) or
                k.public_key().public_numbers() != device_key.public_key().public_numbers() or
                owner_der != owner_cert.public_bytes(serialization.Encoding.DER)):
            fail('invalid_bundle', 'FLPCFG1 сертификаты или ключи не совпадают с комплектом.')
        asset_root = Path(bundle_path).parent / 'firmware-assets'
        for role in ('stm_s0', 'stm_s4_s5'):
            record = value['manifest']['assets'][role]
            if (record.get('source_sha256') != pinned_catalog['assets'][role].get('source_sha256') or
                    (asset_root / record['file']).read_bytes() != pinned_blobs[role]):
                fail('invalid_bundle', 'STM32 image bytes не совпадают с source-pinned firmware template.')
        verified_assets.extend(('stm_s0', 'stm_config_s1', 'stm_s4_s5', 'stm_journal_s2_s3'))
    else:
        if secrets_map['esp_secure_boot_rsa3072_private_key_pem'] is None or secrets_map['esp_flash_encryption_key'] is None:
            fail('invalid_bundle', 'ESP Secure Boot/Flash Encryption ключи отсутствуют.')
        sb_key = _private(secrets_map, 'esp_secure_boot_rsa3072_private_key_pem')
        if not isinstance(sb_key, rsa.RSAPrivateKey) or sb_key.key_size != 3072:
            fail('invalid_bundle', 'ESP Secure Boot signer должен быть RSA-3072.')
        public_pem = _entry_bytes(value, 'esp-secureboot-public.pem')
        if public_pem != sb_key.public_key().public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo):
            fail('invalid_bundle', 'Публичный Secure Boot ключ не соответствует закрытому RSA ключу.')
        flash_key = base64.b64decode(secrets_map['esp_flash_encryption_key'], validate=True)
        if len(flash_key) != 32: fail('invalid_bundle', 'ESP Flash Encryption key должен быть 32 байта.')
        with private_workdir('flp2-verify-') as d:
            signing_pem = d/'signer.pem'
            signing_pem.write_bytes(sb_key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
            try: os.chmod(str(signing_pem), 0o600)
            except OSError: pass
            for role in ('esp_bootloader', 'esp_app'):
                rec = value['manifest']['assets'][role]
                encrypted = (Path(bundle_path).parent/'firmware-assets'/rec['file']).read_bytes()
                clear = _esp_decrypt(encrypted, flash_key, rec['address'], pl['mcu'], d, role)
                template = pinned_blobs[role]
                sector_padded = (len(template) + 4095) & ~4095
                if (rec.get('source_sha256') != pinned_catalog['assets'][role].get('source_sha256') or
                        hashlib.sha256(clear).hexdigest() != rec.get('signed_sha256') or
                        len(clear) != sector_padded + 4096 or clear[:len(template)] != template or
                        clear[len(template):sector_padded] != b'\xff' * (sector_padded-len(template))):
                    fail('invalid_bundle', 'Подписанный ESP image не совпадает с manifest.')
                _verify_signed(clear, signing_pem, d, role)
                verified_assets.append(role)
            for role in ('esp_partition_table', 'esp_otadata'):
                rec = value['manifest']['assets'][role]
                encrypted = (Path(bundle_path).parent/'firmware-assets'/rec['file']).read_bytes()
                clear = _esp_decrypt(encrypted, flash_key, rec['address'], pl['mcu'], d, role)
                if (hashlib.sha256(clear).hexdigest() != rec.get('source_sha256') or
                        clear != pinned_blobs[role] or rec.get('source_sha256') != pinned_catalog['assets'][role].get('source_sha256')):
                    fail('invalid_bundle', 'ESP data asset не совпадает с source-pinned manifest.')
                verified_assets.append(role)
            clear_cfg = _esp_decrypt(config, flash_key, 0x1c000, pl['mcu'], d, 'config')
            if clear_cfg[:8] != b'OACFG2\0\0' or struct.unpack('>I', clear_cfg[8:12])[0] != 1:
                fail('invalid_bundle', 'OACFG2 magic или версия неверны.')
            signed_length = struct.unpack('>I', clear_cfg[12:16])[0]
            mcu_code = 1 if pl['mcu'] == 'esp32' else 2
            if (signed_length < 197 or signed_length > 16*1024 or struct.unpack('>I', clear_cfg[16:20])[0] != mcu_code or
                clear_cfg[20:52] != bytes.fromhex(pl['device_id']) or
                clear_cfg[52:60] != struct.pack('>II', pl['app_start'], pl['app_size']) or
                clear_cfg[60:92] != struct.pack('>IIIIIIII', 4096, pl['staging_start'], pl['staging_size'],
                    pl['protected_start'], pl['protected_size'], 3, 4096, 120) or
                clear_cfg[157:189] != hashlib.sha256(owner_cert.public_bytes(serialization.Encoding.DER)).digest() or
                clear_cfg[92:157] != owner_key.public_key().public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)):
                fail('invalid_bundle', 'OACFG2 профиль или pin не совпадает с authenticated identity.')
            ca_len, cert_len, key_len = struct.unpack('>HHH', clear_cfg[189:195]); ssid_len, wifi_len = clear_cfg[195:197]
            if signed_length != 197 + ca_len + cert_len + key_len + ssid_len + wifi_len:
                fail('invalid_bundle', 'OACFG2 длины полей не совпадают с signed_length.')
            cursor = 197; owner_ca = clear_cfg[cursor:cursor+ca_len]; cursor += ca_len
            embedded_cert = clear_cfg[cursor:cursor+cert_len]; cursor += cert_len
            embedded_key = clear_cfg[cursor:cursor+key_len]; cursor += key_len
            ssid, wifi = clear_cfg[cursor:cursor+ssid_len], clear_cfg[cursor+ssid_len:cursor+ssid_len+wifi_len]
            if (owner_ca != owner_cert.public_bytes(serialization.Encoding.PEM) or embedded_cert != device_cert.public_bytes(serialization.Encoding.PEM) or
                embedded_key != device_key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()) or
                not ssid_len or ssid_len > 32 or wifi_len > 64 or b'\0' in ssid or b'\0' in wifi):
                fail('invalid_bundle', 'OACFG2 TLS, owner CA или Wi-Fi материал не согласован.')
            padded_len = (signed_length + 4095) & ~4095
            signed_total = padded_len + 4096
            if clear_cfg[signed_length:padded_len] != b'\xff' * (padded_len-signed_length):
                fail('invalid_bundle', 'OACFG2 sector padding before Secure Boot signature is invalid.')
            _verify_signed(clear_cfg[:signed_total], signing_pem, d, 'owner-config')
            if _entry_bytes(value, 'config.payload.bin') != clear_cfg[:signed_total]:
                fail('invalid_bundle', 'Зашифрованный OACFG2 не совпадает с подписанным payload комплекта.')
            if clear_cfg[signed_total:] != b'\xff' * (len(clear_cfg)-signed_total):
                fail('invalid_bundle', 'OACFG2 padding после Secure Boot signature sector неверен.')
            verified_assets.append('esp_config')
    if secrets_map['esp_secure_boot_rsa3072_private_key_pem'] is None and pl['architecture'] == 'stm32':
        pass
    return {'owner_certificate_sha256': owner_pin, 'service_ca_sha256': ca_cert.fingerprint(hashes.SHA256()).hex(),
            'service_certificate_sha256': server_hash, 'profile': make_recovery_artifact(pl),
            'assets_verified': True, 'verified_asset_roles': sorted(verified_assets)}


def publish_directory(dest, files):
    """Prepare in the private AppData tree, then exclusively publish final files."""
    import errno
    import shutil
    target = Path(dest)
    if target.exists() or target.is_symlink():
        fail('destination_exists', 'Каталог назначения уже существует; перезапись запрещена.')
    parent = target.parent.resolve()
    if target.parent.is_symlink() or not parent.is_dir():
        fail('unsafe_path', 'Каталог назначения небезопасен.')
    with private_workdir('publish-') as work:
        temp = work / 'payload'
        temp.mkdir()
        for name, content in files.items():
            relative = Path(name)
            if relative.is_absolute() or any(part in ('..', '') for part in relative.parts):
                fail('unsafe_path', 'Имя опубликованного файла выходит за каталог комплекта.')
            path = temp / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open('xb') as stream:
                stream.write(content)
                stream.flush()
                os.fsync(stream.fileno())
        try:
            os.rename(str(temp), str(target))
        except OSError as exc:
            if exc.errno != errno.EXDEV and getattr(exc, 'winerror', None) != 17:
                raise
            # The only outside-AppData directory is the requested final export.
            # Reserve it exclusively; a failure never deletes an existing export.
            target.mkdir()
            try:
                _secure_temp_acl(target)
                for source in sorted(temp.rglob('*')):
                    destination = target / source.relative_to(temp)
                    if source.is_dir():
                        destination.mkdir()
                    else:
                        with source.open('rb') as input_stream, destination.open('xb') as output:
                            shutil.copyfileobj(input_stream, output)
                            output.flush()
                            os.fsync(output.fileno())
            except Exception:
                if target.is_dir() and not target.is_symlink():
                    shutil.rmtree(str(target))
                raise


def prepare(req, destination, bundle_password):
    pl = plan(req)
    owner_key, owner_cert = load_owner(req)
    # Individual ECDSA device CA and TLS key/cert; the owner identity remains separate.
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    ca_key = ec.generate_private_key(ec.SECP256R1())
    cn = 'FLP2 device CA ' + secrets.token_hex(8)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, cn)])
    ca_cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(ca_key.public_key())
        .serial_number(x509.random_serial_number()).not_valid_before(now).not_valid_after(now + timedelta(days=3650))
        .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
        .add_extension(x509.KeyUsage(digital_signature=True, content_commitment=False, key_encipherment=False,
            data_encipherment=False, key_agreement=False, key_cert_sign=True, crl_sign=True,
            encipher_only=False, decipher_only=False), critical=True).sign(ca_key, hashes.SHA256()))
    dev_key = ec.generate_private_key(ec.SECP256R1())
    dev_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, 'FLP2 device ' + pl['device_id'][:16])])
    dev_cert = (x509.CertificateBuilder().subject_name(dev_name).issuer_name(name).public_key(dev_key.public_key())
        .serial_number(x509.random_serial_number()).not_valid_before(now).not_valid_after(now + timedelta(days=825))
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
        .sign(ca_key, hashes.SHA256()))
    config = make_config(pl, owner_key, owner_cert, ca_cert, dev_cert, dev_key, req)
    secrets_map = {
        'owner_private_key_pem': base64.b64encode(owner_key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())).decode('ascii'),
        'owner_certificate_pem': base64.b64encode(owner_cert.public_bytes(serialization.Encoding.PEM)).decode('ascii'),
        'service_ca_private_key_pem': base64.b64encode(ca_key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())).decode('ascii'),
        'device_private_key_pem': base64.b64encode(dev_key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())).decode('ascii'),
        'esp_secure_boot_rsa3072_private_key_pem': None,
        'esp_flash_encryption_key': None,
    }
    asset_files = {}
    catalog = None
    signed_config = None
    if pl['architecture'] == 'esp32':
        # Native ESP signing/encryption material is distinct from the owner key.
        sb_key = rsa.generate_private_key(public_exponent=65537, key_size=3072)
        secrets_map['esp_secure_boot_rsa3072_private_key_pem'] = base64.b64encode(
            sb_key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())).decode('ascii')
        flash_key = secrets.token_bytes(32)
        secrets_map['esp_flash_encryption_key'] = base64.b64encode(flash_key).decode('ascii')
    try:
        with private_workdir('flp2-owner-provision-') as workdir:
            base_catalog, source_blobs = _make_catalog(pl, workdir)
            if pl['architecture'] == 'esp32':
                catalog, derived, signed_config = _sign_encrypt_esp_assets(pl, base_catalog, source_blobs,
                    sb_key, flash_key, config, workdir)
                config_record = catalog['assets']['esp_config']
                asset_files['firmware-assets/' + config_record['file']] = derived['esp_config']
                config = derived.pop('esp_config')
                for role, blob in derived.items():
                    record = catalog['assets'][role]
                    asset_files['firmware-assets/' + record['file']] = blob
            else:
                catalog = base_catalog
                for role, blob in source_blobs.items():
                    record = catalog['assets'][role]
                    asset_files['firmware-assets/' + record['file']] = blob
                assets = dict(catalog['assets'])
                config_hash = hashlib.sha256(config).hexdigest()
                assets['stm_config_s1'] = {'file': None, 'size': len(config), 'sha256': config_hash,
                    'source_sha256': config_hash, 'address': 0x08004000, 'maximum': 0x4000,
                    'format': 'FLPCFG1', 'encrypted_bundle_only': True}
                assets['stm_journal_s2_s3'] = {'kind': 'erase_only', 'address': 0x08008000, 'size': 0x8000}
                catalog = dict(catalog, assets=assets)
    except Failure:
        raise
    except Exception:
        fail('invalid_image', 'Source-pinned assets, Secure Boot signing или Flash Encryption проверка не прошли.')
    # Recovery profile artifact is intentionally the exact import schema accepted by owner_access_dialog.
    recovery_profile_json = make_recovery_artifact(pl)
    entries = {'config.bin': config, 'device-ca.pem': ca_cert.public_bytes(serialization.Encoding.PEM),
               'device-cert.pem': dev_cert.public_bytes(serialization.Encoding.PEM),
               'recovery-profile.json': json.dumps(recovery_profile_json, sort_keys=True, separators=(',', ':')).encode(),
               'owner-cert-sha256.txt': hashlib.sha256(owner_cert.public_bytes(serialization.Encoding.DER)).hexdigest().encode() + b'\n'}
    if pl['architecture'] == 'esp32':
        entries['config.payload.bin'] = signed_config
        entries['esp-secureboot-public.pem'] = sb_key.public_key().public_bytes(
            serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo)
    for role, record in catalog['assets'].items():
        if record.get('file') is None:
            continue
        blob = asset_files.get('firmware-assets/' + record['file'])
        if blob is None:
            continue
        if len(blob) != record['size'] or hashlib.sha256(blob).hexdigest() != record['sha256']:
            fail('invalid_image', 'Derived asset не совпал с AEAD manifest.')
    manifest_entries = {n: {'size': len(v), 'sha256': hashlib.sha256(v).hexdigest()} for n, v in entries.items()}
    manifest = {'schema': 'FLP2-PROVISIONING-1', 'profile': pl, 'entries': manifest_entries,
                'assets': catalog['assets'], 'asset_catalog_schema': catalog['schema'],
                'asset_qualification': catalog['qualification'], 'source_firmware_sha256': catalog.get('source_firmware_sha256'),
                'assets_ready': True, 'software_verified': True,
                'authenticated': True, 'ready': False, 'status': 'prepared_local_only',
                'blocking_reasons': (['Нет аппаратной проверки модели, Flash и защиты.',
                    'RDP/WRP protection требует контролируемой аппаратной операции.'] if pl['architecture'] == 'stm32' else
                    ['Нет аппаратной проверки модели, Flash и защиты.',
                     'Secure Boot trust digest и Flash Encryption release provisioning требуют контролируемой аппаратной операции.'])}
    payload = {'schema': 'FLP2-PROVISIONING-1', 'manifest': manifest,
        'entries': {n: base64.b64encode(v).decode('ascii') for n, v in entries.items()},
        'secrets': secrets_map}
    encrypted = encrypt_bundle(payload, bundle_password)
    report = {'schema': manifest['schema'], 'status': manifest['status'], 'ready': False,
        'profile': recovery_profile_json,
        'owner_certificate_sha256': hashlib.sha256(owner_cert.public_bytes(serialization.Encoding.DER)).hexdigest(),
        'service_ca_sha256': ca_cert.fingerprint(hashes.SHA256()).hex(),
        'service_certificate_sha256': dev_cert.fingerprint(hashes.SHA256()).hex(),
        'public_assets': {n: v for n, v in manifest_entries.items() if n != 'config.bin'},
        'firmware_assets': catalog,
        'blocking_reasons': manifest['blocking_reasons']}
    public_report = json.dumps(report, ensure_ascii=False, sort_keys=True, indent=2).encode('utf-8')
    pub = {'device-ca.pem': entries['device-ca.pem'], 'owner-cert-sha256.txt': entries['owner-cert-sha256.txt'],
           'recovery-profile.json': entries['recovery-profile.json'], 'report.json': public_report,
           'firmware-assets/manifest.json': json.dumps(catalog, sort_keys=True, indent=2).encode('utf-8') + b'\n',
           'bundle.flpprov': encrypted}
    pub.update(asset_files)
    publish_directory(destination, pub)
    return report


def dispatch(req):
    action = req.get('action')
    if action == 'validate_request':
        p = plan(req.get('request')); owner_key, owner_cert = load_owner(req['request'])
        return {'profile': p, 'owner_certificate_sha256': owner_cert.fingerprint(hashes.SHA256()).hex(),
                'ready': False, 'status': 'validated_local_only'}
    if action == 'prepare_bundle': return prepare(req['request'], req['destination'], req.get('bundle_password'))
    if action in ('validate_bundle', 'open_bundle'):
        value = decrypt_bundle(req['bundle_path'], req.get('bundle_password'))
        validate_external_assets(req['bundle_path'], value)
        identity = validate_bundle_contents(req['bundle_path'], value)
        if action == 'open_bundle':
            value['authenticated'] = True
            value['verified_identity'] = identity
            return value
        return {'schema': value['schema'], 'manifest': value['manifest'], 'ready': False,
                'authenticated': True, 'verified_identity': identity}
    fail('invalid_request', 'Операция не поддерживается.')


def main():
    try: result = dispatch(json.loads(sys.stdin.buffer.read().decode('utf-8'))); response = {'ok': True, 'result': result}
    except Failure as exc: response = {'ok': False, 'error': exc.code, 'message': exc.message}
    except Exception: response = {'ok': False, 'error': 'worker_failed', 'message': 'Локальная криптографическая операция не выполнена.'}
    sys.stdout.write(json.dumps(response, ensure_ascii=True, separators=(',', ':')))


if __name__ == '__main__': main()
