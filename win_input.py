from __future__ import annotations

import ctypes
import os
import sys
import time
from ctypes import wintypes

import win32api
import win32con
import win32gui
import win32process
from pywinauto.windows import win32functions as w32f
from pywinauto.windows.win32structures import GUITHREADINFO, INPUT, KEYBDINPUT, MOUSEINPUT

_MOUSE_MOVE = (win32con.MOUSEEVENTF_MOVE | win32con.MOUSEEVENTF_ABSOLUTE
               | win32con.MOUSEEVENTF_VIRTUALDESK)


def emit(level: str, message: str) -> None:
    try:
        print(f"{level}\t{message}", file=sys.stderr, flush=True)
    except Exception:
        pass


def _send_inputs(*events) -> bool:
    array = (INPUT * len(events))(*events)
    return w32f.SendInput(len(events), ctypes.byref(array),
                          ctypes.sizeof(INPUT)) == len(events)


def _mouse(flags: int, dx: int = 0, dy: int = 0):
    event = INPUT()
    event.type = 0
    event.mi = MOUSEINPUT(dx=dx, dy=dy, dwFlags=flags)
    return event


def _key(vk: int, flags: int = 0):
    event = INPUT()
    event.type = 1
    event.ki = KEYBDINPUT(wVk=vk, dwFlags=flags)
    return event


def _absolute(x: int, y: int) -> tuple[int, int]:
    left = w32f.GetSystemMetrics(win32con.SM_XVIRTUALSCREEN)
    top = w32f.GetSystemMetrics(win32con.SM_YVIRTUALSCREEN)
    width = max(1, w32f.GetSystemMetrics(win32con.SM_CXVIRTUALSCREEN))
    height = max(1, w32f.GetSystemMetrics(win32con.SM_CYVIRTUALSCREEN))
    return (int((x - left) * 65535 / max(1, width - 1)),
            int((y - top) * 65535 / max(1, height - 1)))


def send_mouse_move(x: int, y: int) -> bool:
    ax, ay = _absolute(x, y)
    return _send_inputs(_mouse(_MOUSE_MOVE, ax, ay))


def _release_mouse() -> None:
    try:
        _send_inputs(_mouse(win32con.MOUSEEVENTF_LEFTUP))
    except Exception:
        pass


def _release_keys() -> None:
    try:
        _send_inputs(_key(win32con.VK_R, win32con.KEYEVENTF_KEYUP),
                     _key(win32con.VK_CONTROL, win32con.KEYEVENTF_KEYUP))
    except Exception:
        pass


def send_click(x: int, y: int) -> bool:
    ax, ay = _absolute(x, y)
    try:
        if not _send_inputs(_mouse(_MOUSE_MOVE, ax, ay)):
            return False
        time.sleep(0.01)
        ok = _send_inputs(_mouse(win32con.MOUSEEVENTF_LEFTDOWN),
                          _mouse(win32con.MOUSEEVENTF_LEFTUP))
    except Exception:
        _release_mouse()
        raise
    if not ok:
        _release_mouse()
    return ok


def send_ctrl_r() -> bool:
    try:
        ok = _send_inputs(
            _key(win32con.VK_CONTROL), _key(win32con.VK_R),
            _key(win32con.VK_R, win32con.KEYEVENTF_KEYUP),
            _key(win32con.VK_CONTROL, win32con.KEYEVENTF_KEYUP),
        )
    except Exception:
        _release_keys()
        raise
    if not ok:
        _release_keys()
    return ok


def block_input(block: bool) -> tuple[bool, int]:
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    user32.BlockInput.argtypes = [wintypes.BOOL]
    user32.BlockInput.restype = wintypes.BOOL
    ok = bool(user32.BlockInput(block))
    return ok, (0 if ok else ctypes.get_last_error())


def keyboard_focus(hwnd: int) -> tuple[int, bool]:
    tids = {win32process.GetWindowThreadProcessId(hwnd)[0]}
    foreground = win32gui.GetForegroundWindow()
    if foreground:
        tids.add(win32process.GetWindowThreadProcessId(foreground)[0])
    last = 0
    for tid in tids:
        if not tid:
            continue
        info = GUITHREADINFO()
        info.cbSize = ctypes.sizeof(info)
        if not w32f.GetGUIThreadInfo(tid, ctypes.byref(info)):
            continue
        focus = int(info.hwndFocus or 0)
        if not focus:
            continue
        last = focus
        if win32gui.IsChild(hwnd, focus):
            return focus, True
    return last, False


def process_name(pid: int) -> str:
    try:
        handle = win32api.OpenProcess(win32con.PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        try:
            return os.path.basename(win32process.GetModuleFileNameEx(handle, 0))
        finally:
            win32api.CloseHandle(handle)
    except Exception:
        return "?"


def foreground_details() -> str:
    fg = win32gui.GetForegroundWindow()
    if not fg:
        return "前台 HWND=0"
    try:
        title = win32gui.GetWindowText(fg)
    except Exception:
        title = ""
    try:
        tid, pid = win32process.GetWindowThreadProcessId(fg)
    except Exception:
        tid = pid = 0
    return f"前台 HWND={fg} 标题={title!r} 线程={tid} PID={pid} 进程={process_name(pid)}"


def _show_window(target: int) -> None:
    if win32gui.IsIconic(target):
        win32gui.ShowWindow(target, win32con.SW_RESTORE)
    else:
        win32gui.ShowWindow(target, win32con.SW_SHOW)


def _focus_window(target: int) -> None:
    win32gui.BringWindowToTop(target)
    win32gui.SetForegroundWindow(target)


def _attach_focus(target: int) -> None:
    fg = win32gui.GetForegroundWindow()
    if not fg or fg == target:
        return
    fg_tid = win32process.GetWindowThreadProcessId(fg)[0]
    my_tid = win32api.GetCurrentThreadId()
    if not fg_tid or fg_tid == my_tid:
        return
    win32process.AttachThreadInput(fg_tid, my_tid, True)
    try:
        _focus_window(target)
    finally:
        win32process.AttachThreadInput(fg_tid, my_tid, False)


def activate(target: int, action: str, cursor, timeout: float) -> bool:
    if win32gui.GetForegroundWindow() == target:
        return True
    emit("INFO", f"[refresh] {action}时窗口失焦: 目标 HWND={target}；{foreground_details()}")
    _show_window(target)
    if cursor is not None:
        send_mouse_move(*cursor)
    try:
        _focus_window(target)
    except Exception:
        pass
    if win32gui.GetForegroundWindow() != target:
        try:
            _attach_focus(target)
        except Exception:
            pass
    end = time.monotonic() + max(0.0, timeout)
    while win32gui.GetForegroundWindow() != target:
        if time.monotonic() >= end:
            emit("WARNING", f"[refresh] {action}时置前失败: 目标 HWND={target}；{foreground_details()}")
            return False
        time.sleep(0.005)
    return True
