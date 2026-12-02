"""Serve the Server on one explicit address.

    主服务只需要接受本机浏览器的访问：平台与采集端的通信由主服务主动拨号完成。
    默认只监听回环地址；需要远程查看页面时，用 --host 明确指定一个地址。
    监听地址在启动时一次确定，不对来源地址做额外判断。
"""
from __future__ import annotations

import asyncio
import logging
import socket
import threading
import webbrowser
from contextlib import ExitStack

import uvicorn
from starlette.types import ASGIApp


LOOPBACK = "127.0.0.1"
log = logging.getLogger("uvicorn.error")


def _listener(host: str, port: int) -> socket.socket:
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
    else:
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    listener.bind((host, port))
    return listener


class _BrowserServer(uvicorn.Server):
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
        from server.engine import engine

        if engine.link.config.configured:
            try:
                await asyncio.wait_for(
                    engine.initialization_finished.wait(), timeout=25)
            except TimeoutError:
                log.warning("初始化等待超时，打开页面供手动处理")

        if not self.should_exit:
            threading.Thread(
                target=webbrowser.open, args=(url,), daemon=True
            ).start()


def run(app: ASGIApp, host: str = LOOPBACK, port: int = 8000,
        open_browser: bool = False) -> None:
    # 使用 socket 的实际地址，不信任任何转发头。
    server_type = _BrowserServer if open_browser else uvicorn.Server
    server = server_type(uvicorn.Config(
        app, host=host, port=port, proxy_headers=False))
    with ExitStack() as stack:
        listener = stack.enter_context(_listener(host, port))
        log.info("Server UI: http://%s:%d/", host, port)
        if host != LOOPBACK:
            log.warning("Server 监听在 %s：除本机浏览器外，能访问该地址的设备也能操作页面", host)
        server.run(sockets=[listener])
