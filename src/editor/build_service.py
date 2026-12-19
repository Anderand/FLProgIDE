"""Arduino CLI execution and diagnostics, independent of the desktop UI."""
from __future__ import annotations

import json
import hashlib
import os
import queue
from contextlib import nullcontext, ExitStack
import re
import shutil
import subprocess
import threading
import tempfile
import time
import uuid
from pathlib import Path
from deployment import app_data_root, configure_temporary_directory
from shared_build_cache import BuildActivityLock, BuildCancelled, SharedBuildWorkspace, build_identity
from port_service import upload_target, UploadPortLock, public_target, redact_upload_text, upload_command
from board_service import BoardService, split_fqbn
from firmware_export import create_staging, publish_payload
from firmware_manager import resolve_profile, memory_plan, inspect_package, validate_build_output
from owned_process import spawn_owned_process, terminate_owned_tree, close_owned_tree
from local_libraries import compile_library_arguments, remap_project_library_arguments
from build_jobs import plan_jobs, format_jobs, is_host_oom
from esp32_core import normalize_esp32_core_version, esp32_core_config, esp32_core_status
from core_cache_config import prepare_core_cache_config
from exact_build_cache import (ExactBuildCache, build_input_key, size_report_line, _size_report,
                               recover_esp32_size_report)

ANSI = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
DIAGNOSTIC = re.compile(r"^(.+?):(\d+)(?::(\d+))?:\s*(fatal error|error|warning|note):\s*(.*)$")
EMPTY_OLED_SETVALUE_CALL = re.compile(
    r"\boled_fld_[A-Za-z][A-Za-z0-9]*_\d+\s*\.\s*setValue\s*\(\s*\)")
NON_CODE = re.compile(r'//[^\r\n]*|/\*.*?\*/|"(?:\\.|[^"\\])*"|\'(?:\\.|[^\'\\])*\'', re.DOTALL)
NETWORK_WIFI_TYPE = re.compile(r"\bFLProgOnBoardWifiInterface\b")
NETWORK_WIRED_TYPE = re.compile(r"\b(?:FLProgWiznetInterface|FLProgRmiiInterface)\b")
NETWORK_AMBIGUOUS_TYPE = re.compile(r"\bFLProgNetworkInterface\b")
NETWORK_OTA_TOKEN = re.compile(r"\b(?:FLProgOTA|FLProgNetworkOta(?:Wiznet|Stm32Wiznet)?|FLProgOtaUniversalBlock|ArduinoOTA)\b")
NETWORK_EXTRA_FLAGS_PROPERTY = re.compile(r"(?:^|\.)compiler\.cpp\.extra_flags\s*=(.*)$")
MAX_OTA_PASSWORD_BYTES = 4096

BUILD_STAGES = {
    'preparation': 'Подготовка сборки',
    'cache_wait': 'Ожидание кэша сборки',
    'synchronization': 'Синхронизация проекта',
    'source_diagnostics': 'Проверка исходника',
    'compile': 'Компиляция',
    'validation': 'Проверка результата сборки',
    'upload': 'Загрузка прошивки',
    'export': 'Экспорт прошивки',
}


class BuildProgress:
    """Report completed work without estimating compiler or uploader duration."""

    def __init__(self, events, planned):
        self.events = events
        self.planned = set(planned)
        self.status = {stage: ('not_started' if stage in self.planned else 'skipped')
                       for stage in BUILD_STAGES}
        self.seconds = {}
        self.active = None
        self.started = None

    def _emit(self, stage, status, seconds):
        completed = sum(self.status[key] == 'success' for key in self.planned)
        progress = int(100 * completed / max(1, len(self.planned)))
        self.events.put(('build_progress', {'stage': stage, 'status': status,
                         'seconds': seconds, 'progress': progress, 'label': BUILD_STAGES[stage]}))

    def begin(self, stage):
        if self.active is not None:
            raise RuntimeError('Previous build stage is still active: %s' % self.active)
        self.active = stage
        self.started = time.perf_counter()
        self.status[stage] = 'running'
        self._emit(stage, 'running', 0.0)

    def finish(self, status='success'):
        if self.active is None:
            return
        stage = self.active
        seconds = round(time.perf_counter() - self.started, 3)
        self.seconds[stage] = seconds
        self.status[stage] = status
        self.active = None
        self.started = None
        self._emit(stage, status, seconds)


def _optional_build_input_key(command, sketch, emit):
    """Cache inspection must never prevent an ordinary compilation."""
    try:
        return build_input_key(command, sketch)
    except Exception as exc:
        emit('Не удалось проверить кэш повторной сборки: %s\n' % exc)
        return None


def spawn_upload_process(arguments, password=None, **popen_options):
    """Spawn an upload command, sending an optional OTA password only via stdin."""
    if not password:
        return spawn_owned_process(arguments, popen_factory=subprocess.Popen, **popen_options)
    payload = password.encode('utf-8')
    if len(payload) > MAX_OTA_PASSWORD_BYTES or any(char in password for char in ('\0', '\r', '\n')):
        raise ValueError('Пароль OTA не прошёл проверку безопасного канала.')
    popen_options['stdin'] = subprocess.PIPE
    popen_options['text'] = True
    popen_options['encoding'] = 'utf-8'
    process = spawn_owned_process(arguments, popen_factory=subprocess.Popen, **popen_options)
    try:
        process.stdin.write(password)
        process.stdin.flush()
        process.stdin.close()
        return process
    except Exception:
        try:
            if process.stdin and not process.stdin.closed:
                process.stdin.close()
        except Exception:
            pass
        try:
            terminate_owned_tree(process)
        except Exception:
            pass
        close_owned_tree(process)
        try:
            process.wait(timeout=2)
        except Exception:
            pass
        raise RuntimeError('Не удалось безопасно передать пароль OTA дочернему процессу.')


def _mask_non_code(text):
    """Hide comments and literals before checking source while preserving line numbers."""
    return NON_CODE.sub(lambda match: ''.join('\n' if char == '\n' else '\r' if char == '\r' else ' '
                                              for char in match.group(0)), text)


def find_empty_setvalue_calls(sketch):
    """Return empty OLED setValue calls in top-level .ino files of the selected sketch."""
    root = Path(sketch)
    if root.is_file():
        sources = [root] if root.suffix.casefold() == '.ino' else []
    else:
        sources = sorted((path for path in root.iterdir()
                          if path.is_file() and path.suffix.casefold() == '.ino'),
                         key=lambda path: str(path).casefold())
    findings = []
    for source in sources:
        text = source.read_text(encoding='utf-8-sig', errors='replace')
        code = _mask_non_code(text)
        for match in EMPTY_OLED_SETVALUE_CALL.finditer(code):
            findings.append({'path': str(source), 'line': code.count('\n', 0, match.start()) + 1})
    return findings, len(sources)


def select_network_build_properties(project, fqbn, library_roots=()):
    """Infer only explicit FLProg network features; ambiguous inputs keep defaults."""
    result = {'profile': None, 'ota': None}
    try:
        base, _options = split_fqbn(fqbn)
        package, architecture, _board = base.split(':', 2)
    except (AttributeError, ValueError):
        return result
    if architecture not in ('esp32', 'esp8266') or package != architecture:
        return result
    root = Path(project)
    if root.is_file():
        root = root.parent
    if not root.is_dir():
        return result
    try:
        sources = []
        total_bytes = 0
        scan_roots = [(root, True)] + [(Path(value).resolve(), False) for value in library_roots]
        seen_roots = set()
        seen_sources = set()
        for scan_root, project_root in scan_roots:
            scan_root = scan_root.resolve()
            root_key = os.path.normcase(str(scan_root))
            if root_key in seen_roots:
                continue
            seen_roots.add(root_key)
            if not scan_root.is_dir() or scan_root.is_symlink() or getattr(scan_root.lstat(), 'st_file_attributes', 0) & 0x400:
                return result
            for parent, directories, names in os.walk(str(scan_root), followlinks=False):
                parent_path = Path(parent)
                kept = []
                for name in directories:
                    child = parent_path / name
                    if project_root and name.casefold() in ('libraries', 'build', '.git', '__pycache__'):
                        continue
                    if child.is_symlink() or getattr(child.lstat(), 'st_file_attributes', 0) & 0x400:
                        continue
                    kept.append(name)
                directories[:] = kept
                for name in names:
                    path = parent_path / name
                    if path.suffix.casefold() not in ('.h', '.hpp', '.cpp', '.cc', '.ino'):
                        continue
                    if path.is_symlink() or getattr(path.lstat(), 'st_file_attributes', 0) & 0x400:
                        continue
                    path_key = os.path.normcase(str(path.resolve()))
                    if path_key in seen_sources:
                        continue
                    seen_sources.add(path_key)
                    total_bytes += path.stat().st_size
                    if len(sources) >= 256 or total_bytes > 8 * 1024 * 1024:
                        return result
                    sources.append(path)
        code = '\n'.join(_mask_non_code(path.read_text(encoding='utf-8-sig', errors='replace')) for path in sources)
    except OSError:
        return result
    has_wifi = NETWORK_WIFI_TYPE.search(code) is not None
    has_wired = NETWORK_WIRED_TYPE.search(code) is not None
    has_ambiguous = NETWORK_AMBIGUOUS_TYPE.search(code) is not None
    has_ota = NETWORK_OTA_TOKEN.search(code) is not None
    if has_wifi or has_wired or has_ambiguous:
        result['profile'] = 1 if has_wifi and not has_wired and not has_ambiguous else 0
        result['ota'] = 1 if has_ota else 0
    elif has_ota:
        result['ota'] = 1
    return result


def _network_extra_flags_are_empty(config, fqbn):
    try:
        base, _options = split_fqbn(fqbn)
        vendor, architecture, _board = base.split(':', 2)
        service = BoardService('', config, Path(config).parent / 'unused-logs')
        platform = service._installed_platform(vendor, architecture)
        if not platform:
            return False
        folder = platform['folder']
        for path in (folder / 'platform.txt', folder / 'platform.local.txt', folder / 'boards.txt', folder / 'boards.local.txt'):
            if not path.is_file():
                continue
            for line in path.read_text(encoding='utf-8-sig', errors='replace').splitlines():
                stripped = line.strip()
                match = NETWORK_EXTRA_FLAGS_PROPERTY.search(stripped) if stripped and not stripped.startswith('#') else None
                if match and match.group(1).split('#', 1)[0].strip():
                    return False
        return True
    except (KeyError, OSError, TypeError, ValueError):
        return False


def add_network_build_properties(command, network):
    """Insert inferred flags before the final sketch path, keeping it last."""
    defines = []
    if network.get('profile') is not None:
        defines.append('-DFLPROG_NETWORK_BUILD_PROFILE=%d' % network['profile'])
    if network.get('ota') is not None:
        defines.append('-DFLPROG_NETWORK_COMPILE_OTA=%d' % network['ota'])
    if defines:
        command[-1:-1] = ['--build-property', 'compiler.cpp.extra_flags=' + ' '.join(defines)]
    return command


def _prepare_rp2040_link(actual, fqbn, app_root, emit):
    base, _options = split_fqbn(fqbn)
    if base.split(':')[1].casefold() != 'rp2040':
        return actual
    from rp2040_link import prepare_rp2040_link
    actual, link_note = prepare_rp2040_link(actual, app_root)
    if link_note:
        emit(str(link_note).rstrip('\r\n') + '\n')
    return actual


def diagnostic(line):
    match = DIAGNOSTIC.match(ANSI.sub("", line).strip())
    if not match:
        return None
    path, row, col, level, message = match.groups()
    return {"path": path, "line": int(row), "column": int(col or 1),
            "level": level, "message": message}


def format_failure_diagnostic(result):
    """Build a concise, evidence-based failure note for the output and history."""
    stage = result.get('failed_stage') or 'Операция'
    lines = ['Диагностика сбоя: этап — %s.' % stage]
    reason = result.get('failure_reason')
    if reason:
        lines.append('Причина: %s' % reason)
    else:
        exit_code = result.get('compiler_exit_code')
        if exit_code is not None:
            lines.append('Компилятор завершился с кодом %s.' % exit_code)
            compiler_errors = result.get('compiler_errors') or []
            if compiler_errors:
                lines.append('Сообщения компилятора:')
                lines.extend('  ' + item for item in compiler_errors[-5:])
            else:
                lines.append('Явная строка с причиной в выводе не распознана; проверьте полный журнал.')
        else:
            lines.append('Операция завершилась ошибкой; конкретная причина не была получена.')
    if result.get('log'):
        lines.append('Полный журнал: %s' % result['log'])
    return '\n'.join(lines) + '\n'


def _memory_classification(text):
    """Classify a named linker region conservatively as flash, RAM or unknown."""
    value = text.casefold()
    if re.search(r"\b(?:ram|dram|iram|sram)\w*\b|data\s+section|секц(?:ия|ии)\s+данных|памят(?:ь|и)\s+данных|озу|оперативн", value):
        return 'ram'
    if re.search(r"\b(?:flash|irom|rom)\w*\b|text\s+section\s+exceeds\s+available\s+space\s+in\s+board|приложение\s+не\s+помещается\s+во\s+flash", value):
        return 'flash'
    return 'unknown'


def _compiler_memory_overflow(lines):
    """Return a classified linker overflow or per-line sketch-size overflow."""
    overflow_re = re.compile(r"overflowed\s+by\s+([\d, ]+)\s*(?:bytes|байт)|превыш(?:ение|ает)[^\d]{0,30}([\d, ]+)\s*(?:bytes|байт)", re.I)
    region_re = re.compile(r"region\s+['\"]([^'\"]+)['\"]", re.I)
    for line in lines:
        match = overflow_re.search(line)
        if not match:
            continue
        amount_text = next((value for value in match.groups() if value), '')
        amount = int(re.sub(r'\D', '', amount_text) or '0')
        region = region_re.search(line)
        classification = _memory_classification(region.group(1) if region else line)
        return {'kind': classification, 'bytes': amount}

    sketch_patterns = (
        re.compile(r"Sketch uses\s+([\d, ]+)\s*bytes.*?Maximum is\s+([\d, ]+)\s*bytes", re.I),
        re.compile(r"Скетч использует\s+([\d, ]+)\s*байт.*?(?:максимум(?:ум)?|всего доступно|доступно)\s+([\d, ]+)\s*байт", re.I),
        re.compile(r"Использовано\s+([\d, ]+)\s*байт.*?Всего доступно\s+([\d, ]+)\s*байт", re.I),
    )
    for line in lines:
        for pattern in sketch_patterns:
            match = pattern.search(line)
            if match and _memory_classification(line) != 'ram':
                used, limit = (int(re.sub(r'\D', '', value) or '0') for value in match.groups())
                if used > limit:
                    return {'kind': 'flash', 'bytes': used - limit, 'used': used, 'limit': limit}
    return None


def _compiler_failure_note(lines, fallback=''):
    """Add a localized hint for common CLI failures while retaining raw evidence."""
    text = '\n'.join(lines)
    lower = text.casefold()
    if ('cannot open linker script file' in lower and 'memmap_default.ld' in lower and
            'invalid argument' in lower):
        main_error = next((line for line in lines
                           if 'cannot open linker script file' in line.casefold() and
                           'memmap_default.ld' in line.casefold() and
                           'invalid argument' in line.casefold()), '')
        return ('Компоновщик не смог открыть memmap_default.ld. Проверьте наличие файла и пути к кэшу '
                'и пакету плат. Одна из возможных причин — символы, которые не поддерживает компоновщик.\n%s'
                % main_error)
    memory = _compiler_memory_overflow(lines)
    if memory and memory['kind'] == 'flash':
        if memory.get('used') is not None and memory.get('limit') is not None:
            return 'Приложение превышает доступную Flash на %s байт. Всего доступно %s байт; проверьте разметку Flash.\n%s' % (memory['bytes'], memory['limit'], fallback or text)
        return 'Переполнение памяти Flash: превышение на %s байт. Проверьте разметку Flash и размер приложения.\n%s' % (memory['bytes'], fallback or text)
    if memory and memory['kind'] == 'ram':
        return 'Переполнение памяти RAM: превышение на %s байт. Проверьте использование оперативной памяти.\n%s' % (memory['bytes'], fallback or text)
    if memory:
        return 'Переполнение неизвестной области памяти на %s байт. Проверьте сообщения компилятора и полный журнал.\n%s' % (memory['bytes'], fallback or text)
    if _memory_classification(lower) == 'ram':
        return 'Недостаточно оперативной памяти RAM. Проверьте потребление SRAM и секции данных.\n%s' % (fallback or text)
    if ('text section exceeds available space in board' in lower or
            'превышен размер приложения' in lower):
        return 'Приложение не помещается во Flash платы. Проверьте разметку Flash и сообщения компилятора.\n%s' % (fallback or text)
    if 'недостаточно места' in lower:
        return 'Недостаточно места в области памяти. Проверьте тип области в сообщениях компилятора и полный журнал.\n%s' % (fallback or text)
    if ('platform not found' in lower or re.search(r"platform .{0,80}not found", lower) or
            'no installed platforms' in lower or 'missing core' in lower or 'платформа не найдена' in lower or
            'ядро не установлено' in lower or 'не найден пакет платы' in lower):
        return 'Не найдено установленное ядро для выбранной платы. Установите ядро или выберите другую плату.\n%s' % (fallback or text)
    return fallback


def _export_file_size(path):
    return Path(path).stat().st_size


class BuildService:
    @staticmethod
    def _spawn_upload_process(arguments, password=None, **popen_options):
        return spawn_upload_process(arguments, password=password, **popen_options)

    def __init__(self, events, log_dir):
        self.events = events
        self.log_dir = Path(log_dir).resolve()
        package_root = Path(__file__).resolve().parents[2]
        try:
            self.log_dir.relative_to(package_root)
            self.log_dir = app_data_root(package_root) / 'logs/studio'
        except ValueError:
            pass
        self.thread = None
        self._state_lock = threading.Lock()
        self._cancel_event = None
        self._stage = 'idle'
        self._process = None
        self._done_sent = False

    @property
    def running(self):
        with self._state_lock:
            return self._stage not in ('idle', 'finished')

    @property
    def stage(self):
        with self._state_lock:
            return self._stage

    @property
    def can_cancel(self):
        with self._state_lock:
            return self._stage in ('preparing', 'cache_wait', 'compiling') and self._cancel_event is not None and not self._cancel_event.is_set()

    def cancel(self):
        # Never wait on a worker-held lock from the Tk thread.
        if not self._state_lock.acquire(False):
            return False
        try:
            if (self._stage not in ('preparing', 'cache_wait', 'compiling') or self._cancel_event is None or
                    self._cancel_event.is_set()):
                return False
            self._cancel_event.set()
            self._stage = 'cancelling'
            # Publish under the same short lock to preserve ordering with stage changes.
            self.events.put(('cancellable', False))
            self.events.put(('stage', 'Отмена…'))
        finally:
            self._state_lock.release()
        return True

    def _set_stage(self, stage, label=None):
        with self._state_lock:
            if (stage in ('preparing', 'cache_wait', 'compiling') and self._cancel_event is not None and
                    self._cancel_event.is_set()):
                # A cancellation accepted first owns the state transition. Never
                # restore an active stage or publish a later cancellable=True.
                raise BuildCancelled('Сборка отменена пользователем.')
            changed = self._stage != stage
            if self._stage != stage:
                self._stage = stage
            if changed:
                self.events.put(('cancellable', stage in ('preparing', 'cache_wait', 'compiling')))
            if label is not None:
                self.events.put(('stage', label))

    def _check_cancelled(self):
        if self._cancel_event is not None and self._cancel_event.is_set():
            raise BuildCancelled('Сборка отменена пользователем.')

    def _enter_finalizing(self):
        with self._state_lock:
            if self._cancel_event is not None and self._cancel_event.is_set():
                raise BuildCancelled('Сборка отменена перед завершением.')
            self._stage = 'finalizing'
        self.events.put(('cancellable', False))
        self.events.put(('stage', 'Завершение…'))

    def start(self, cli, config, fqbn, jobs, project, kind, libraries=None, warnings=None, verbose=False, cache_root=None, upload=None,
              memory_policy=None, firmware_package=None, esp32_core_version=None):
        with self._state_lock:
            if self._stage not in ('idle', 'finished'):
                return False
        if firmware_package is not None and kind != 'upload':
            raise ValueError('Готовый пакет можно использовать только для явной загрузки.')
        if project is None and not firmware_package:
            raise ValueError('Для операции выберите проект или проверенный пакет прошивки.')
        if kind == 'uf2' and split_fqbn(fqbn)[0].split(':')[1] != 'rp2040':
            raise ValueError('Режим загрузки UF2 доступен только для семейства RP2040.')
        core_version = normalize_esp32_core_version(esp32_core_version) if fqbn.startswith('esp32:esp32:') else None
        command = [str(cli), "compile", "--config-file", str(config), "--fqbn", fqbn,
                   "--jobs", str(jobs)]
        if warnings in ('none', 'default', 'more', 'all'):
            command.extend(['--warnings', warnings])
        if verbose:
            command.append('--verbose')
        library_arguments, _project_libraries = compile_library_arguments(project, libraries)
        command.extend(library_arguments)
        command.append(str(project if project is not None else firmware_package))
        target = upload_target(upload) if kind == 'upload' else None
        if upload is not None and kind != 'upload':
            raise ValueError('Прошивка требует отдельной команды пользователя.')
        if kind == 'export' and upload is not None:
            raise ValueError('Экспорт файлов прошивки не принимает параметры загрузки.')
        if target:
            arch = split_fqbn(fqbn)[0].split(':')[1]
            if target['protocol'].startswith('stm32_') and arch != 'stm32':
                raise ValueError('Для выбранного способа прошивки нужна плата STM32.')
            if target['protocol'] == 'network' and arch not in ('esp32', 'esp8266'):
                raise ValueError('OTA в этой версии поддерживается для ESP32 и ESP8266.')
        cancel_event = threading.Event()
        with self._state_lock:
            # The state lock also closes the start/cancel race.
            if self._stage not in ('idle', 'finished'):
                return False
            self._cancel_event = cancel_event
            self._stage = 'preparing'
            self._process = None
            self._done_sent = False
            self.events.put(('cancellable', True))
            self.events.put(('stage', 'Подготовка сборки…'))
        self.thread = threading.Thread(target=self._run,
            args=(command, Path(project) if project is not None else None, kind, cache_root, target,
                  memory_policy, Path(firmware_package) if firmware_package is not None else None, cancel_event,
                  core_version), daemon=True)
        self.thread.start()
        return True

    def _run(self, command, project, kind, cache_root=None, target=None, memory_policy=None, firmware_package=None, cancel_event=None,
             esp32_core_version=None):
        if cancel_event is None:
            cancel_event = threading.Event()
        self._cancel_event = cancel_event
        started = time.perf_counter()
        stamp = time.strftime("%Y%m%d-%H%M%S")
        result = {"kind": kind, "project": str(project) if project is not None else "", "code": -1,
                  "time": stamp, "seconds": 0.0, "log": "", "cancelled": False,
                  "failed_stage": "Подготовка", "failure_reason": "", "compiler_exit_code": None,
                  "compiler_errors": [], "source_diagnostics": {"stage": "Диагностика исходника",
                  "status": "не выполнялась"}, "stage_seconds": {}, "compile_seconds": None,
                  "upload_seconds": None}
        planned = {'preparation'}
        if cache_root and firmware_package is None:
            planned.update(('cache_wait', 'synchronization'))
        if firmware_package is None:
            planned.update(('source_diagnostics', 'compile'))
        if target or kind in ('export', 'uf2'):
            planned.add('validation')
        if target:
            planned.add('upload')
        if kind in ('export', 'uf2'):
            planned.add('export')
        progress = BuildProgress(self.events, planned)
        progress.begin('preparation')
        if target:
            result['upload'] = public_target(target)
        result['fqbn'] = command[command.index('--fqbn') + 1]
        requested_jobs = None
        if '--jobs' in command:
            try:
                requested_jobs = int(command[command.index('--jobs') + 1])
            except (TypeError, ValueError, IndexError):
                requested_jobs = None
        result['requested_jobs'] = requested_jobs
        result['jobs'] = requested_jobs
        result['compile_attempts'] = 0
        result['job_attempts'] = []
        activity_lock = None
        activity_entered = False
        try:
            if esp32_core_version is not None:
                if firmware_package is not None:
                    manifest = json.loads((Path(firmware_package) / 'flp2-export.json').read_text(encoding='utf-8-sig'))
                    esp32_core_version = normalize_esp32_core_version(manifest.get('esp32_core_version'))
                config_index = command.index('--config-file') + 1
                status = esp32_core_status(command[config_index], esp32_core_version,
                                           fqbn=result['fqbn'], cli=command[0])
                if not status['available']:
                    raise ValueError(status['reason'])
                result['effective_fqbn'] = status['effective_fqbn']
                result['esp32_option_notes'] = status['option_notes']
                command[command.index('--fqbn') + 1] = result['effective_fqbn']
                command[config_index] = str(esp32_core_config(command[config_index], esp32_core_version,
                    cli=command[0], fqbn=result['effective_fqbn']))
                result['esp32_core_version'] = esp32_core_version
            config_value = command[command.index('--config-file') + 1]
            profile_key = {'configuration': os.path.normcase(os.path.abspath(config_value)),
                           'fqbn': result['fqbn'],
                           'properties': [command[index + 1] for index, value in enumerate(command[:-1])
                                          if value == '--build-property']}
            activity_lock = BuildActivityLock(self.log_dir.parent.parent / 'build', profile_key, cancel_event)
            activity_lock.__enter__()
            activity_entered = True
            stage_started = time.perf_counter()
            configure_temporary_directory()
            self.log_dir.mkdir(parents=True, exist_ok=True)
            self._check_cancelled()
            log = self.log_dir / (stamp + "-" + uuid.uuid4().hex[:6] + "-" + kind + ".log")
            result["log"] = str(log)
            with log.open("w", encoding="utf-8") as stream:
                def emit(line):
                    line = redact_upload_text(line, target)
                    stream.write(line)
                    stream.flush()
                    self.events.put(('output', line))
                for index, value in enumerate(command[:-1]):
                    if value == '--library':
                        emit('Локальная библиотека проекта (--library): %s\n' % command[index + 1])
                config = command[command.index('--config-file') + 1]
                fqbn = command[command.index('--fqbn') + 1]
                if project is not None and firmware_package is None:
                    library_roots = [command[index + 1] for index, value in enumerate(command[:-1])
                                     if value in ('--library', '--libraries') and index + 1 < len(command)]
                    network = select_network_build_properties(project, fqbn, library_roots)
                    if (network['profile'] is not None or network['ota'] is not None) and _network_extra_flags_are_empty(config, fqbn):
                        add_network_build_properties(command, network)
                if firmware_package is None:
                    command = prepare_core_cache_config(command)
                    config = command[command.index('--config-file') + 1]
                app_root = self.log_dir.parent.parent.resolve()
                profile = None
                if target or kind in ('export', 'uf2'):
                    profile = resolve_profile(command[0], config, fqbn, str(project) if project is not None else None)
                    result['memory'] = memory_plan(profile, memory_policy)
                    if target and not profile['memory']['application'].get('geometry_known'):
                        raise ValueError('Не подтверждена геометрия приложения; загрузка заблокирована до I/O.')
                if cache_root:
                    candidate = Path(cache_root).resolve()
                    try:
                        candidate.relative_to(Path(__file__).resolve().parents[2])
                        cache_root = app_root / 'build/shared-inputs'
                    except ValueError:
                        pass
                for note in result.get('esp32_option_notes', []):
                    emit('Параметр ESP32: %s.\n' % note)
                result['stage_seconds']['preparation'] = round(time.perf_counter() - stage_started, 3)
                progress.finish()
                if cache_root and firmware_package is None:
                    wait_started = time.perf_counter()
                    self._set_stage('cache_wait', 'Ожидание кэша сборки…')
                    progress.begin('cache_wait')
                else:
                    wait_started = None
                context = SharedBuildWorkspace(cache_root, build_identity(command), emit, cancel_event) if cache_root and firmware_package is None else nullcontext(None)
                port_lock = UploadPortLock(self.log_dir.parent / 'upload-locks', target) if target else nullcontext()
                with port_lock, context as workspace, ExitStack() as artifacts_context:
                    if wait_started is not None:
                        result['stage_seconds']['cache_wait'] = round(time.perf_counter() - wait_started, 3)
                        progress.finish()
                    self._check_cancelled()
                    actual = list(command)
                    if workspace:
                        sync_started = time.perf_counter()
                        progress.begin('synchronization')
                        cache = workspace.sync(project)
                        progress.finish()
                        result['stage_seconds']['synchronization'] = round(time.perf_counter() - sync_started, 3)
                        result['cache'] = cache
                        remap_project_library_arguments(actual, project, workspace.sketch)
                        actual[actual.index(str(project))] = str(workspace.sketch)
                        emit('Кэш передачи: изменено файлов — %d, без изменений — %d, удалено — %d.\n' %
                             (cache['changed'], cache['unchanged'], cache['removed']))
                    sketch = workspace.sketch if workspace else project
                    upload_sketch = sketch
                    if firmware_package is None:
                        self._check_cancelled()
                        progress.begin('source_diagnostics')
                        result['failed_stage'] = 'Проверка исходника'
                        result['source_diagnostics'] = {
                            'stage': 'Проверка исходника', 'status': 'выполняется',
                            'sketch': workspace.display_line(str(sketch)) if workspace else str(sketch)}
                        emit('Проверка исходника: пустые вызовы .setValue() в скетче %s.\n' % sketch)
                        empty_calls, scanned_files = find_empty_setvalue_calls(sketch)
                        result['source_diagnostics']['scanned_files'] = scanned_files
                        if empty_calls:
                            result['source_diagnostics']['status'] = 'ошибка'
                            displayed_calls = []
                            for item in empty_calls:
                                display_path = workspace.display_line(item['path']) if workspace else item['path']
                                error_line = ('%s:%d:1: error: Пустой вызов .setValue(); исправьте источник или '
                                              'подключение значения в FLProg.' % (display_path, item['line']))
                                if workspace:
                                    error_line = workspace.display_line(error_line)
                                emit(error_line + '\n')
                                displayed_calls.append({'path': display_path, 'line': item['line']})
                            result['source_diagnostics']['issues'] = displayed_calls
                            locations = '\n'.join('  %s:%d' % (item['path'], item['line'])
                                                   for item in displayed_calls)
                            reason = ('Обнаружен пустой вызов .setValue():\n%s\n'
                                      'Исправьте источник или подключение значения в FLProg и сформируйте скетч заново. '
                                      'Автоматическая подстановка выражения не выполнялась.' % locations)
                            result['failure_reason'] = reason
                            emit(reason + '\n')
                            raise ValueError(reason)
                        result['source_diagnostics']['status'] = 'успешно'
                        progress.finish()
                        emit('Проверка исходника: пустых вызовов .setValue() не найдено; файлов проверено: %d.\n' %
                             scanned_files)
                    package_info = None
                    if firmware_package is not None:
                        if not target:
                            raise ValueError('Готовый пакет требует явно выбранного способа загрузки.')
                        progress.begin('validation')
                        result['failed_stage'] = 'Проверка готового пакета'
                        mode = 'network' if target['protocol'] in ('network', 'stm32_ota') else 'wired'
                        manifest_path = Path(firmware_package) / 'flp2-export.json'
                        manifest_digest_before = hashlib.sha256(manifest_path.read_bytes()).hexdigest()
                        package_info = inspect_package(firmware_package, profile, memory_policy, mode)
                        manifest_digest_after = hashlib.sha256(manifest_path.read_bytes()).hexdigest()
                        if manifest_digest_before != manifest_digest_after:
                            raise ValueError('Manifest изменился во время проверки пакета.')
                        initial_manifest = package_info['manifest']
                        initial_file_signatures = sorted((Path(item['path']).relative_to(Path(firmware_package).resolve()).as_posix(),
                            item['size'], item['sha256']) for item in package_info['files'])
                        if package_info['manifest'].get('source_project'):
                            result['project'] = package_info['manifest']['source_project']
                        ready_root = app_root / 'build/ready-upload-artifacts'
                        build_root = app_root / 'build'
                        build_root.mkdir(parents=True, exist_ok=True)
                        if build_root.is_symlink() or getattr(build_root.lstat(), 'st_file_attributes', 0) & 0x400:
                            raise ValueError('Каталог временных файлов приложения не должен быть ссылкой.')
                        ready_root.mkdir(parents=True, exist_ok=True)
                        if ready_root.is_symlink() or getattr(ready_root.lstat(), 'st_file_attributes', 0) & 0x400:
                            raise ValueError('Папка временной копии прошивки не должна быть ссылкой.')
                        if ready_root.resolve().parent != build_root.resolve():
                            raise ValueError('Папка временной копии выходит за пределы приложения.')
                        wrapper = Path(artifacts_context.enter_context(
                            tempfile.TemporaryDirectory(prefix='package-', dir=str(ready_root))))
                        if wrapper.resolve().parent != ready_root.resolve():
                            raise ValueError('Папка временной копии создана вне каталога staging.')
                        artifacts = wrapper / 'payload'
                        artifacts.mkdir()
                        source_root = Path(firmware_package).resolve()
                        source_files = [(Path(item['path']).relative_to(source_root), Path(item['path']))
                                        for item in package_info['files']]
                        source_files.append((Path('flp2-export.json'), source_root / 'flp2-export.json'))
                        for relative, source in source_files:
                            destination = artifacts / relative
                            destination.parent.mkdir(parents=True, exist_ok=True)
                            shutil.copyfile(str(source), str(destination))
                        package_info = inspect_package(artifacts, profile, memory_policy, mode)
                        copied_signatures = sorted((Path(item['path']).relative_to(artifacts.resolve()).as_posix(),
                            item['size'], item['sha256']) for item in package_info['files'])
                        copied_manifest_digest = hashlib.sha256((artifacts / 'flp2-export.json').read_bytes()).hexdigest()
                        if (copied_signatures != initial_file_signatures or
                                package_info['manifest'] != initial_manifest or
                                copied_manifest_digest != manifest_digest_before):
                            raise ValueError('Пакет изменился при создании проверенной временной копии.')
                        artifact_name = Path(package_info['application']['path']).name
                        suffix = next((ending for ending in ('.ino.bin', '.ino.hex', '.ino.uf2')
                                       if artifact_name.casefold().endswith(ending)), None)
                        sketch_name = artifact_name[:-len(suffix)] if suffix else Path(artifact_name).stem
                        upload_sketch = wrapper / 'sketch' / sketch_name
                        upload_sketch.mkdir(parents=True)
                        (upload_sketch / (sketch_name + '.ino')).write_text('// verified package\n', encoding='utf-8')
                        emit('Проверенный пакет скопирован во временный каталог; повторная проверка завершена. Компиляция пропущена.\n')
                        progress.finish()
                    elif target:
                        artifact_root = (self.log_dir.parent.parent / 'build/upload-artifacts').resolve()
                        artifact_root.mkdir(parents=True, exist_ok=True)
                        artifacts = Path(artifacts_context.enter_context(tempfile.TemporaryDirectory(prefix='upload-', dir=str(artifact_root))))
                        if artifacts.resolve().parent != artifact_root:
                            raise ValueError('Некорректный путь временных файлов прошивки.')
                        # Export only this successful build, retaining CLI's default cache.
                        # Password, speed and destination are never compile properties.
                        actual.extend(['--output-dir', str(artifacts)])
                    elif kind in ('export', 'uf2'):
                        app_root = self.log_dir.parent.parent.resolve()
                        staging_root = create_staging(app_root)
                        wrapper = Path(artifacts_context.enter_context(
                            tempfile.TemporaryDirectory(prefix='export-', dir=str(staging_root))))
                        if wrapper.resolve().parent != staging_root.resolve():
                            raise ValueError('Некорректный путь временных файлов экспорта.')
                        artifacts = wrapper / 'payload'
                        artifacts.mkdir()
                        actual.extend(['--output-dir', str(artifacts)])
                    # Key the synchronized inputs used by the compiler. Output paths
                    # and scheduling do not identify the compiled firmware.
                    cache_command = list(actual)
                    if '--output-dir' in cache_command:
                        index = cache_command.index('--output-dir')
                        del cache_command[index:index + 2]
                    exact_cache = None
                    cache_hit = False
                    size_lines = []
                    # Only ESP32 outputs have been verified for reuse. Other
                    # platforms may rewrite compiler properties after this point.
                    if workspace and firmware_package is None and fqbn.casefold().startswith('esp32:esp32:'):
                        key = _optional_build_input_key(cache_command, sketch, emit)
                        if key:
                            exact_cache = ExactBuildCache(app_root / 'build/exact-artifacts', key)
                            if not target and kind not in ('export', 'uf2'):
                                artifacts = Path(artifacts_context.enter_context(
                                    tempfile.TemporaryDirectory(prefix='build-artifacts-')))
                                actual.extend(['--output-dir', str(artifacts)])
                            cache_hit = exact_cache.restore(artifacts)
                            if cache_hit:
                                if _optional_build_input_key(cache_command, sketch, emit) != key:
                                    raise ValueError('Входные данные изменились при чтении кэша; повторите сборку.')
                                result['exact_build_cache_hit'] = True
                                emit('Повторная сборка: использованы проверенные файлы для неизменных входных данных.\n')
                                if not exact_cache.size_report:
                                    exact_cache.size_report = recover_esp32_size_report(cache_command, artifacts)
                                    if exact_cache.size_report:
                                        exact_cache.add_size_report(exact_cache.size_report)
                                if exact_cache.size_report:
                                    for line in exact_cache.size_report:
                                        emit(line + '\n')
                                else:
                                    emit('Статистика Flash/RAM отсутствует в сохранённой сборке.\n')
                                result['size_report'] = exact_cache.size_report
                                result['size_report_available'] = bool(exact_cache.size_report)
                    def run_step(arguments, password=None):
                        self._check_cancelled()
                        if cache_hit and len(arguments) > 1 and arguments[1] == 'compile':
                            return 0
                        is_compile = len(arguments) > 1 and arguments[1] == 'compile'
                        emit(subprocess.list2cmdline(arguments) + '\n\n')
                        if len(arguments) > 1 and arguments[1] == 'compile':
                            result['compile_attempts'] += 1
                            result['job_attempts'].append(result['jobs'])
                        process = self._spawn_upload_process(arguments, password=password, stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, text=True, encoding='utf-8', errors='replace',
                                creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
                        reader = None
                        try:
                            with self._state_lock:
                                self._process = process
                            lines = queue.Queue()
                            def read_output():
                                try:
                                    for raw_line in process.stdout:
                                        lines.put(raw_line)
                                finally:
                                    lines.put(None)
                            reader = threading.Thread(target=read_output, daemon=True)
                            reader.start()
                            stream_closed = False
                            while True:
                                if cancel_event.is_set():
                                    self._terminate_owned_tree(process)
                                    raise BuildCancelled('Сборка отменена пользователем.')
                                try:
                                    raw = lines.get(timeout=0.05)
                                except queue.Empty:
                                    raw = ''
                                if raw is None:
                                    stream_closed = True
                                elif raw:
                                    line = redact_upload_text(ANSI.sub('', raw), target)
                                    stream.write(line)
                                    stream.flush()
                                    self.events.put(('output', workspace.display_line(line) if workspace else line))
                                    lowered = line.casefold()
                                    if is_compile:
                                        summary_line = size_report_line(line)
                                        if summary_line:
                                            size_lines.append(summary_line)
                                    if is_compile and (': error:' in lowered or ': fatal error:' in lowered or
                                            line.lstrip().casefold().startswith(('error:', 'fatal error:', 'ошибка:', 'фатальная ошибка:')) or
                                            'text section exceeds available space in board' in lowered or
                                            'overflowed by' in lowered or 'ядро не установлено' in lowered or
                                            'sketch uses' in lowered or 'скетч использует' in lowered or
                                            'всего доступно' in lowered or 'no platform' in lowered or
                                            'platform not found' in lowered or
                                            (('превышение' in lowered or 'превышает' in lowered) and 'байт' in lowered) or
                                            'data section' in lowered or 'sram' in lowered or 'dram' in lowered or
                                            'iram' in lowered or 'область памяти' in lowered or 'озу' in lowered):
                                        result['compiler_errors'].append((workspace.display_line(line) if workspace else line).strip())
                                    if is_compile and is_host_oom(line) and line.strip() not in result['compiler_errors']:
                                        result['compiler_errors'].append(line.strip())
                                    elif (is_compile and 'cannot open linker script file' in lowered and
                                          'memmap_default.ld' in lowered and 'invalid argument' in lowered):
                                        result['compiler_errors'].append(line.strip())
                                if stream_closed:
                                    poll = getattr(process, 'poll', None)
                                    if poll is None or poll() is not None:
                                        return process.wait()
                        finally:
                            try:
                                if process.poll() is None:
                                    self._terminate_owned_tree(process)
                            except Exception:
                                pass
                            close_owned_tree(process)
                            try:
                                process.wait()
                            except Exception:
                                pass
                            if reader is not None:
                                reader.join(2)
                            try:
                                process.stdout.close()
                            except Exception:
                                pass
                            with self._state_lock:
                                if self._process is process:
                                    self._process = None
                    compile_started = time.perf_counter()
                    if firmware_package is not None:
                        result['code'] = 0
                        result['package_upload'] = True
                    else:
                        self._check_cancelled()
                        result['failed_stage'] = 'Компиляция'
                        self._set_stage('compiling', 'Компиляция…')
                        progress.begin('compile')
                        actual = _prepare_rp2040_link(actual, fqbn, app_root, emit)
                        auto_jobs = requested_jobs == 0
                        language = getattr(self, 'language', 'ru')
                        english = (language or 'ru').lower().split('-', 1)[0] == 'en'
                        if auto_jobs:
                            plan = plan_jobs(0)
                            result['jobs'] = plan.jobs
                            actual[actual.index('--jobs') + 1] = str(plan.jobs)
                            emit(format_jobs(plan, language=language) + '\n')
                        result['code'] = run_step(actual)
                        if result['code'] != 0 and auto_jobs and result['jobs'] > 1 and any(
                                is_host_oom(line) for line in result['compiler_errors']):
                            self._check_cancelled()
                            reduced = max(1, result['jobs'] // 2)
                            retry_plan = plan_jobs(0)
                            retry_jobs = max(1, min(reduced, retry_plan.jobs))
                            retry_actual = list(actual)
                            retry_actual[retry_actual.index('--jobs') + 1] = str(retry_jobs)
                            output_index = retry_actual.index('--output-dir') if '--output-dir' in retry_actual else None
                            if output_index is not None:
                                retry_root = Path(artifacts_context.enter_context(tempfile.TemporaryDirectory(
                                    prefix='compile-retry-', dir=str(artifacts.parent))))
                                if retry_root.resolve().parent != artifacts.parent.resolve():
                                    raise ValueError('Каталог повторной компиляции создан вне временной папки операции.')
                                artifacts = retry_root
                                retry_actual[output_index + 1] = str(retry_root)
                            result['compiler_errors'].clear()
                            size_lines.clear()
                            emit(('The computer ran out of memory. Retrying compilation with %d jobs.\n' if english else
                                  'Компьютеру не хватило памяти. Повтор компиляции · потоков %d.\n') % retry_jobs)
                            result['jobs'] = retry_jobs
                            result['code'] = run_step(retry_actual)
                        result['compiler_exit_code'] = result['code']
                        if not cache_hit:
                            result['size_report'] = _size_report(size_lines)
                            result['size_report_available'] = bool(result['size_report'])
                        result['compile_seconds'] = round(time.perf_counter() - compile_started, 3)
                        progress.finish('success' if result['code'] == 0 else 'failed')
                        result['stage_seconds']['compile'] = result['compile_seconds']
                        if result['code'] != 0:
                            result['failure_reason'] = _compiler_failure_note(
                                result['compiler_errors'], 'Компилятор вернул код %s.' % result['code'])
                            if any(is_host_oom(line) for line in result['compiler_errors']):
                                hint = (('The computer ran out of memory. Try reducing the number of build jobs.'
                                         if result['jobs'] and result['jobs'] > 1 else
                                         'The computer ran out of memory. Close other applications and try again.') if english else
                                        ('Компьютеру не хватает оперативной памяти. Попробуйте уменьшить число потоков компиляции.'
                                         if result['jobs'] and result['jobs'] > 1 else
                                         'Компьютеру не хватает оперативной памяти. Освободите память и повторите сборку.'))
                                if hint not in result['failure_reason']:
                                    result['failure_reason'] = hint + '\n' + result['failure_reason']
                                emit(hint + '\n')
                            memory = _compiler_memory_overflow(result['compiler_errors'])
                            if memory and memory['kind'] == 'flash':
                                result['flash_overage_bytes'] = memory['bytes']
                        self._check_cancelled()
                    if kind in ('export', 'uf2') or not target:
                        self._enter_finalizing()
                    if result['code'] == 0 and firmware_package is None and (target or kind in ('export', 'uf2')):
                        validation_started = time.perf_counter()
                        progress.begin('validation')
                        result['failed_stage'] = 'Проверка результата сборки'
                        mode = ('uf2' if kind == 'uf2' else
                                'network' if target and target['protocol'] in ('network', 'stm32_ota') else 'wired')
                        validated = validate_build_output(artifacts, profile, memory_policy, mode,
                                                          Path(sketch).name if sketch is not None else None)
                        result['memory'] = validated['memory']
                        result['stage_seconds']['validation'] = round(time.perf_counter() - validation_started, 3)
                        if kind == 'uf2':
                            result['uf2_family_id'] = validated['measure'].get('family_id')
                            result['uf2_absolute_block'] = bool(profile.get('uf2_absolute_block'))
                            result['uf2_application'] = validated['application']
                            uf2_outputs = [item for item in artifacts.rglob('*')
                                           if item.is_file() and item.suffix.casefold() == '.uf2']
                            if len(uf2_outputs) != 1:
                                raise ValueError('Сборка UF2 должна создать ровно один файл .uf2.')
                        if not target:
                            progress.finish()
                    if (exact_cache and not cache_hit and result['code'] == 0
                            and _optional_build_input_key(cache_command, sketch, emit) == key):
                        try:
                            exact_cache.store(artifacts, size_report=result.get('size_report'))
                        except Exception as exc:
                            emit('Не удалось сохранить кэш повторной сборки: %s\n' % exc)
                    if target and result['code'] != 0:
                        self._enter_finalizing()
                    if target:
                        if result['compile_seconds'] is not None:
                            emit('\nВремя сборки: %.2f с. Результат: %s.\n' % (result['compile_seconds'], 'УСПЕШНО' if result['code'] == 0 else 'ОШИБКА'))
                        if result['code'] == 0:
                            if not any(path.is_file() for path in artifacts.iterdir()):
                                result['code'] = -1
                                raise ValueError('Сборка не экспортировала файлы прошивки; загрузка отменена.')
                            # Filesystem replacement is restricted to opted-in C3 USB
                            # sketches. Validate against the actual compiled table first.
                            from webui_fs_upload import prepare_webui_upload
                            fs = (prepare_webui_upload(result.get('effective_fqbn', fqbn), target, sketch, profile, artifacts,
                                  command[0], config, run_step, emit)
                                  if firmware_package is None else None)
                            if fs:
                                image, manifest = fs
                                from webui_fs_upload import compiled_partition_table, validate_image
                                layout = compiled_partition_table(artifacts)
                                layout_hash = hashlib.sha256(layout.read_bytes()).digest()
                                request = {'ready': threading.Event(), 'approved': False,
                                           'offset': manifest['offset'], 'size': manifest['size']}
                                self.events.put(('webui_confirm', request))
                                while not request['ready'].wait(0.1):
                                    self._check_cancelled()
                                self._check_cancelled()
                                if not request['approved']:
                                    raise BuildCancelled('Загрузка отменена до записи LittleFS.')
                                checked_layout = compiled_partition_table(artifacts)
                                if checked_layout != layout or hashlib.sha256(checked_layout.read_bytes()).digest() != layout_hash:
                                    raise ValueError('Таблица разделов изменилась после подтверждения.')
                                checked_image, checked_manifest = validate_image(
                                    image.parent, checked_layout, artifacts)
                                if checked_image != image or checked_manifest != manifest:
                                    raise ValueError('Образ или manifest LittleFS изменился после подтверждения.')
                                emit('Замена раздела WebUI LittleFS подтверждена пользователем.\n')
                            if progress.active == 'validation':
                                progress.finish()
                            # Cancellation and upload transition share one lock. Once uploading
                            # is visible, cancel() rejects the request and the uploader runs to completion.
                            with self._state_lock:
                                if cancel_event.is_set():
                                    raise BuildCancelled('Сборка отменена перед загрузкой.')
                                self._stage = 'uploading'
                            result['failed_stage'] = 'Загрузка прошивки'
                            progress.begin('upload')
                            self.events.put(('cancellable', False))
                            self.events.put(('stage', 'Прошивка STM32…' if target['protocol'].startswith('stm32_') else 'Прошивка OTA…' if target['protocol'] == 'network' else 'Прошивка через USB/COM…'))
                            upload_started = time.perf_counter()
                            try:
                                if target['protocol'].startswith('stm32_'):
                                    from stm32_service import execute_upload
                                    result['code'] = execute_upload(command[0], command[command.index('--config-file') + 1],
                                        result.get('effective_fqbn', result['fqbn']), upload_sketch, artifacts, target, emit)
                                    if result['code'] == 0 and target['protocol'] == 'stm32_ota':
                                        result['upload_outcome'] = 'staged'
                                else:
                                    arguments = upload_command(command[0], config,
                                        result.get('effective_fqbn', result['fqbn']), upload_sketch, artifacts, target, '--verbose' in command)
                                    if fs:
                                        # ESP32 platform upload.pattern_args appends
                                        # upload.extra_flags after the application.
                                        arguments.extend(['--upload-property', 'upload.extra_flags=0x%X %s' %
                                            (manifest['offset'], subprocess.list2cmdline([str(image)]))])
                                    ota_password = (target.get('password') if target['protocol'] == 'network' else None)
                                    result['code'] = run_step(arguments, password=ota_password)
                                if result['code'] != 0:
                                    result['failure_reason'] = 'Загрузчик вернул код %s.' % result['code']
                            except Exception:
                                result['code'] = -1
                                raise
                            finally:
                                result['upload_seconds'] = round(time.perf_counter() - upload_started, 2)
                                progress.finish('success' if result['code'] == 0 else
                                                'cancelled' if cancel_event.is_set() else 'failed')
                                result['stage_seconds']['upload'] = result['upload_seconds']
                                upload_label = ('приёма OTA-образа' if target['protocol'] == 'stm32_ota' and result['code'] == 0
                                                else 'операции OTA' if target['protocol'] == 'stm32_ota'
                                                else 'прошивки')
                                emit('\nВремя %s: %.2f с. Результат: %s.\n' %
                                     (upload_label, result['upload_seconds'], 'УСПЕШНО' if result['code'] == 0 else 'ОШИБКА'))
                    elif kind in ('export', 'uf2'):
                        if result['code'] != 0:
                            result['code'] = -1
                        emit('\nВремя сборки: %.2f с. Результат: %s.\n' %
                             (result['compile_seconds'], 'УСПЕШНО' if result['code'] == 0 else 'ОШИБКА'))
                        if result['code'] == 0:
                            export_started = time.perf_counter()
                            progress.begin('export')
                            try:
                                export_dir, export_files = publish_payload(artifacts, app_root, project,
                                    result['fqbn'], stamp, result['compile_seconds'],
                                    esp32_core_version=result.get('esp32_core_version'))
                            except Exception:
                                result['code'] = -1
                                raise
                            emit('Файлы прошивки: %s\n' % export_dir)
                            for path in export_files:
                                emit('  %s — %d байт\n' % (path, _export_file_size(path)))
                            if any(Path(path).name.casefold().endswith('.merged.bin') for path in export_files):
                                emit('Файл *.merged.bin является полным образом, а не OTA-приложением.\n')
                            result['export_dir'] = export_dir
                            result['export_files'] = export_files
                            result['stage_seconds']['export'] = round(time.perf_counter() - export_started, 3)
                            if kind == 'uf2':
                                uf2_files = [path for path in export_files if Path(path).suffix.casefold() == '.uf2']
                                if len(uf2_files) != 1:
                                    result['code'] = -1
                                    raise ValueError('Экспорт UF2 должен содержать ровно один файл .uf2.')
                                result['uf2_file'] = uf2_files[0]
                            progress.finish()
        except BuildCancelled as exc:
            result['cancelled'] = True
            result['code'] = -2
            self.events.put(('output', str(exc) + '\n'))
        except Exception as exc:
            with self._state_lock:
                cancelled = bool(cancel_event is not None and cancel_event.is_set())
                if not cancelled and self._stage in ('preparing', 'cache_wait', 'compiling'):
                    self._stage = 'finalizing'
            if cancelled:
                result['cancelled'] = True
                result['code'] = -2
                self.events.put(('output', 'Сборка отменена пользователем.\n'))
            else:
                result['code'] = -1
                result['failure_reason'] = redact_upload_text(str(exc), target)
                if result['compiler_errors']:
                    result['failure_reason'] = _compiler_failure_note(result['compiler_errors'], result['failure_reason'])
            self.events.put(('cancellable', False))
            self.events.put(('stage', 'Отмена…' if cancelled else 'Завершение…'))
        finally:
            if progress.active is not None:
                progress.finish('cancelled' if result['cancelled'] else 'failed')
            if activity_entered:
                activity_lock.__exit__(None, None, None)
            result["seconds"] = round(time.perf_counter() - started, 2)
            result['total_seconds'] = result['seconds']
            result['status'] = 'cancelled' if result['cancelled'] else 'success' if result['code'] == 0 else 'failed'
            result['stage_status'] = dict(progress.status)
            result['stage_seconds'].update(progress.seconds)
            result['compile_seconds'] = progress.seconds.get('compile')
            result['upload_seconds'] = progress.seconds.get('upload')
            if result['code'] == 0:
                result.pop('failed_stage', None)
            elapsed = result["seconds"]
            duration = "%02d:%05.2f" % (int(elapsed // 60), elapsed % 60)
            timing = ('Время сборки и приёма OTA-образа' if result.get('upload_outcome') == 'staged'
                      else 'Время загрузки готового пакета' if result.get('package_upload')
                      else 'Время сборки и прошивки' if kind == 'upload' else 'Время сборки')
            outcome = 'ОТМЕНЕНО' if result['cancelled'] else 'УСПЕШНО' if result['code'] == 0 else 'ОШИБКА'
            summary = "\n%s: %s (%.2f с). Результат: %s.\n" % (timing, duration, elapsed, outcome)
            if result['code'] != 0 and not result['cancelled']:
                failure_note = format_failure_diagnostic(result)
                self.events.put(("output", failure_note))
                if result['log']:
                    try:
                        with Path(result['log']).open('a', encoding='utf-8') as stream:
                            stream.write(failure_note)
                    except OSError:
                        pass
            self.events.put(("output", summary))
            if result["log"]:
                try:
                    with Path(result["log"]).open("a", encoding="utf-8") as stream:
                        stream.write(summary)
                except OSError:
                    pass
            try:
                with (self.log_dir / "history.jsonl").open("a", encoding="utf-8") as stream:
                    stream.write(json.dumps(result, ensure_ascii=False) + "\n")
            except OSError:
                pass
            with self._state_lock:
                if not self._done_sent:
                    self._done_sent = True
                    was_cancellable = (self._stage in ('preparing', 'cache_wait', 'compiling') and
                                       self._cancel_event is not None and not self._cancel_event.is_set())
                    self._stage = 'finished'
                    self._process = None
                    if was_cancellable:
                        self.events.put(('cancellable', False))
                    self.events.put(('stage', 'Готово'))
                    self.events.put(("done", result))

    @staticmethod
    def _terminate_owned_tree(process):
        """Terminate the owned job/group, even after its parent process exited."""
        terminate_owned_tree(process)
