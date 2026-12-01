"""Bind the local UI and a read-only Tailnet view without a wildcard listener."""
from __future__ import annotations

import logging
import socket
import subprocess
from contextlib import ExitStack
from ipaddress import IPv4Address, IPv4Network

import uvicorn
from starlette.responses import PlainTextResponse
from starlette.types import ASGIApp, Receive, Scope, Send


LOCAL = "127.0.0.1"
TAILNET = IPv4Network("100.64.0.0/10")
TAILNET_PAGES = {"/", "/favicon.svg", "/api/health", "/api/state", "/api/stream"}
log = logging.getLogger("uvicorn.error")


def _tailnet_address() -> str | None:
    try:
        result = subprocess.run(["tailscale", "ip", "-4"], check=True,
                                capture_output=True, text=True, timeout=3)
        address = IPv4Address(result.stdout.strip())
    except (OSError, subprocess.SubprocessError, ValueError):
        return None
    return str(address) if address in TAILNET else None


class _TailnetView:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] in {"http", "websocket"}:
            server = scope.get("server")
            peer = scope.get("client")
            local = server and server[0] == LOCAL and peer and peer[0] == LOCAL
            if not local:
                if scope["type"] == "websocket":
                    await send({"type": "websocket.close", "code": 1008})
                    return
                path = scope["path"]
                if not (server and server[0] != LOCAL and peer and IPv4Address(peer[0]) in TAILNET
                        and scope["method"] in {"GET", "HEAD"}
                        and (path in TAILNET_PAGES or path.startswith("/assets/"))):
                    await PlainTextResponse("Forbidden", status_code=403)(scope, receive, send)
                    return
        await self.app(scope, receive, send)


def run(app: ASGIApp, port: int, *, tailnet: bool) -> None:
    address = _tailnet_address() if tailnet else None
    # Use the socket's actual peer address instead of forwarded HTTP headers.
    server = uvicorn.Server(uvicorn.Config(_TailnetView(app), proxy_headers=False))
    with ExitStack() as stack:
        sockets = []
        for host in (LOCAL, address) if address else (LOCAL,):
            listener = stack.enter_context(socket.socket(socket.AF_INET, socket.SOCK_STREAM))
            if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
                listener.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            else:
                listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            listener.bind((host, port))
            sockets.append(listener)
        log.info("Local UI: http://%s:%d/", LOCAL, port)
        if address:
            log.info("Read-only Tailnet UI: http://%s:%d/", address, port)
        elif tailnet:
            log.info("No Tailscale IPv4 address available; listening locally only.")
        server.run(sockets=sockets)
