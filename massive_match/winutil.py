# I hate hate hate hate hate hate hate hate hate hate hata hate htaer anything to do with Windows UI.

import ctypes as c
from ctypes import wintypes as w
import os
import subprocess
import threading
import time

SSIZE = c.c_ssize_t
SW_SHOWMINNOACTIVE = 7

_STARTED = False
_LOCK = threading.Lock()


def guard_foreground():
    global _STARTED
    if os.name != 'nt':
        return
    with _LOCK:
        if _STARTED:
            return
        _STARTED = True
    ready = threading.Event()
    threading.Thread(target=_run, args=(ready,), name='focus-guard', daemon=True).start()
    ready.wait(2)


def _run(ready):
    user32 = c.WinDLL('user32', use_last_error=True)
    EVENT_SYSTEM_FOREGROUND, WINEVENT_OUTOFCONTEXT, WINEVENT_SKIPOWNTHREAD = 0x0003, 0x0000, 0x0001
    proc_type = c.WINFUNCTYPE(None, w.HANDLE, w.DWORD, w.HWND, w.LONG, w.LONG, w.DWORD, w.DWORD)
    user32.SetWinEventHook.argtypes = [w.DWORD, w.DWORD, w.HMODULE, proc_type, w.DWORD, w.DWORD, w.DWORD]
    user32.SetWinEventHook.restype = w.HANDLE
    user32.GetForegroundWindow.restype = w.HWND
    user32.GetWindowThreadProcessId.argtypes = [w.HWND, c.POINTER(w.DWORD)]
    user32.SetForegroundWindow.argtypes = [w.HWND]
    user32.IsWindow.argtypes = [w.HWND]
    user32.ShowWindow.argtypes = [w.HWND, c.c_int]
    user32.GetMessageW.argtypes = [c.POINTER(w.MSG), w.HWND, w.UINT, w.UINT]
    me = os.getpid()

    def owner(hwnd):
        pid = w.DWORD()
        user32.GetWindowThreadProcessId(hwnd, c.byref(pid))
        return pid.value

    current = user32.GetForegroundWindow()
    state = {'user': current if current and owner(current) != me else None}

    def changed(hook, event, hwnd, obj, child, thread, time):
        if not hwnd:
            return
        if owner(hwnd) != me:
            state['user'] = hwnd
            return
        previous = state['user']
        if previous and user32.IsWindow(previous):
            user32.SetForegroundWindow(previous)
        else:
            user32.ShowWindow(hwnd, SW_SHOWMINNOACTIVE)

    callback = proc_type(changed)
    hook = user32.SetWinEventHook(EVENT_SYSTEM_FOREGROUND, EVENT_SYSTEM_FOREGROUND, None, callback,
                                  0, 0, WINEVENT_OUTOFCONTEXT | WINEVENT_SKIPOWNTHREAD)
    ready.set()
    if not hook:
        return
    message = w.MSG()
    while user32.GetMessageW(c.byref(message), None, 0, 0) > 0:
        user32.TranslateMessage(c.byref(message))
        user32.DispatchMessageW(c.byref(message))


_ACTIVATION_HOOKS = {}


def keep_windows_inactive():
    if os.name != 'nt':
        return
    guard_foreground()
    thread = c.windll.kernel32.GetCurrentThreadId()
    if thread in _ACTIVATION_HOOKS:
        return
    user32 = c.WinDLL('user32', use_last_error=True)
    proc_type = c.WINFUNCTYPE(SSIZE, c.c_int, w.WPARAM, w.LPARAM)
    user32.SetWindowsHookExW.argtypes = [c.c_int, proc_type, w.HINSTANCE, w.DWORD]
    user32.SetWindowsHookExW.restype = w.HHOOK
    user32.CallNextHookEx.argtypes = [w.HHOOK, c.c_int, w.WPARAM, w.LPARAM]
    user32.CallNextHookEx.restype = SSIZE
    WH_CBT, HCBT_ACTIVATE, HCBT_SETFOCUS = 5, 5, 9

    def hook(code, wparam, lparam):
        if code in (HCBT_ACTIVATE, HCBT_SETFOCUS):
            return 1
        return user32.CallNextHookEx(None, code, wparam, lparam)

    callback = proc_type(hook)
    if user32.SetWindowsHookExW(WH_CBT, callback, None, thread):
        _ACTIVATION_HOOKS[thread] = callback


def quiet_startupinfo():
    if os.name != 'nt':
        return None
    import subprocess
    info = subprocess.STARTUPINFO()
    info.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    info.wShowWindow = SW_SHOWMINNOACTIVE
    return info


NO_WINDOW = subprocess.CREATE_NO_WINDOW


def pump_messages(seconds):
    message = w.MSG()
    end = time.monotonic() + seconds
    while True:
        while c.windll.user32.PeekMessageW(c.byref(message), None, 0, 0, 1):
            c.windll.user32.TranslateMessage(c.byref(message))
            c.windll.user32.DispatchMessageW(c.byref(message))
        if time.monotonic() >= end:
            return
        time.sleep(.005)


DIALOGS = []
_MessageBoxA = c.WINFUNCTYPE(c.c_int, c.c_void_p, c.c_char_p, c.c_char_p, c.c_uint)
_MessageBoxW = c.WINFUNCTYPE(c.c_int, c.c_void_p, c.c_wchar_p, c.c_wchar_p, c.c_uint)
_MessageBoxExA = c.WINFUNCTYPE(c.c_int, c.c_void_p, c.c_char_p, c.c_char_p, c.c_uint, c.c_ushort)
_MessageBoxExW = c.WINFUNCTYPE(c.c_int, c.c_void_p, c.c_wchar_p, c.c_wchar_p, c.c_uint, c.c_ushort)
_DialogBoxParam = c.WINFUNCTYPE(SSIZE, c.c_void_p, c.c_void_p, c.c_void_p, c.c_void_p, SSIZE)


def _text(value):
    return value.decode('mbcs', 'replace') if isinstance(value, bytes) else (value or '')


QUIET = {
    'MessageBoxA': _MessageBoxA(lambda h, text, caption, flags: DIALOGS.append(_text(text)) or 1),
    'MessageBoxW': _MessageBoxW(lambda h, text, caption, flags: DIALOGS.append(_text(text)) or 1),
    'MessageBoxExA': _MessageBoxExA(lambda h, text, caption, flags, lang: DIALOGS.append(_text(text)) or 1),
    'MessageBoxExW': _MessageBoxExW(lambda h, text, caption, flags, lang: DIALOGS.append(_text(text)) or 1),
    'DialogBoxParamA': _DialogBoxParam(lambda *a: DIALOGS.append('(dialog box)') or -1),
    'DialogBoxParamW': _DialogBoxParam(lambda *a: DIALOGS.append('(dialog box)') or -1),
    'DialogBoxIndirectParamA': _DialogBoxParam(lambda *a: DIALOGS.append('(dialog box)') or -1),
    'DialogBoxIndirectParamW': _DialogBoxParam(lambda *a: DIALOGS.append('(dialog box)') or -1),
}


_user32 = c.WinDLL('user32')
_user32.FindWindowExA.argtypes = [w.HWND, w.HWND, c.c_char_p, c.c_char_p]
_user32.FindWindowExW.argtypes = [w.HWND, w.HWND, c.c_wchar_p, c.c_wchar_p]
_user32.FindWindowExA.restype = _user32.FindWindowExW.restype = w.HWND
_user32.GetWindowThreadProcessId.argtypes = [w.HWND, c.POINTER(w.DWORD)]


def _own_window(find, cls, title):
    window = None
    while True:
        window = find(None, window, cls, title)
        if not window:
            return None
        pid = w.DWORD()
        _user32.GetWindowThreadProcessId(window, c.byref(pid))
        if pid.value == os.getpid():
            return window


_FindWindowA = c.WINFUNCTYPE(w.HWND, c.c_char_p, c.c_char_p)
_FindWindowW = c.WINFUNCTYPE(w.HWND, c.c_wchar_p, c.c_wchar_p)
PROCESS_LOCAL_WINDOWS = {
    'FindWindowA': _FindWindowA(lambda cls, title: _own_window(_user32.FindWindowExA, cls, title)),
    'FindWindowW': _FindWindowW(lambda cls, title: _own_window(_user32.FindWindowExW, cls, title)),
}


def silence_dialogs(base, replacements=QUIET):
    kernel = c.windll.kernel32
    kernel.GetModuleHandleW.restype = c.c_void_p
    kernel.GetProcAddress.restype = c.c_void_p
    kernel.GetProcAddress.argtypes = [c.c_void_p, c.c_char_p]
    user32 = kernel.GetModuleHandleW('user32.dll')
    real = {kernel.GetProcAddress(user32, name.encode()): name for name in replacements}
    real.pop(None, None)

    def u32(address):
        return c.c_uint32.from_address(address).value

    nt = base + u32(base + 0x3C)
    optional = nt + 24
    directories = optional + (96 if c.c_uint16.from_address(optional).value == 0x10B else 112)
    imports, size = u32(directories + 8), u32(directories + 12)
    if not imports or not size:
        return 0
    pointer = c.sizeof(c.c_void_p)
    count = 0
    descriptor = base + imports
    while u32(descriptor + 12):
        slot = base + u32(descriptor + 16)
        while True:
            target = c.c_void_p.from_address(slot).value
            if not target:
                break
            if target in real:
                old = w.DWORD()
                kernel.VirtualProtect(c.c_void_p(slot), pointer, 0x04, c.byref(old))
                c.c_void_p.from_address(slot).value = c.cast(replacements[real[target]], c.c_void_p).value
                kernel.VirtualProtect(c.c_void_p(slot), pointer, old.value, c.byref(old))
                count += 1
            slot += pointer
        descriptor += 20
    return count


def silence_module(*names):
    kernel = c.windll.kernel32
    kernel.GetModuleHandleW.restype = c.c_void_p
    for name in names:
        base = kernel.GetModuleHandleW(name)
        if base:
            silence_dialogs(base)
