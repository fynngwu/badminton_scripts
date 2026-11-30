from __future__ import annotations

import time
import traceback
from dataclasses import dataclass

import comtypes
import win32api
import win32con
import win32gui
from pywinauto.uia_defines import IUIA, NoPatternInterfaceError, get_elem_interface
from pywinauto.uia_element_info import UIAElementInfo

from win_input import (activate, block_input, emit, foreground_details,
                       keyboard_focus, send_click, send_ctrl_r)


class _Stop(Exception):
    pass


@dataclass
class _State:
    host: str
    nav_title: str
    search_title: str
    started: float
    deadline: float
    stage: str = "初始化"
    stage_started: float = 0.0
    hwnd: int = 0
    cursor: tuple[int, int] | None = None
    original_fg: int = 0
    locked: bool = False
    lock_started: float = 0.0
    sent: bool = False
    com_initialized: bool = False
    release_ok: bool | None = None
    window: object | None = None
    iuia: object | None = None
    scope: int = 0
    search_cond: object | None = None
    nav_cond: object | None = None
    box: object | None = None


def _new_state(host: str, nav: str, search: str, timeout: float) -> _State:
    started = time.monotonic()
    return _State(host, nav, search, started, started + timeout, stage_started=started)


def _mark(state: _State, name: str) -> None:
    now = time.monotonic()
    emit("INFO", f"[refresh] {name}耗时 {(now - state.stage_started) * 1000:.0f}ms"
                 f"（累计 {(now - state.started) * 1000:.0f}ms）")
    state.stage_started = now


def _stop(reason: str):
    raise _Stop(reason)


def _time_left(state: _State) -> float:
    return max(0.0, state.deadline - time.monotonic())


def _expired(state: _State) -> None:
    if time.monotonic() >= state.deadline:
        _stop("独占输入 5s 硬超时" if state.locked else "窗口操作 5s 超时")


def _focus_state(state: _State) -> tuple[int, bool]:
    try:
        return keyboard_focus(state.hwnd)
    except Exception as exc:
        emit("WARNING", f"[refresh] 读取原生键盘焦点失败: {exc!r}")
        return 0, False


def _prepare(state: _State) -> None:
    comtypes.CoInitializeEx()
    state.com_initialized = True
    state.cursor = win32api.GetCursorPos()
    state.original_fg = win32gui.GetForegroundWindow()


def _locate_window(state: _State) -> None:
    state.stage = "窗口查找"
    found: list[int] = []

    def collect(window: int, _param) -> bool:
        try:
            title = win32gui.GetWindowText(window)
        except Exception:
            return True
        if title.startswith((state.host, f"https://{state.host}")):
            found.append(window)
        return True

    win32gui.EnumWindows(collect, None)
    if len(found) != 1:
        _stop(f"Win32 匹配预约窗口数量={len(found)}，需要唯一窗口")
    state.hwnd = found[0]
    _mark(state, "窗口查找")


def _lock(state: _State) -> None:
    state.stage = "独占输入"
    state.lock_started = time.monotonic()
    try:
        state.locked, lock_error = block_input(True)
    except Exception as exc:
        state.locked, lock_error = False, -1
        emit("WARNING", f"[refresh] BlockInput 调用异常: {exc!r}")
    if state.locked:
        emit("INFO", f"[refresh] 输入独占成功（耗时 {(time.monotonic() - state.lock_started) * 1000:.0f}ms）")
    else:
        emit("WARNING", f"[refresh] 输入独占失败（耗时 {(time.monotonic() - state.lock_started) * 1000:.0f}ms，"
                        f"GetLastError={lock_error}），继续原有刷新方式")
    _mark(state, "独占输入")
    _expired(state)
    if not win32gui.IsWindow(state.hwnd):
        _stop("预约窗口在操作期间被重建或销毁")


def _restore_window(state: _State) -> None:
    state.stage = "恢复窗口"
    if win32gui.IsIconic(state.hwnd):
        win32gui.ShowWindow(state.hwnd, win32con.SW_RESTORE)
        end = time.monotonic() + min(1.0, _time_left(state))
        while win32gui.IsIconic(state.hwnd):
            if time.monotonic() >= end:
                _stop("窗口恢复超时")
            time.sleep(0.01)
    _mark(state, "窗口恢复")
    state.stage = "置前窗口"
    _expired(state)
    if not activate(state.hwnd, "点击", state.cursor, min(0.8, _time_left(state))):
        _stop("预约窗口无法置前")
    _mark(state, "窗口聚焦")


def _prepare_uia(state: _State) -> None:
    state.stage = "定位控件"
    _expired(state)
    state.window = UIAElementInfo(state.hwnd)
    state.iuia = IUIA()
    state.scope = state.iuia.tree_scope["descendants"]
    state.search_cond = state.iuia.build_condition(name=state.search_title, control_type="Edit")
    state.nav_cond = state.iuia.build_condition(name=state.nav_title, control_type="Text")


def _find_first(state: _State, condition):
    try:
        raw = state.window.element.FindFirst(state.scope, condition)
        return UIAElementInfo(raw) if raw else None
    except (comtypes.COMError, ValueError):
        return None


def _navigation(state: _State):
    try:
        elements = state.window.descendants(name=state.nav_title, control_type="Text")
    except (comtypes.COMError, ValueError):
        return []
    targets = []
    for el in elements:
        try:
            if not el.enabled or not el.visible:
                continue
            get_elem_interface(el.element, "Invoke")
        except NoPatternInterfaceError:
            continue
        except (comtypes.COMError, ValueError):
            continue
        targets.append(el)
    return targets


def _nav_target(state: _State):
    end = time.monotonic() + min(2.0, _time_left(state))
    while True:
        targets = _navigation(state)
        if len(targets) == 1:
            return targets[0]
        if time.monotonic() >= end:
            _stop(f"导航控件数量={len(targets)}，无法唯一定位")
        time.sleep(0.02)


def _click_navigation(state: _State) -> None:
    target = _nav_target(state)
    rect = target.rectangle
    if rect.right <= rect.left or rect.bottom <= rect.top:
        _stop(f"导航控件坐标无效: ({rect.left},{rect.top})-({rect.right},{rect.bottom})")
    click_x = (rect.left + rect.right) // 2
    click_y = (rect.top + rect.bottom) // 2
    _mark(state, "控件定位")
    state.stage = "点击场地预约"
    _expired(state)
    if win32gui.GetForegroundWindow() != state.hwnd:
        if not activate(state.hwnd, "点击", state.cursor, min(0.8, _time_left(state))):
            _stop("点击前预约窗口失焦，且无法重新置前")
    if not send_click(click_x, click_y):
        _stop("SendInput 发送鼠标点击失败")
    emit("INFO", f"[refresh] 已点击「{state.nav_title}」导航控件 ({click_x},{click_y})")
    if win32gui.GetForegroundWindow() != state.hwnd:
        emit("WARNING", f"[refresh] 点击后前台被抢占: {foreground_details()}")
    _mark(state, "点击")


def _confirm_page(state: _State) -> None:
    state.stage = "确认场馆列表"
    end = time.monotonic() + min(3.0, _time_left(state))
    while True:
        state.box = _find_first(state, state.search_cond)
        if state.box is not None and _find_first(state, state.nav_cond) is not None:
            break
        if time.monotonic() >= end:
            _stop("点击后未返回场馆列表")
        time.sleep(0.02)
    _mark(state, "页面确认")


def _focus_ready(state: _State) -> bool:
    _, inside = _focus_state(state)
    return win32gui.GetForegroundWindow() == state.hwnd and inside


def _click_search_box(state: _State) -> None:
    if win32gui.GetForegroundWindow() != state.hwnd:
        if not activate(state.hwnd, "刷新", state.cursor, min(0.8, _time_left(state))):
            _stop("重新置前预约窗口失败")
        if _focus_ready(state):
            return
    state.box = _find_first(state, state.search_cond)
    try:
        rect = state.box.rectangle if state.box is not None else None
    except Exception:
        rect = None
    if rect is None or rect.right <= rect.left or rect.bottom <= rect.top:
        emit("WARNING", "[refresh] 搜索框坐标无效，无法重建网页焦点")
        return
    if not send_click((rect.left + rect.right) // 2, (rect.top + rect.bottom) // 2):
        emit("WARNING", "[refresh] SendInput 发送搜索框点击失败")
        return
    emit("INFO", "[refresh] 已点击场馆搜索框，尝试恢复网页键盘焦点")
    if _focus_ready(state):
        emit("INFO", "[refresh] 网页键盘焦点已恢复")


def _ensure_focus(state: _State) -> None:
    state.stage = "确认输入焦点"
    _expired(state)
    if _focus_ready(state):
        focus, _ = _focus_state(state)
        emit("INFO", f"[refresh] 网页键盘焦点已确认 HWND={focus}")
    else:
        focus, inside = _focus_state(state)
        emit("INFO", f"[refresh] 网页焦点未就绪: {foreground_details()}；"
                     f"原生键盘焦点 HWND={focus}（属于目标={inside}）")
        _click_search_box(state)
    if win32gui.GetForegroundWindow() != state.hwnd:
        _stop("尝试恢复网页焦点后预约窗口再次失焦")
    _mark(state, "输入焦点")


def _send_refresh(state: _State) -> None:
    state.stage = "发送 Ctrl+R"
    _expired(state)
    if win32gui.GetForegroundWindow() != state.hwnd:
        _stop("发送 Ctrl+R 前预约窗口失焦")
    focus, inside = _focus_state(state)
    if not inside:
        emit("INFO", f"[refresh] 原生键盘焦点未确认（HWND={focus}），前台正确，仍发送 Ctrl+R")
    if not send_ctrl_r():
        _stop("SendInput 发送 Ctrl+R 失败")
    state.sent = True
    emit("INFO", f"[refresh] 已发送 Ctrl+R（前台 HWND={win32gui.GetForegroundWindow()}，键盘焦点 HWND={focus}）")
    if win32gui.GetForegroundWindow() != state.hwnd:
        emit("WARNING", f"[refresh] 发送 Ctrl+R 后前台被抢占: {foreground_details()}")
    _mark(state, "发送快捷键")


def _minimize(state: _State) -> None:
    if not state.hwnd:
        return
    try:
        if win32gui.IsWindow(state.hwnd) and not win32gui.IsIconic(state.hwnd):
            win32gui.ShowWindow(state.hwnd, win32con.SW_MINIMIZE)
    except Exception as exc:
        emit("WARNING", f"[refresh] 预约窗口最小化失败: {exc!r}")


def _restore_foreground(state: _State) -> None:
    if not state.original_fg or state.original_fg == state.hwnd:
        return
    try:
        if not win32gui.IsWindow(state.original_fg):
            return
        if not activate(state.original_fg, "恢复原前台", state.cursor, 0.2):
            emit("WARNING", f"[refresh] 原前台窗口未能恢复: HWND={state.original_fg}")
    except Exception as exc:
        emit("WARNING", f"[refresh] 恢复原前台失败: {exc!r}")


def _release_input(state: _State) -> None:
    if not state.locked:
        return
    try:
        released, error = block_input(False)
    except Exception as exc:
        released, error = False, -1
        emit("WARNING", f"[refresh] BlockInput(False) 异常: {exc!r}")
    state.release_ok = released
    if released:
        emit("INFO", f"[refresh] 输入独占已释放（持续 {(time.monotonic() - state.lock_started) * 1000:.0f}ms）")
    else:
        emit("CRITICAL", f"[refresh] 输入独占释放失败（GetLastError={error}）；"
                         "进程退出时 Windows 会自动释放，或按 Ctrl+Alt+Del 紧急解锁")


def _cleanup(state: _State) -> None:
    _minimize(state)
    _restore_foreground(state)
    try:
        if state.cursor is not None:
            win32api.SetCursorPos(state.cursor)
    except Exception as exc:
        emit("WARNING", f"[refresh] 恢复鼠标位置失败: {exc!r}")
    _release_input(state)
    emit("INFO", f"[refresh] 窗口操作总耗时 {(time.monotonic() - state.started) * 1000:.0f}ms"
                 f"（结果={'已发送 Ctrl+R' if state.sent else '未发送 Ctrl+R'}，最后阶段={state.stage}）")
    if state.com_initialized:
        try:
            comtypes.CoUninitialize()
        except Exception:
            pass


_STEPS = (_prepare, _locate_window, _lock, _restore_window, _prepare_uia,
          _click_navigation, _confirm_page, _ensure_focus, _send_refresh)


def refresh(host: str, nav: str, search: str, timeout: float) -> dict:
    state = _new_state(host, nav, search, timeout)
    try:
        for step in _STEPS:
            step(state)
    except _Stop as exc:
        emit("WARNING", f"[refresh] 中止于「{state.stage}」：{exc}"
                        f"（累计 {(time.monotonic() - state.started) * 1000:.0f}ms）")
    except Exception as exc:
        emit("CRITICAL", f"[refresh] 中止于「{state.stage}」：{type(exc).__name__}: {exc!r}\n"
                         f"{traceback.format_exc()}")
    finally:
        _cleanup(state)
    return {"sent": state.sent, "stage": state.stage,
            "release_ok": state.release_ok,
            "elapsed_ms": (time.monotonic() - state.started) * 1000}
