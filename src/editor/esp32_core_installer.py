"""Install an optional ESP32 core into a new, isolated portable directory."""

import json
import os
import queue
import shutil
import subprocess
import tempfile
import threading
import urllib.request
from pathlib import Path

from deployment import _atomic_write_text, read_cli_configuration
from esp32_core import _core_data_root, ESP32_INDEX_URL
from esp32_flprog_boards import migrate_flprog_boards
from owned_process import spawn_owned_process, terminate_owned_tree, close_owned_tree


LEGACY_VERSIONS = ('2.0.17', '2.0.9')


class CoreInstallError(RuntimeError):
    pass


class CoreInstallCancelled(CoreInstallError):
    pass


def _check_cancelled(cancel_event):
    if cancel_event is not None and cancel_event.is_set():
        raise CoreInstallCancelled('Установка отменена.')


def _run_cli(command, on_output, cancel_event):
    """Drain output on a reader thread so cancellation also works during silence."""
    _check_cancelled(cancel_event)
    env = {key: value for key, value in os.environ.items() if not key.upper().startswith('ARDUINO_')}
    try:
        process = spawn_owned_process(command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            encoding='utf-8', errors='replace', env=env,
            creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
    except (OSError, RuntimeError) as exc:
        raise CoreInstallError('Не удалось запустить Arduino CLI: ' + str(exc)) from exc
    lines = queue.Queue()

    def read_output():
        try:
            for line in process.stdout:
                lines.put(line.rstrip('\r\n'))
        finally:
            process.stdout.close()
            lines.put(None)

    reader = threading.Thread(target=read_output, daemon=True)
    reader.start()
    tail = []
    try:
        while True:
            _check_cancelled(cancel_event)
            try:
                line = lines.get(timeout=0.1)
            except queue.Empty:
                continue
            if line is None:
                break
            tail.append(line)
            del tail[:-12]
            if on_output:
                on_output(line)
        while process.poll() is None:
            _check_cancelled(cancel_event)
            if cancel_event is not None:
                cancel_event.wait(0.1)
            else:
                threading.Event().wait(0.1)
        _check_cancelled(cancel_event)
        if process.returncode:
            raise CoreInstallError('Arduino CLI завершился с кодом %s.\n%s' %
                                   (process.returncode, '\n'.join(tail)))
    finally:
        if process.poll() is None:
            terminate_owned_tree(process)
        close_owned_tree(process)
        process.wait()
        reader.join(timeout=1)


def _write_config(path, settings):
    _atomic_write_text(path, json.dumps(settings, ensure_ascii=False, indent=2))


def _seed_cli_data(source, stage, version):
    """Copy indexes and CLI tools into the private root without modifying source."""
    for name in ('package_index.json', 'library_index.json',
                 'package_index.json.sig', 'library_index.json.sig'):
        if (source / name).is_file():
            shutil.copy2(source / name, stage / name)
    # Missing indexes trigger CLI downloads from downloads.arduino.cc.
    for name in ('package_index.json', 'library_index.json'):
        if not (stage / name).exists():
            raise CoreInstallError('Отсутствует индекс Arduino CLI: ' + str(source / name))
    builtin = source / 'packages/builtin'
    if not builtin.is_dir():
        raise CoreInstallError('Отсутствуют инструменты Arduino CLI: ' + str(builtin))
    shutil.copytree(builtin, stage / 'packages/builtin')
    index = stage / 'package_esp32_index.json'
    existing = source / index.name
    if existing.is_file():
        shutil.copy2(existing, index)

    def contains_version():
        try:
            data = json.loads(index.read_text(encoding='utf-8'))
            return any(p.get('name') == 'esp32' and any(
                platform.get('version') == version for platform in p.get('platforms', []))
                for p in data.get('packages', []))
        except (OSError, ValueError, TypeError, AttributeError):
            return False

    if not contains_version():
        # Updating all indexes also contacts downloads.arduino.cc, which may
        # be unavailable even when the ESP32 index and packages are reachable.
        with urllib.request.urlopen(ESP32_INDEX_URL, timeout=30) as response:
            index.write_bytes(response.read())
        if not contains_version():
            raise CoreInstallError('В индексе ESP32 отсутствует версия ' + version)

    data = json.loads(index.read_text(encoding='utf-8'))
    platform = next(platform for package in data['packages'] if package.get('name') == 'esp32'
                    for platform in package.get('platforms', []) if platform.get('version') == version)
    for dependency in platform.get('toolsDependencies', []):
        parts = [dependency.get(key) for key in ('packager', 'name', 'version')]
        if not all(isinstance(part, str) and part not in ('', '.', '..') and
                   '/' not in part and '\\' not in part and ':' not in part for part in parts):
            raise CoreInstallError('Некорректная зависимость инструмента ESP32.')
        packager, name, tool_version = parts
        relative = Path('packages') / packager / 'tools' / name / tool_version
        local = source / relative
        target = stage / relative
        if local.is_dir() and not target.exists():
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copytree(local, target)


def install_esp32_core(config, cli, version, on_output=None, cancel_event=None):
    """Run synchronously in a worker. Publish only after a successful install.

    Existing destinations are never replaced. The caller may cancel using an Event.
    """
    if version not in LEGACY_VERSIONS:
        raise CoreInstallError('Установка этой версии ESP32 не разрешена.')
    _check_cancelled(cancel_event)
    try:
        config = Path(config)
        settings = read_cli_configuration(config, cli)
        destination = _core_data_root(settings, version)
        destination.parent.mkdir(parents=True, exist_ok=True)
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise CoreInstallError('Не удалось прочитать конфигурацию CLI: ' + str(exc)) from exc
    lock = destination.with_name(destination.name + '.install.lock')
    try:
        descriptor = os.open(str(lock), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    except FileExistsError as exc:
        raise CoreInstallError('Установка уже запущена или остался файл блокировки: ' + str(lock)) from exc
    except OSError as exc:
        raise CoreInstallError(str(exc)) from exc
    stage = None
    try:
        with os.fdopen(descriptor, 'w', encoding='ascii') as stream:
            stream.write(str(os.getpid()))
        if os.path.lexists(str(destination)):
            raise CoreInstallError('Каталог ядра уже существует. Он сохранён без изменений: ' + str(destination))
        _check_cancelled(cancel_event)
        stage = Path(tempfile.mkdtemp(prefix=destination.name + '.install-', dir=str(destination.parent)))
        _seed_cli_data(Path(settings['directories']['data']), stage, version)
        _check_cancelled(cancel_event)
        private_settings = {
            'directories': {'data': str(stage), 'downloads': str(stage / 'downloads'),
                            'user': str(stage / 'sketchbook')},
            'board_manager': {'additional_urls': []},
        }
        cli_config = stage / 'arduino-cli.json'
        _write_config(cli_config, private_settings)
        prefix = [str(cli), '--config-file', str(cli_config)]
        _run_cli(prefix + ['core', 'install', '--no-overwrite', '--skip-post-install',
                           'esp32:esp32@' + version], on_output, cancel_event)
        platform = stage / 'packages/esp32/hardware/esp32' / version
        if not (platform / 'boards.txt').is_file() or not (platform / 'platform.txt').is_file():
            raise CoreInstallError('CLI не создал файлы установленного ядра ESP32.')
        source_platform = Path(settings['directories']['data']) / 'packages/esp32/hardware/esp32/3.3.11'
        overlay = migrate_flprog_boards(source_platform, platform)
        if on_output:
            for ident, reason in overlay.skipped:
                on_output('Плата FLProg %s пропущена: %s' % (ident, reason))
        # Match the project build configuration after moving the staging directory.
        final_settings = dict(settings,
            directories=dict(settings['directories'], data=str(destination),
                             downloads=str(destination / 'downloads')),
            board_manager=dict(settings.get('board_manager', {}), additional_urls=[ESP32_INDEX_URL]))
        _write_config(cli_config, final_settings)
        _check_cancelled(cancel_event)
        if os.path.lexists(str(destination)):
            raise CoreInstallError('Каталог ядра уже существует: ' + str(destination))
        stage.rename(destination)
        stage = None
        return destination / 'arduino-cli.json'
    except CoreInstallError:
        raise
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise CoreInstallError('Не удалось установить ядро ESP32: ' + str(exc)) from exc
    finally:
        if stage is not None:
            shutil.rmtree(stage, ignore_errors=True)
        try:
            lock.unlink()
        except OSError:
            pass
