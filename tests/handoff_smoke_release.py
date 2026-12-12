"""Run the packaged FLP2 handoff in an isolated APPDATA and close only its window."""
import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path


def _process_records():
    powershell = shutil.which('powershell.exe') or shutil.which('powershell')
    if not powershell:
        return []
    command = ("Get-CimInstance Win32_Process -Filter \"Name='pythonw.exe'\" | "
               "Select-Object ProcessId,ExecutablePath,CommandLine | ConvertTo-Json -Compress")
    completed = subprocess.run([powershell, '-NoProfile', '-NonInteractive', '-Command', command],
                               capture_output=True, text=True, encoding='utf-8', errors='replace', timeout=10)
    if completed.returncode or not completed.stdout.strip():
        return []
    try:
        value = json.loads(completed.stdout)
        return value if isinstance(value, list) else [value]
    except ValueError:
        return []


def close_owned_window(process_id, project_path, release, timeout=15):
    if os.name != 'nt':
        raise RuntimeError('This smoke check runs on Windows.')
    import ctypes
    from ctypes import wintypes
    user32 = ctypes.windll.user32
    WM_CLOSE = 0x0010
    deadline = time.monotonic() + timeout
    closed = False
    expected_exe = str((release / 'runtime' / 'pythonw.exe').resolve()).replace('/', '\\').casefold()
    expected_project = str(Path(project_path).resolve()).replace('/', '\\').casefold() if project_path else ''
    records = {int(item.get('ProcessId', 0)): item for item in _process_records()}
    while time.monotonic() < deadline:
        matches = []
        @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
        def visit(hwnd, _lparam):
            if not user32.IsWindowVisible(hwnd):
                return True
            length = user32.GetWindowTextLengthW(hwnd)
            title = ctypes.create_unicode_buffer(length + 1)
            user32.GetWindowTextW(hwnd, title, length + 1)
            pid = wintypes.DWORD()
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            record = records.get(pid.value, {})
            image = str(record.get('ExecutablePath') or '').replace('/', '\\').casefold()
            command_line = str(record.get('CommandLine') or '').replace('/', '\\').casefold()
            expected_pid = process_id is not None and pid.value == process_id
            unique_command = bool(expected_project and expected_project in command_line)
            if (image == expected_exe and 'flprog ide' in title.value.casefold() and
                    ((expected_pid and unique_command) or (process_id is None and unique_command))):
                matches.append(hwnd)
            return True
        user32.EnumWindows(visit, 0)
        for hwnd in matches:
            user32.PostMessageW(hwnd, WM_CLOSE, 0, 0)
            closed = True
        if closed and not matches:
            return True
        time.sleep(0.2)
    return False


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('release', type=Path, help='Extracted FLProgIDE release folder, read only')
    parser.add_argument('--timeout', type=int, default=90)
    args = parser.parse_args()
    release = args.release.resolve()
    start_bat = release / 'start.bat'
    pythonw = release / 'runtime' / 'pythonw.exe'
    if not start_bat.is_file() or not pythonw.is_file():
        raise SystemExit('Release must contain start.bat and runtime/pythonw.exe: ' + str(release))

    with tempfile.TemporaryDirectory(prefix='flprog-handoff-smoke-') as temporary:
        scratch = Path(temporary)
        appdata = scratch / 'AppData'
        incoming = appdata / 'flprog' / 'ide' / 'handoff'
        project_name = 'prj_%d' % (time.time_ns() % 10000000000)
        project = incoming / project_name
        project.mkdir(parents=True)
        (project / (project_name + '.ino')).write_text(
            '// Smoke test: opening only, never compiled.\nvoid setup() {}\nvoid loop() {}\n',
            encoding='utf-8')
        (project / 'preferences.txt').write_text(
            'target_package=esp32\ntarget_platform=esp32\nboard=esp32\n', encoding='utf-8')

        # The selected platform is a harmless local metadata fixture. No board or
        # Arduino CLI process is required to open the generated sketch.
        platform = appdata / 'flprog' / 'ide' / 'data' / 'packages' / 'esp32' / 'hardware' / 'esp32' / '0.0.1'
        platform.mkdir(parents=True)
        (platform / 'boards.txt').write_text('esp32.name=Smoke Test ESP32\n', encoding='utf-8')
        (platform / 'platform.txt').write_text('name=Smoke Fixture\nversion=0.0.1\n', encoding='utf-8')

        environment = dict(os.environ)
        for name in list(environment):
            if name.startswith('ARDUINO_'):
                environment.pop(name)
        environment['APPDATA'] = str(appdata)
        command = [os.environ.get('COMSPEC', 'cmd.exe'), '/d', '/c', 'call', str(start_bat), str(project)]
        child = subprocess.Popen(command, cwd=str(release), env=environment,
                                 stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                 stderr=subprocess.STDOUT, text=True, encoding='utf-8', errors='replace')
        launched_pid = None
        opened_project = None
        try:
            try:
                output, _ = child.communicate(input='\r', timeout=args.timeout)
            except subprocess.TimeoutExpired as exc:
                if child.poll() is None:
                    child.terminate()  # This is only the cmd.exe process created by this script.
                    try:
                        child.wait(timeout=3)
                    except subprocess.TimeoutExpired:
                        pass
                raise RuntimeError('start.bat did not finish in time: ' + str(exc))
            if child.returncode:
                raise RuntimeError('start.bat failed with code %s:\n%s' % (child.returncode, output))
            record_path = appdata / 'flprog' / 'ide' / 'logs' / 'last-handoff.json'
            if not record_path.is_file():
                raise RuntimeError('No handoff result record was written.\n' + output)
            record = json.loads(record_path.read_text(encoding='utf-8'))
            launched_pid = int(record['pid'])
            opened_project = str(record.get('opened_project') or record.get('project') or '')
            if record.get('launch_status') != 'opened':
                raise RuntimeError('Editor did not confirm opening: ' + json.dumps(record, ensure_ascii=False))
            if record.get('opened_fqbn') != 'esp32:esp32:esp32':
                raise RuntimeError('Unexpected board profile: ' + str(record.get('opened_fqbn')))
            history = appdata / 'flprog' / 'ide' / 'logs' / 'studio' / 'history.jsonl'
            if history.exists() and history.stat().st_size:
                raise RuntimeError('The smoke launch unexpectedly wrote build history; compilation must not start.')
            if not close_owned_window(launched_pid, opened_project, release):
                raise RuntimeError('Could not close the smoke IDE window normally (PID %s).' % launched_pid)
            print('PASS: start.bat opened the exact project and ESP32 profile without a build; closed PID %s.' % launched_pid)
        finally:
            if launched_pid:
                close_owned_window(launched_pid, opened_project, release, timeout=2)
            else:
                # A malformed/missing ACK may still leave its own editor. Resolve the
                # imported .ino from this source's handoff record, then require exact
                # command line, executable and the normal FLProg IDE title.
                handoff_root = appdata / 'flprog' / 'ide' / 'projects' / 'from-flprog'
                for handoff in handoff_root.glob('*/handoff.json'):
                    try:
                        saved = json.loads(handoff.read_text(encoding='utf-8'))
                        if Path(saved.get('source', '')).resolve() == (project / (project_name + '.ino')).resolve():
                            opened_project = saved.get('project')
                            break
                    except (OSError, ValueError):
                        continue
                if opened_project:
                    close_owned_window(None, opened_project, release, timeout=3)


if __name__ == '__main__':
    main()
