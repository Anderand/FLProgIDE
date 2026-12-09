"""Local-only owner/recovery provisioning facade (Python 3.8 compatible).

All cryptography and secret-bearing serialization is delegated to the isolated
Python 3.14 worker. This module performs no hardware or network operations.
"""
from __future__ import annotations

import json
import base64
from pathlib import Path
import subprocess


class ProvisioningError(ValueError):
    def __init__(self, message, code='provisioning_error'):
        super(ProvisioningError, self).__init__(message)
        self.message, self.code = message, code


def _runtime():
    root = Path(__file__).resolve().parents[2]
    runtime = root / 'tools' / 'owner-access-python' / 'runtime' / 'python.exe'
    worker = Path(__file__).resolve().with_name('owner_provisioning_worker.py')
    if not runtime.is_file() or not worker.is_file():
        raise ProvisioningError('Изолированный криптографический runtime не установлен.', 'runtime_unavailable')
    return runtime, worker


def _call(action, request, timeout=180):
    runtime, worker = _runtime()
    payload = dict(request)
    payload['action'] = action
    try:
        result = subprocess.run([str(runtime), '-I', '-B', '-S', str(worker)],
            input=json.dumps(payload, ensure_ascii=True, separators=(',', ':')).encode('utf-8'),
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=timeout,
            creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0), cwd=str(runtime.parent))
    except (OSError, subprocess.TimeoutExpired):
        raise ProvisioningError('Локальная подготовка не завершилась.', 'worker_failed')
    try:
        response = json.loads(result.stdout.decode('utf-8'))
    except (UnicodeError, ValueError):
        raise ProvisioningError('Криптографический worker вернул некорректный ответ.', 'worker_failed')
    if result.returncode or not isinstance(response, dict) or response.get('ok') is not True:
        error = response.get('error', 'worker_failed') if isinstance(response, dict) else 'worker_failed'
        raise ProvisioningError(response.get('message', 'Локальная операция отклонена.') if isinstance(response, dict) else 'Локальная операция отклонена.', error)
    return response.get('result')


def validate_provisioning_request(request):
    """Validate exact profile/identity inputs and return a secret-free preview."""
    return _call('validate_request', {'request': request}, timeout=60)


def prepare_provisioning_bundle(destination, request, bundle_password):
    """Create one no-clobber encrypted bundle and public, non-secret metadata."""
    if not isinstance(request, dict):
        raise ProvisioningError('Параметры подготовки должны быть объектом.', 'invalid_request')
    return _call('prepare_bundle', {'destination': str(Path(destination).absolute()),
        'request': request, 'bundle_password': bundle_password})


def validate_provisioning_bundle(bundle_path, bundle_password):
    """Authenticate and validate bundle without returning secret contents."""
    return _call('validate_bundle', {'bundle_path': str(Path(bundle_path).absolute()),
        'bundle_password': bundle_password})


def open_provisioning_bundle(bundle_path, bundle_password):
    """Decrypt bundle in worker and return authenticated payload to installer."""
    value = _call('open_bundle', {'bundle_path': str(Path(bundle_path).absolute()),
        'bundle_password': bundle_password})
    try:
        value['config'] = base64.b64decode(value['entries']['config.bin'], validate=True)
    except Exception:
        raise ProvisioningError('Зашифрованная конфигурация комплекта повреждена.', 'invalid_bundle')
    return value
