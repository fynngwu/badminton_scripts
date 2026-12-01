"""Serve the Server on one explicit address.

    主服务只需要接受本机浏览器的访问：平台与采集端的通信由主服务主动拨号完成。
    默认只监听回环地址；需要远程查看页面时，用 --host 明确指定一个地址。
    监听地址在启动时一次确定，不对来源地址做额外判断。
"""
from __future__ import annotations

import logging
import socket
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


def run(app: ASGIApp, host: str = LOOPBACK, port: int = 8000) -> None:
    # 使用 socket 的实际地址，不信任任何转发头。
    server = uvicorn.Server(uvicorn.Config(app, proxy_headers=False))
    with ExitStack() as stack:
        listener = stack.enter_context(_listener(host, port))
        log.info("Server UI: http://%s:%d/", host, port)
        if host != LOOPBACK:
            log.warning("Server 监听在 %s：除本机浏览器外，能访问该地址的设备也能操作页面", host)
        server.run(sockets=[listener])
