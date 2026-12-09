"""Spawn and stop only a process tree created by this application."""
import ctypes
import os
import signal
import subprocess
from ctypes import wintypes

_REAL_POPEN = subprocess.Popen


if os.name == 'nt':
    _kernel32 = ctypes.WinDLL('kernel32', use_last_error=True)
    _HANDLE = wintypes.HANDLE
    _DWORD = wintypes.DWORD

    class _BasicLimitInformation(ctypes.Structure):
        _fields_ = [('PerProcessUserTimeLimit', ctypes.c_longlong),
                    ('PerJobUserTimeLimit', ctypes.c_longlong),
                    ('LimitFlags', _DWORD),
                    ('MinimumWorkingSetSize', ctypes.c_size_t),
                    ('MaximumWorkingSetSize', ctypes.c_size_t),
                    ('ActiveProcessLimit', _DWORD),
                    ('Affinity', ctypes.c_size_t),
                    ('PriorityClass', _DWORD),
                    ('SchedulingClass', _DWORD)]

    class _IoCounters(ctypes.Structure):
        _fields_ = [('ReadOperationCount', ctypes.c_ulonglong),
                    ('WriteOperationCount', ctypes.c_ulonglong),
                    ('OtherOperationCount', ctypes.c_ulonglong),
                    ('ReadTransferCount', ctypes.c_ulonglong),
                    ('WriteTransferCount', ctypes.c_ulonglong),
                    ('OtherTransferCount', ctypes.c_ulonglong)]

    class _ExtendedLimitInformation(ctypes.Structure):
        _fields_ = [('BasicLimitInformation', _BasicLimitInformation),
                    ('IoInfo', _IoCounters),
                    ('ProcessMemoryLimit', ctypes.c_size_t),
                    ('JobMemoryLimit', ctypes.c_size_t),
                    ('PeakProcessMemoryUsed', ctypes.c_size_t),
                    ('PeakJobMemoryUsed', ctypes.c_size_t)]

    _kernel32.CreateJobObjectW.argtypes = [_HANDLE, wintypes.LPCWSTR]
    _kernel32.CreateJobObjectW.restype = _HANDLE
    _kernel32.SetInformationJobObject.argtypes = [_HANDLE, ctypes.c_int, ctypes.c_void_p, _DWORD]
    _kernel32.SetInformationJobObject.restype = wintypes.BOOL
    _kernel32.AssignProcessToJobObject.argtypes = [_HANDLE, _HANDLE]
    _kernel32.AssignProcessToJobObject.restype = wintypes.BOOL
    _kernel32.ResumeThread.argtypes = [_HANDLE]
    _kernel32.ResumeThread.restype = _DWORD
    _kernel32.TerminateJobObject.argtypes = [_HANDLE, _DWORD]
    _kernel32.TerminateJobObject.restype = wintypes.BOOL
    _kernel32.CloseHandle.argtypes = [_HANDLE]
    _kernel32.CloseHandle.restype = wintypes.BOOL
    _kernel32.OpenThread.argtypes = [_DWORD, wintypes.BOOL, _DWORD]
    _kernel32.OpenThread.restype = _HANDLE

    class _ThreadEntry32(ctypes.Structure):
        _fields_ = [('dwSize', _DWORD), ('cntUsage', _DWORD), ('th32ThreadID', _DWORD),
                    ('th32OwnerProcessID', _DWORD), ('tpBasePri', ctypes.c_long),
                    ('tpDeltaPri', ctypes.c_long), ('dwFlags', _DWORD)]

    _kernel32.CreateToolhelp32Snapshot.argtypes = [_DWORD, _DWORD]
    _kernel32.CreateToolhelp32Snapshot.restype = _HANDLE
    _kernel32.Thread32First.argtypes = [_HANDLE, ctypes.POINTER(_ThreadEntry32)]
    _kernel32.Thread32First.restype = wintypes.BOOL
    _kernel32.Thread32Next.argtypes = [_HANDLE, ctypes.POINTER(_ThreadEntry32)]
    _kernel32.Thread32Next.restype = wintypes.BOOL

    _KILL_ON_JOB_CLOSE = 0x00002000
    _JOB_OBJECT_EXTENDED_LIMIT_INFORMATION = 9
    _CREATE_SUSPENDED = 0x00000004
    _TH32CS_SNAPTHREAD = 0x00000004
    _THREAD_SUSPEND_RESUME = 0x0002
    _INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value


def _last_error(message):
    error = ctypes.get_last_error() if os.name == 'nt' else 0
    return OSError(error, message)


def _close_windows_job(process):
    handle = getattr(process, '_flp_job_handle', None)
    if handle:
        process._flp_job_handle = None
        _kernel32.CloseHandle(handle)


def _terminate_windows_job(job, exit_code):
    return bool(_kernel32.TerminateJobObject(job, exit_code))


def _open_suspended_primary_thread(pid):
    """Find and open the sole thread of a process created in suspended state."""
    snapshot = _kernel32.CreateToolhelp32Snapshot(_TH32CS_SNAPTHREAD, 0)
    if not snapshot or snapshot == _INVALID_HANDLE_VALUE:
        raise _last_error('Could not inspect the suspended compiler thread.')
    try:
        entry = _ThreadEntry32()
        entry.dwSize = ctypes.sizeof(entry)
        found = _kernel32.Thread32First(snapshot, ctypes.byref(entry))
        while found:
            if entry.th32OwnerProcessID == pid:
                thread = _kernel32.OpenThread(_THREAD_SUSPEND_RESUME, False, entry.th32ThreadID)
                if thread:
                    return thread
                raise _last_error('Could not open the suspended compiler thread.')
            found = _kernel32.Thread32Next(snapshot, ctypes.byref(entry))
        raise RuntimeError('Could not find the suspended compiler thread.')
    finally:
        _kernel32.CloseHandle(snapshot)


def _discard_failed_process(process):
    try:
        process.kill()
    except Exception:
        pass
    try:
        process.wait(timeout=3)
    except Exception:
        pass
    for stream in (getattr(process, 'stdin', None), getattr(process, 'stdout', None), getattr(process, 'stderr', None)):
        if stream is not None:
            try:
                stream.close()
            except Exception:
                pass


def spawn_owned_process(arguments, popen_factory=None, **kwargs):
    """Start suspended, attach to a kill-on-close Windows job, then resume."""
    popen_factory = popen_factory or subprocess.Popen
    if popen_factory is not _REAL_POPEN:
        # Keep deterministic fake-process injection local to tests and adapters.
        return popen_factory(arguments, **kwargs)
    if os.name != 'nt':
        kwargs.setdefault('start_new_session', True)
        process = popen_factory(arguments, **kwargs)
        process._flp_process_group = process.pid
        return process

    flags = kwargs.pop('creationflags', 0) | _CREATE_SUSPENDED
    process = popen_factory(arguments, creationflags=flags, **kwargs)
    job = _kernel32.CreateJobObjectW(None, None)
    if not job:
        error = _last_error('Could not create a Windows job for the compiler process tree.')
        _discard_failed_process(process)
        raise error
    process._flp_job_handle = job
    try:
        info = _ExtendedLimitInformation()
        info.BasicLimitInformation.LimitFlags = _KILL_ON_JOB_CLOSE
        if not _kernel32.SetInformationJobObject(job, _JOB_OBJECT_EXTENDED_LIMIT_INFORMATION,
                                                  ctypes.byref(info), ctypes.sizeof(info)):
            raise _last_error('Could not configure the compiler process job.')
        if not _kernel32.AssignProcessToJobObject(job, int(process._handle)):
            raise _last_error('Could not assign the compiler to its private process job.')
        thread_handle = _open_suspended_primary_thread(process.pid)
        try:
            if _kernel32.ResumeThread(thread_handle) == 0xFFFFFFFF:
                raise _last_error('Could not resume the compiler process.')
        finally:
            _kernel32.CloseHandle(thread_handle)
        return process
    except Exception:
        _close_windows_job(process)  # KILL_ON_JOB_CLOSE also kills a process already assigned.
        _discard_failed_process(process)
        raise


def terminate_owned_tree(process):
    """Stop the owned process group/job, even if its original parent has exited."""
    if os.name == 'nt':
        job = getattr(process, '_flp_job_handle', None)
        if job:
            try:
                if not _terminate_windows_job(job, 1):
                    # Closing a KILL_ON_JOB_CLOSE job is the guaranteed fallback.
                    _close_windows_job(process)
            except Exception:
                _close_windows_job(process)
        if process.poll() is None:
            try:
                process.kill()
            except Exception:
                pass
        return
    group = getattr(process, '_flp_process_group', None)
    if group is not None:
        try:
            os.killpg(group, signal.SIGKILL)
            return
        except OSError:
            pass
    if process.poll() is None:
        process.kill()


def close_owned_tree(process):
    """Release tree ownership after completion; kill lingering descendants."""
    if os.name == 'nt':
        _close_windows_job(process)
