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
from shared_build_cache import BuildCancelled, SharedBuildWorkspace, build_identity
from port_service import upload_target, UploadPortLock, public_target, redact_upload_text, upload_command
from board_service import split_fqbn
from firmware_export import create_staging, publish_payload
from firmware_manager import resolve_profile, memory_plan, inspect_package, validate_build_output
from owned_process import spawn_owned_process, terminate_owned_tree, close_owned_tree
from local_libraries import compile_library_arguments, remap_project_library_arguments

ANSI = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
DIAGNOSTIC = re.compile(r"^(.+?):(\d+)(?::(\d+))?:\s*(fatal error|error|warning|note):\s*(.*)$")
EMPTY_OLED_SETVALUE_CALL = re.compile(
    r"\boled_fld_[A-Za-z][A-Za-z0-9]*_\d+\s*\.\s*setValue\s*\(\s*\)")
NON_CODE = re.compile(r'//[^\r\n]*|/\*.*?\*/|"(?:\\.|[^"\\])*"|\'(?:\\.|[^\'\\])*\'', re.DOTALL)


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


def _export_file_size(path):
    return Path(path).stat().st_size


class BuildService:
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
              memory_policy=None, firmware_package=None):
        with self._state_lock:
            if self._stage not in ('idle', 'finished'):
                return False
        if firmware_package is not None and kind != 'upload':
            raise ValueError('Готовый пакет можно использовать только для явной загрузки.')
        if project is None and not firmware_package:
            raise ValueError('Для операции выберите проект или проверенный пакет прошивки.')
        if kind == 'uf2' and split_fqbn(fqbn)[0].split(':')[1] != 'rp2040':
            raise ValueError('Режим загрузки UF2 доступен только для семейства RP2040.')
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
                  memory_policy, Path(firmware_package) if firmware_package is not None else None, cancel_event), daemon=True)
        self.thread.start()
        return True

    def _run(self, command, project, kind, cache_root=None, target=None, memory_policy=None, firmware_package=None, cancel_event=None):
        if cancel_event is None:
            cancel_event = threading.Event()
        self._cancel_event = cancel_event
        configure_temporary_directory()
        started = time.perf_counter()
        stamp = time.strftime("%Y%m%d-%H%M%S")
        result = {"kind": kind, "project": str(project) if project is not None else "", "code": -1,
                  "time": stamp, "seconds": 0.0, "log": "", "cancelled": False,
                  "failed_stage": "Подготовка", "failure_reason": "", "compiler_exit_code": None,
                  "compiler_errors": [], "source_diagnostics": {"stage": "Диагностика исходника",
                  "status": "не выполнялась"}}
        if target:
            result['upload'] = public_target(target)
        if target or kind in ('export', 'uf2'):
            result['fqbn'] = command[command.index('--fqbn') + 1]
        try:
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
                if cache_root and firmware_package is None:
                    self._set_stage('cache_wait', 'Ожидание кэша сборки…')
                context = SharedBuildWorkspace(cache_root, build_identity(command), emit, cancel_event) if cache_root and firmware_package is None else nullcontext(None)
                port_lock = UploadPortLock(self.log_dir.parent / 'upload-locks', target) if target else nullcontext()
                with port_lock, context as workspace, ExitStack() as artifacts_context:
                    self._check_cancelled()
                    actual = list(command)
                    if workspace:
                        cache = workspace.sync(project)
                        result['cache'] = cache
                        remap_project_library_arguments(actual, project, workspace.sketch)
                        actual[actual.index(str(project))] = str(workspace.sketch)
                        emit('Кэш передачи: изменено файлов — %d, без изменений — %d, удалено — %d.\n' %
                             (cache['changed'], cache['unchanged'], cache['removed']))
                    sketch = workspace.sketch if workspace else project
                    upload_sketch = sketch
                    if firmware_package is None:
                        self._check_cancelled()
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
                        emit('Проверка исходника: пустых вызовов .setValue() не найдено; файлов проверено: %d.\n' %
                             scanned_files)
                    package_info = None
                    if firmware_package is not None:
                        if not target:
                            raise ValueError('Готовый пакет требует явно выбранного способа загрузки.')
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
                    def run_step(arguments):
                        self._check_cancelled()
                        emit(subprocess.list2cmdline(arguments) + '\n\n')
                        process = spawn_owned_process(arguments, popen_factory=subprocess.Popen, stdout=subprocess.PIPE,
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
                                    if (': error:' in line.casefold() or ': fatal error:' in line.casefold() or
                                            line.lstrip().casefold().startswith(('error:', 'fatal error:'))):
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
                        result['compile_seconds'] = 0.0
                        result['package_upload'] = True
                    else:
                        self._check_cancelled()
                        result['failed_stage'] = 'Компиляция'
                        self._set_stage('compiling', 'Компиляция…')
                        result['code'] = run_step(actual)
                        result['compiler_exit_code'] = result['code']
                        self._check_cancelled()
                    if kind in ('export', 'uf2') or not target:
                        self._enter_finalizing()
                    if result['code'] == 0 and firmware_package is None and (target or kind in ('export', 'uf2')):
                        result['failed_stage'] = 'Проверка результата сборки'
                        mode = ('uf2' if kind == 'uf2' else
                                'network' if target and target['protocol'] in ('network', 'stm32_ota') else 'wired')
                        validated = validate_build_output(artifacts, profile, memory_policy, mode,
                                                          Path(sketch).name if sketch is not None else None)
                        result['memory'] = validated['memory']
                        if kind == 'uf2':
                            result['uf2_family_id'] = validated['measure'].get('family_id')
                            result['uf2_absolute_block'] = bool(profile.get('uf2_absolute_block'))
                            result['uf2_application'] = validated['application']
                            uf2_outputs = [item for item in artifacts.rglob('*')
                                           if item.is_file() and item.suffix.casefold() == '.uf2']
                            if len(uf2_outputs) != 1:
                                raise ValueError('Сборка UF2 должна создать ровно один файл .uf2.')
                    if target and result['code'] != 0:
                        self._enter_finalizing()
                    if target:
                        if firmware_package is None:
                            result['compile_seconds'] = round(time.perf_counter() - compile_started, 2)
                        emit('\nВремя сборки: %.2f с. Результат: %s.\n' % (result['compile_seconds'], 'УСПЕШНО' if result['code'] == 0 else 'ОШИБКА'))
                        if result['code'] == 0:
                            if not any(path.is_file() for path in artifacts.iterdir()):
                                result['code'] = -1
                                raise ValueError('Сборка не экспортировала файлы прошивки; загрузка отменена.')
                            # Cancellation and upload transition share one lock. Once uploading
                            # is visible, cancel() rejects the request and the uploader runs to completion.
                            with self._state_lock:
                                if cancel_event.is_set():
                                    raise BuildCancelled('Сборка отменена перед загрузкой.')
                                self._stage = 'uploading'
                            result['failed_stage'] = 'Загрузка прошивки'
                            self.events.put(('cancellable', False))
                            self.events.put(('stage', 'Прошивка STM32…' if target['protocol'].startswith('stm32_') else 'Прошивка OTA…' if target['protocol'] == 'network' else 'Прошивка через USB/COM…'))
                            upload_started = time.perf_counter()
                            try:
                                if target['protocol'].startswith('stm32_'):
                                    from stm32_service import execute_upload
                                    result['code'] = execute_upload(command[0], command[command.index('--config-file') + 1],
                                        result['fqbn'], upload_sketch, artifacts, target, emit)
                                    if result['code'] == 0 and target['protocol'] == 'stm32_ota':
                                        result['upload_outcome'] = 'staged'
                                else:
                                    arguments = upload_command(command[0], config,
                                        result['fqbn'], upload_sketch, artifacts, target, '--verbose' in command)
                                    result['code'] = run_step(arguments)
                            except Exception:
                                result['code'] = -1
                                raise
                            finally:
                                result['upload_seconds'] = round(time.perf_counter() - upload_started, 2)
                                upload_label = ('приёма OTA-образа' if target['protocol'] == 'stm32_ota' and result['code'] == 0
                                                else 'операции OTA' if target['protocol'] == 'stm32_ota'
                                                else 'прошивки')
                                emit('\nВремя %s: %.2f с. Результат: %s.\n' %
                                     (upload_label, result['upload_seconds'], 'УСПЕШНО' if result['code'] == 0 else 'ОШИБКА'))
                    elif kind in ('export', 'uf2'):
                        result['compile_seconds'] = round(time.perf_counter() - compile_started, 2)
                        if result['code'] != 0:
                            result['code'] = -1
                        emit('\nВремя сборки: %.2f с. Результат: %s.\n' %
                             (result['compile_seconds'], 'УСПЕШНО' if result['code'] == 0 else 'ОШИБКА'))
                        if result['code'] == 0:
                            try:
                                export_dir, export_files = publish_payload(artifacts, app_root, project,
                                    result['fqbn'], stamp, result['compile_seconds'])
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
                            if kind == 'uf2':
                                uf2_files = [path for path in export_files if Path(path).suffix.casefold() == '.uf2']
                                if len(uf2_files) != 1:
                                    result['code'] = -1
                                    raise ValueError('Экспорт UF2 должен содержать ровно один файл .uf2.')
                                result['uf2_file'] = uf2_files[0]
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
            self.events.put(('cancellable', False))
            self.events.put(('stage', 'Отмена…' if cancelled else 'Завершение…'))
        finally:
            result["seconds"] = round(time.perf_counter() - started, 2)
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
