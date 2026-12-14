"""Serve the Server on one explicit address.

    主服务只需要接受本机浏览器的访问：平台与采集端的通信由主服务主动拨号完成。
    默认只监听回环地址；需要远程查看页面时，用 --host 明确指定一个地址。
    监听地址在启动时一次确定，不对来源地址做额外判断。
"""
from __future__ import annotations

import asyncio
import sys
import time
import logging
import socket
import threading
import webbrowser

import uvicorn
from starlette.types import ASGIApp


LOOPBACK = "127.0.0.1"
log = logging.getLogger("uvicorn.error")


def _listener(host: str, port: int) -> socket.socket:
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            listener.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        else:
            listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        listener.bind((host, port))
    except OSError:
        listener.close()
        raise
    return listener


class _TrayServer(uvicorn.Server):
    async def on_tick(self, counter: int) -> bool:
        if counter % 5 == 0:
            state = self.config.app.state
            if (state.session / "stop").exists():
                self.should_exit = state.stopping = True
                state.changed()
            elif state.device.snapshot()["status"] != "offline":
                ready = state.session / "server.ready"
                if not ready.exists():
                    ready.touch()
        return await super().on_tick(counter)


class _BrowserServer(uvicorn.Server):
    def __init__(self, config, initialized: asyncio.Event | None):
        super().__init__(config)
        self.initialized = initialized

    async def startup(self, sockets=None):
        await super().startup(sockets=sockets)
        if self.started and not self.should_exit:
            host = self.config.host
            if host == "0.0.0.0":
                host = LOOPBACK
            url = f"http://{host}:{self.config.port}/"
            self._browser_task = asyncio.create_task(
                self._open_when_initialized(url))

    async def _open_when_initialized(self, url):
        if self.initialized is not None:
            try:
                await asyncio.wait_for(self.initialized.wait(), timeout=25)
            except TimeoutError:
                log.warning("初始化等待超时，打开页面供手动处理")

        if not self.should_exit:
            threading.Thread(
                target=_open_browser, args=(url,), daemon=True
            ).start()


def _open_browser(url):
    webbrowser.open(url, new=2, autoraise=True)
    if sys.platform != "win32":
        return

    import ctypes
    from ctypes import wintypes

    user32 = ctypes.windll.user32
    callback = ctypes.WINFUNCTYPE(
        wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

    user32.GetForegroundWindow.restype = wintypes.HWND
    user32.EnumWindows.argtypes = [callback, wintypes.LPARAM]
    user32.GetWindowTextW.argtypes = [
        wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    for fn in (user32.IsWindowVisible, user32.IsIconic,
               user32.SetForegroundWindow):
        fn.argtypes = [wintypes.HWND]
    user32.ShowWindowAsync.argtypes = [
        wintypes.HWND, ctypes.c_int]

    deadline = time.monotonic() + 3
    while time.monotonic() < deadline:
        windows = []

        @callback
        def collect(hwnd, _):
            title = ctypes.create_unicode_buffer(512)
            user32.GetWindowTextW(hwnd, title, len(title))
            if (user32.IsWindowVisible(hwnd)
                    and title.value.startswith("场馆预约助手")):
                windows.append(hwnd)
            return True

        user32.EnumWindows(collect, 0)
        if windows:
            if user32.GetForegroundWindow() in windows:
                return
            hwnd = windows[0]
            if user32.IsIconic(hwnd):
                user32.ShowWindowAsync(hwnd, 9)
            user32.SetForegroundWindow(hwnd)
        time.sleep(0.1)

    log.warning("浏览器已打开，但未能确认面板取得前台焦点")


def run(app: ASGIApp, host: str = LOOPBACK, port: int = 8000,
        open_browser: bool = False, initialized: asyncio.Event | None = None) -> None:
    # 使用 socket 的实际地址，不信任任何转发头。
    config = uvicorn.Config(app, host=host, port=port, proxy_headers=False)
    if app.state.session:
        server = _TrayServer(config)
    else:
        server = _BrowserServer(config, initialized) if open_browser else uvicorn.Server(config)
    with _listener(host, port) as listener:
        log.info("Server UI: http://%s:%d/", host, port)
        if host != LOOPBACK:
            log.warning("Server 监听在 %s：除本机浏览器外，能访问该地址的设备也能操作页面", host)
        server.run(sockets=[listener])
