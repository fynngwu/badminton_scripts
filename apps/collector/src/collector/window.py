"""向企业微信预约窗口后台投递 F5，凭证获取结果由 Device 判断。"""

import logging

import win32con
import win32gui

from protocol.messages import ReservationSite

log = logging.getLogger("collector")


async def refresh() -> bool:
    """按下与抬起消息均投递成功时返回 True，不等待网页加载。"""
    windows: list[int] = []
    prefixes = (ReservationSite.host, f"https://{ReservationSite.host}")

    def collect(hwnd, _):
        if win32gui.GetWindowText(hwnd).startswith(prefixes):
            windows.append(hwnd)
        return True

    try:
        win32gui.EnumWindows(collect, None)
        if len(windows) != 1:
            log.warning("[refresh] 需要唯一预约窗口，找到 %d 个", len(windows))
            return False

        # 企业微信在这层容器处理 F5，直接投递给 Chromium 渲染窗口无效。
        webview = win32gui.FindWindowEx(windows[0], 0, "OpenAPIWebViewWindow", None)
        if not webview:
            log.warning("[refresh] 未找到预约窗口的 OpenAPIWebViewWindow")
            return False

        # F5 扫描码为 0x3F，重复次数为 1，抬键时置位第 30、31 位。
        win32gui.PostMessage(webview, win32con.WM_KEYDOWN, win32con.VK_F5, 0x003F0001)
        win32gui.PostMessage(webview, win32con.WM_KEYUP, win32con.VK_F5, 0xC03F0001)
    except win32gui.error as exc:
        log.warning("[refresh] 后台 F5 投递失败：%s", exc)
        return False

    log.info("[refresh] 已投递后台 F5")
    return True
