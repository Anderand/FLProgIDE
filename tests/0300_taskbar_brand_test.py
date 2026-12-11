"""Run the real Windows launcher in a scratch profile and verify its AppID and window icons."""
import ctypes as C
import ctypes.wintypes as W
import hashlib
import json
import os
import runpy
import sys
import tkinter as tk
from pathlib import Path


class IconInfo(C.Structure):
    _fields_ = [('icon', W.BOOL), ('x', W.DWORD), ('y', W.DWORD),
                ('mask', W.HANDLE), ('color', W.HANDLE)]


class Bitmap(C.Structure):
    _fields_ = [('kind', W.LONG), ('width', W.LONG), ('height', W.LONG),
                ('row_bytes', W.LONG), ('planes', W.WORD), ('bpp', W.WORD), ('bits', C.c_void_p)]


def bind(library, name, return_type, *argument_types):
    function = getattr(library, name)
    function.argtypes = argument_types
    function.restype = return_type
    return function


def app_id():
    pointer = C.c_void_p()
    read_app_id = bind(C.windll.shell32, 'GetCurrentProcessExplicitAppUserModelID',
                       C.c_long, C.POINTER(C.c_void_p))
    result = read_app_id(C.byref(pointer))
    if result != 0:
        raise AssertionError('Explicit AppUserModelID is unavailable: %#x' % (result & 0xFFFFFFFF))
    try:
        return C.wstring_at(pointer.value)
    finally:
        bind(C.windll.ole32, 'CoTaskMemFree', None, C.c_void_p)(pointer)


def icon_fingerprint(handle):
    user32, gdi32 = C.windll.user32, C.windll.gdi32
    read_info = bind(user32, 'GetIconInfo', W.BOOL, W.HANDLE, C.POINTER(IconInfo))
    read_bitmap = bind(gdi32, 'GetObjectW', C.c_int, W.HANDLE, C.c_int, C.c_void_p)
    read_bits = bind(gdi32, 'GetBitmapBits', W.LONG, W.HANDLE, W.LONG, C.c_void_p)
    delete_bitmap = bind(gdi32, 'DeleteObject', W.BOOL, W.HANDLE)
    info = IconInfo()
    if not read_info(handle, C.byref(info)):
        raise AssertionError('GetIconInfo failed')
    try:
        bitmap = Bitmap()
        if not read_bitmap(info.color, C.sizeof(bitmap), C.byref(bitmap)):
            raise AssertionError('Icon color bitmap was unavailable')
        pixels = C.create_string_buffer(bitmap.row_bytes * bitmap.height)
        if read_bits(info.color, len(pixels), pixels) != len(pixels):
            raise AssertionError('Incomplete icon pixels')
        rgb = bytes(value for index, value in enumerate(pixels.raw) if bitmap.bpp != 32 or index % 4 != 3)
        return (bitmap.width, bitmap.height, bitmap.bpp, hashlib.sha256(rgb).hexdigest())
    finally:
        for image in (info.color, info.mask):
            if image:
                delete_bitmap(image)


def window_icons(window):
    user32 = C.windll.user32
    get_ancestor = bind(user32, 'GetAncestor', W.HWND, W.HWND, W.UINT)
    # WM_GETICON is confined to this process's test windows.
    get_icon = bind(user32, 'SendMessageW', C.c_ssize_t, W.HWND, W.UINT, W.WPARAM, W.LPARAM)
    hwnd = get_ancestor(window.winfo_id(), 2)
    assert hwnd
    result = {}
    for kind, name in ((0, 'small'), (1, 'large')):
        result[name] = icon_fingerprint(get_icon(hwnd, 0x007F, kind, 0))
    return hwnd, result


def verify_icons(window, icon_path):
    hwnd, actual = window_icons(window)
    # Tk and the Win32 ICO loader can pick or convert color formats differently.
    # An owned reference window uses the same Tk loader and has no taskbar entry.
    reference = tk.Toplevel(window)
    reference.transient(window)
    reference.geometry('1x1+0+0')
    try:
        reference.iconbitmap(str(icon_path))
        reference.update_idletasks()
        _, expected = window_icons(reference)
        assert expected == actual, (expected, actual)
    finally:
        reference.destroy()
    return hwnd, actual



def main():
    launcher, label = Path(sys.argv[1]).resolve(), sys.argv[2]
    work = Path(__file__).resolve().parent
    if Path(os.environ.get('APPDATA', '')).resolve() != work / '0200_AppData':
        raise SystemExit('APPDATA must point to 0200_AppData next to this test script.')
    icon_path = launcher.parents[2] / 'resources/FLProgIDE.ico'
    ready = work / (label + '.json')
    original_init = tk.Tk.__init__
    original_mainloop = tk.Tk.mainloop

    def init(window, *args, **kwargs):
        assert app_id() == 'FLProg.FLProgIDE'
        original_init(window, *args, **kwargs)

    def mainloop(window, *args, **kwargs):
        window.title('FLProg IDE taskbar verification ' + label)
        window.update()
        hwnd, icon_results = verify_icons(window, icon_path)
        ready.write_text(json.dumps({'pid': os.getpid(), 'hwnd': hwnd,
                                     'app_id': app_id(), 'icons': icon_results}), encoding='utf-8')
        window.after(90000, window.close_app)
        original_mainloop(window, *args, **kwargs)
        ready.with_suffix('.closed').touch()

    tk.Tk.__init__ = init
    tk.Tk.mainloop = mainloop
    sys.argv[:] = [str(launcher)]
    runpy.run_path(str(launcher), run_name='__main__')


if __name__ == '__main__':
    main()
