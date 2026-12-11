"""Route Windows close requests only to FLProg IDE windows in the same profile."""
import ctypes
from ctypes import wintypes
import hashlib
import os
from pathlib import Path
import sys


def _bind(library, name, result, *arguments):
    function = getattr(library, name)
    function.restype = result
    function.argtypes = arguments
    return function


_user = ctypes.WinDLL("user32", use_last_error=True)
_kernel = ctypes.WinDLL("kernel32", use_last_error=True)
_enum_callback = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
_enum_windows = _bind(_user, "EnumWindows", wintypes.BOOL, _enum_callback, wintypes.LPARAM)
_get_root = _bind(_user, "GetAncestor", wintypes.HWND, wintypes.HWND, wintypes.UINT)
_set_property = _bind(_user, "SetPropW", wintypes.BOOL, wintypes.HWND, wintypes.LPCWSTR, wintypes.HANDLE)
_get_property = _bind(_user, "GetPropW", wintypes.HANDLE, wintypes.HWND, wintypes.LPCWSTR)
_remove_property = _bind(_user, "RemovePropW", wintypes.HANDLE, wintypes.HWND, wintypes.LPCWSTR)
_window_thread = _bind(_user, "GetWindowThreadProcessId", wintypes.DWORD, wintypes.HWND,
                       ctypes.POINTER(wintypes.DWORD))
_post_message = _bind(_user, "PostMessageW", wintypes.BOOL, wintypes.HWND, wintypes.UINT,
                      wintypes.WPARAM, wintypes.LPARAM)
_open_process = _bind(_kernel, "OpenProcess", wintypes.HANDLE, wintypes.DWORD,
                      wintypes.BOOL, wintypes.DWORD)
_query_process_image = _bind(_kernel, "QueryFullProcessImageNameW", wintypes.BOOL, wintypes.HANDLE,
                             wintypes.DWORD, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD))
_close_handle = _bind(_kernel, "CloseHandle", wintypes.BOOL, wintypes.HANDLE)


def _path_key(path):
    return os.path.normcase(os.path.realpath(path))


def _window_pid(hwnd):
    pid = wintypes.DWORD()
    _window_thread(hwnd, ctypes.byref(pid))
    return pid.value


def _process_executable(pid):
    process = _open_process(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
    if not process:
        return None
    try:
        path = ctypes.create_unicode_buffer(32768)
        length = wintypes.DWORD(len(path))
        return _path_key(path.value) if _query_process_image(process, 0, path, ctypes.byref(length)) else None
    finally:
        _close_handle(process)


class EditorWindowGroup:
    def __init__(self, client_hwnd, installation, profile):
        self.hwnd = _get_root(client_hwnd, 2)  # GA_ROOT
        self.pid = os.getpid()
        scope = "|".join((_path_key(installation), _path_key(profile)))
        self.marker = "FLProg.FLProgIDE.CloseAll." + hashlib.sha256(scope.encode("utf-8")).hexdigest()
        executable = Path(sys.executable)
        self.executables = {_path_key(executable)}
        if executable.name.casefold() in {"python.exe", "pythonw.exe"}:
            self.executables.update(_path_key(executable.with_name(name)) for name in ("python.exe", "pythonw.exe"))
        if not self.hwnd or _window_pid(self.hwnd) != self.pid:
            raise OSError("FLProg IDE root window is unavailable")
        if not _set_property(self.hwnd, self.marker, self.pid):
            raise ctypes.WinError(ctypes.get_last_error())

    def request_peer_closes(self):
        peers = []

        @_enum_callback
        def collect(hwnd, _):
            if hwnd != self.hwnd:
                pid = _get_property(hwnd, self.marker)
                if pid and pid == _window_pid(hwnd):
                    peers.append((hwnd, pid))
            return True

        if not _enum_windows(collect, 0):
            raise ctypes.WinError(ctypes.get_last_error())

        failures = 0
        for hwnd, pid in peers:
            if _process_executable(pid) not in self.executables:
                continue
            if _get_property(hwnd, self.marker) == pid and _window_pid(hwnd) == pid:
                # The receiving Tk root dispatches WM_CLOSE to WM_DELETE_WINDOW.
                if not _post_message(hwnd, 0x0010, 0, 0):  # WM_CLOSE
                    failures += 1
        if failures:
            raise OSError("Windows rejected %d FLProg IDE close request(s)" % failures)

    def unregister(self):
        _remove_property(self.hwnd, self.marker)
