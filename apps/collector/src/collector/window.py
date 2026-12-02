"""企业微信预约窗口的刷新操作。

    对调用方只有 refresh()：串行执行一次窗口刷新，返回是否成功发出刷新快捷键。
    线程管理、操作预算、输入独占与桌面恢复都在本模块内部完成，调用方不感知线程。

    - 线程必须是守护线程：超时后采集端仍能立即退出，而不是被卡住的窗口操作拖住。
    - 旧线程退出前不得启动第二次窗口操作，否则两次操作会互相争抢前台与输入。
    - 窗口日志统一走 Python logging，进入采集端日志文件。
"""
from __future__ import annotations

import asyncio
import ctypes
import logging
import threading
import time
import traceback
from ctypes import wintypes

import comtypes
import win32api
import win32con
import win32gui
import win32process
from pywinauto.controls.hwndwrapper import HwndWrapper
from pywinauto.uia_defines import IUIA, NoPatternInterfaceError, get_elem_interface
from pywinauto.uia_element_info import UIAElementInfo
from pywinauto.win32functions import GetSystemMetrics, SendInput
from pywinauto.win32structures import INPUT, KEYBDINPUT, MOUSEINPUT

from protocol.messages import ReservationSite


log = logging.getLogger("collector")

# 一次窗口操作的预算与进程级超时：操作本身超出预算会自行中止，线程未返回则由这里兜底。
OPERATION_BUDGET = 5.0
WINDOW_REFRESH_BUDGET_SEC = 7.0

# 串行化窗口操作：上一次的线程仍在运行（包括已超时但未退出）时，不得启动第二次。
_worker_lock = threading.Lock()
_worker: threading.Thread | None = None

_VK_R = ord("R")
_MOUSE_MOVE = (win32con.MOUSEEVENTF_MOVE | win32con.MOUSEEVENTF_ABSOLUTE
               | win32con.MOUSEEVENTF_VIRTUALDESK)
_user32 = ctypes.WinDLL("user32", use_last_error=True)
_user32.BlockInput.argtypes = [wintypes.BOOL]
_user32.BlockInput.restype = wintypes.BOOL


def _send_inputs(*events) -> bool:
    array = (INPUT * len(events))(*events)
    return SendInput(len(events), ctypes.byref(array), ctypes.sizeof(INPUT)) == len(events)


def _mouse(flags: int, dx: int = 0, dy: int = 0):
    event = INPUT()
    event.type = 0
    event.mi = MOUSEINPUT(dx=dx, dy=dy, dwFlags=flags)
    return event


def _key(vk: int, up: bool = False):
    event = INPUT()
    event.type = 1
    event.ki = KEYBDINPUT(wVk=vk, dwFlags=win32con.KEYEVENTF_KEYUP if up else 0)
    return event


def _absolute(x: int, y: int) -> tuple[int, int]:
    left = GetSystemMetrics(win32con.SM_XVIRTUALSCREEN)
    top = GetSystemMetrics(win32con.SM_YVIRTUALSCREEN)
    width = max(1, GetSystemMetrics(win32con.SM_CXVIRTUALSCREEN))
    height = max(1, GetSystemMetrics(win32con.SM_CYVIRTUALSCREEN))
    return (int((x - left) * 65535 / max(1, width - 1)),
            int((y - top) * 65535 / max(1, height - 1)))


def send_click(x: int, y: int) -> bool:
    ax, ay = _absolute(x, y)
    if not _send_inputs(_mouse(_MOUSE_MOVE, ax, ay)):
        return False
    time.sleep(0.01)
    return _send_inputs(_mouse(win32con.MOUSEEVENTF_LEFTDOWN),
                        _mouse(win32con.MOUSEEVENTF_LEFTUP))


def send_ctrl_r() -> bool:
    return _send_inputs(
        _key(win32con.VK_CONTROL), _key(_VK_R),
        _key(_VK_R, True), _key(win32con.VK_CONTROL, True),
    )


def release_inputs() -> None:
    try:
        _send_inputs(_mouse(win32con.MOUSEEVENTF_LEFTUP),
                     _key(_VK_R, True), _key(win32con.VK_CONTROL, True))
    except Exception:
        pass


def block_input(block: bool) -> tuple[bool, int]:
    ok = bool(_user32.BlockInput(block))
    return ok, (0 if ok else ctypes.get_last_error())


def foreground_details() -> str:
    hwnd = win32gui.GetForegroundWindow()
    if not hwnd:
        return "前台 HWND=0"
    try:
        title = win32gui.GetWindowText(hwnd)
        pid = win32process.GetWindowThreadProcessId(hwnd)[1]
    except Exception:
        title, pid = "", 0
    return f"前台 HWND={hwnd} 标题={title!r} PID={pid}"


def _refresh() -> bool:
    started = time.monotonic()
    deadline = started + OPERATION_BUDGET
    stage = "初始化"
    stage_started = started
    hwnd = original_fg = 0
    cursor = None
    locked = False
    lock_started = 0.0
    sent = False
    input_attempted = False

    def log_stage() -> None:
        nonlocal stage_started
        now = time.monotonic()
        log.info(f"[refresh] {stage}耗时 {(now - stage_started) * 1000:.0f}ms"
                 f"（累计 {(now - started) * 1000:.0f}ms）")
        stage_started = now

    def remaining() -> float:
        left = deadline - time.monotonic()
        if left <= 0:
            raise RuntimeError(f"窗口操作预算 {OPERATION_BUDGET:.1f}s 已用尽")
        return left

    def wait_until(check, timeout: float, failure: str) -> None:
        end = time.monotonic() + min(timeout, remaining())
        while not check():
            if time.monotonic() >= end:
                raise RuntimeError(failure)
            time.sleep(0.02)

    def activate() -> None:
        remaining()
        if win32gui.GetForegroundWindow() == hwnd:
            return
        log.info(f"[refresh] 窗口失焦，尝试置前：{foreground_details()}")
        for _ in range(3):
            try:
                _send_inputs(
                    _key(win32con.VK_MENU),
                    _key(win32con.VK_MENU, True),
                )
                win32gui.SetForegroundWindow(hwnd)
            except Exception as exc:
                log.warning(f"[refresh] 置前尝试失败: {exc!r}")
            if win32gui.GetForegroundWindow() == hwnd:
                return
            time.sleep(0.05)
        raise RuntimeError(f"预约窗口无法置前：{foreground_details()}")

    try:
        comtypes.CoInitializeEx()
        cursor = win32api.GetCursorPos()
        original_fg = win32gui.GetForegroundWindow()

        stage = "窗口查找"
        found: list[int] = []

        def collect(window, _param):
            try:
                title = win32gui.GetWindowText(window)
            except Exception:
                return True
            if title.startswith((ReservationSite.host, f"https://{ReservationSite.host}")):
                found.append(window)
            return True

        win32gui.EnumWindows(collect, None)
        if len(found) != 1:
            raise RuntimeError(f"预约窗口数量={len(found)}，需要唯一窗口")
        hwnd = found[0]
        log_stage()

        stage = "恢复窗口"
        if win32gui.IsIconic(hwnd):
            win32gui.ShowWindow(hwnd, win32con.SW_RESTORE)
            wait_until(lambda: not win32gui.IsIconic(hwnd), 1.0, "窗口恢复超时")
        log_stage()

        stage = "激活窗口"
        activate()
        log_stage()

        stage = "独占输入"
        lock_started = time.monotonic()
        try:
            locked, lock_error = block_input(True)
        except Exception as exc:
            locked, lock_error = False, -1
            log.warning(f"[refresh] BlockInput(True) 异常: {exc!r}")
        if locked:
            log.info("[refresh] 输入独占成功")
        else:
            log.warning(f"[refresh] 输入独占失败（GetLastError={lock_error}），继续刷新")
        log_stage()

        stage = "定位控件"
        if not win32gui.IsWindow(hwnd):
            raise RuntimeError("预约窗口在操作期间被重建或销毁")
        window = UIAElementInfo(hwnd)
        iuia = IUIA()
        scope = iuia.tree_scope["descendants"]
        search_condition = iuia.build_condition(
            title=ReservationSite.search_title, control_type="Edit")
        nav_condition = iuia.build_condition(
            title=ReservationSite.nav_title, control_type="Text")

        def page_ready() -> bool:
            try:
                return (window.element.FindFirst(scope, search_condition) is not None
                        and window.element.FindFirst(scope, nav_condition) is not None)
            except (comtypes.COMError, ValueError):
                return False

        def nav_targets() -> list:
            try:
                elements = window.descendants(
                    title=ReservationSite.nav_title, control_type="Text")
            except (comtypes.COMError, ValueError):
                return []
            targets = []
            for element in elements:
                try:
                    if not element.enabled or not element.visible:
                        continue
                    get_elem_interface(element.element, "Invoke")
                    targets.append(element)
                except (NoPatternInterfaceError, comtypes.COMError, ValueError):
                    continue
            return targets

        end = time.monotonic() + min(2.0, remaining())
        while True:
            targets = nav_targets()
            if len(targets) == 1:
                target = targets[0]
                break
            if time.monotonic() >= end:
                raise RuntimeError(f"导航控件数量={len(targets)}，无法唯一定位")
            time.sleep(0.02)
        rect = target.rectangle
        if rect.right <= rect.left or rect.bottom <= rect.top:
            raise RuntimeError(f"导航控件坐标无效: "
                               f"({rect.left},{rect.top})-({rect.right},{rect.bottom})")
        log_stage()

        stage = "点击导航"
        activate()
        click_x = (rect.left + rect.right) // 2
        click_y = (rect.top + rect.bottom) // 2
        input_attempted = True
        if not send_click(click_x, click_y):
            raise RuntimeError("SendInput 发送鼠标点击失败")
        log.info(f"[refresh] 已点击「{ReservationSite.nav_title}」"
                 f"({click_x},{click_y})")
        if win32gui.GetForegroundWindow() != hwnd:
            log.warning(f"[refresh] 点击后前台被抢占：{foreground_details()}")
        log_stage()

        stage = "确认页面"
        wait_until(page_ready, 3.0, "点击后未返回场馆列表")
        log_stage()

        stage = "发送 Ctrl+R"
        activate()
        input_attempted = True
        if not send_ctrl_r():
            raise RuntimeError("SendInput 发送 Ctrl+R 失败")
        sent = True
        time.sleep(0.3)
        log.info(f"[refresh] 已发送 Ctrl+R（前台 HWND={win32gui.GetForegroundWindow()}）")
        if win32gui.GetForegroundWindow() != hwnd:
            log.warning(f"[refresh] 发送 Ctrl+R 后前台被抢占：{foreground_details()}")
        log_stage()
    except RuntimeError as exc:
        log.warning(f"[refresh] 中止于「{stage}」：{exc}"
                    f"（累计 {(time.monotonic() - started) * 1000:.0f}ms）")
    except Exception as exc:
        log.critical(f"[refresh] 中止于「{stage}」：{type(exc).__name__}: {exc!r}\n"
                     f"{traceback.format_exc()}")
    finally:
        try:
            if win32gui.IsWindow(hwnd) and not win32gui.IsIconic(hwnd):
                win32gui.ShowWindow(hwnd, win32con.SW_MINIMIZE)
        except Exception as exc:
            log.warning(f"[refresh] 最小化预约窗口失败: {exc!r}")
        if input_attempted:
            release_inputs()
        if locked:
            try:
                released, release_error = block_input(False)
            except Exception as exc:
                released, release_error = False, -1
                log.warning(f"[refresh] BlockInput(False) 异常: {exc!r}")
            if released:
                log.info(f"[refresh] 输入独占已释放"
                         f"（持续 {(time.monotonic() - lock_started) * 1000:.0f}ms）")
            else:
                log.critical(f"[refresh] 输入独占释放失败（GetLastError={release_error}）；"
                             "worker 退出时 Windows 会恢复，或按 Ctrl+Alt+Del")
        if original_fg and original_fg != hwnd and win32gui.IsWindow(original_fg):
            try:
                HwndWrapper(original_fg).set_focus()
                if win32gui.GetForegroundWindow() != original_fg:
                    log.warning(f"[refresh] 原前台窗口未能恢复: HWND={original_fg}")
            except Exception as exc:
                log.warning(f"[refresh] 恢复原前台失败: {exc!r}")
        if cursor is not None:
            try:
                win32api.SetCursorPos(cursor)
            except Exception as exc:
                log.warning(f"[refresh] 恢复鼠标位置失败: {exc!r}")
        log.info(f"[refresh] 窗口操作总耗时 {(time.monotonic() - started) * 1000:.0f}ms"
                 f"（结果={'已发送 Ctrl+R' if sent else '未发送 Ctrl+R'}）")
        try:
            comtypes.CoUninitialize()
        except Exception:
            pass
    return sent


async def refresh() -> bool:
    """请求一次窗口刷新；同一时刻最多一个窗口操作。"""
    global _worker
    with _worker_lock:
        if _worker is not None and _worker.is_alive():
            log.warning("[refresh] 上一次窗口操作仍在进行，跳过本次刷新")
            return False
        outcome: dict = {}

        def work() -> None:
            try:
                outcome["sent"] = _refresh()
            except Exception:
                log.exception("[refresh] 窗口操作异常")
                outcome["sent"] = False

        _worker = threading.Thread(target=work, name="window-refresh", daemon=True)
        worker = _worker
        started = time.monotonic()
        worker.start()

    try:
        # 超时后不取消线程：继续保留它的存活状态，直到它自行退出。
        while worker.is_alive() and time.monotonic() - started < WINDOW_REFRESH_BUDGET_SEC:
            await asyncio.sleep(0.05)
    finally:
        with _worker_lock:
            if _worker is worker and not worker.is_alive():
                _worker = None

    if worker.is_alive():
        log.warning("[refresh] 窗口操作超过 %.0fs 未返回", WINDOW_REFRESH_BUDGET_SEC)
        return False
    sent = bool(outcome.get("sent"))
    log.info("[refresh] 窗口操作完成 sent=%s (%.0fms)", sent, (time.monotonic() - started) * 1000)
    return sent
