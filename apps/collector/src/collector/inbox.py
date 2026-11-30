"""采集端进程内的凭证接收端。

    mitmproxy 插件在 mitmdump 子进程里运行，捕获到的凭证经本地回环投递，
    由采集端主进程持有并通过设备连接上报。凭证不写入任何配置文件。
"""
from __future__ import annotations

import asyncio
import json
import logging
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread

from protocol.messages import Credential


log = logging.getLogger("collector")


class _Handler(BaseHTTPRequestHandler):
    def do_POST(self) -> None:  # noqa: N802
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length) if length else b"{}"
        try:
            payload = json.loads(body)
            token = str(payload["token"] or "")
            if not token:
                raise ValueError("token 为空")
            self.server.sink(Credential(token=token, issued_at=str(payload["issued_at"])))
        except (ValueError, KeyError) as invalid:
            log.warning("[TOKEN] 投递数据无效: %s", invalid)
            self.send_response(400)
            self.end_headers()
            return
        self.send_response(204)
        self.end_headers()

    def log_message(self, format: str, *args) -> None:
        pass


class CredentialInbox:
    def __init__(self, host: str, port: int) -> None:
        self._server = ThreadingHTTPServer((host, port), _Handler)
        self._server.sink = self._receive
        self.credential: Credential | None = None
        self._changed = asyncio.Event()
        self._loop = asyncio.get_event_loop()
        Thread(target=self._server.serve_forever, daemon=True).start()

    def _receive(self, credential: Credential) -> None:
        self.credential = credential
        self._loop.call_soon_threadsafe(self._changed.set)
        log.info("[TOKEN] 捕获新凭证 %s... @ %s", credential.token[:8], credential.issued_at)

    async def wait_for_change(self, timeout: float) -> Credential | None:
        self._changed.clear()
        try:
            await asyncio.wait_for(self._changed.wait(), timeout=timeout)
        except asyncio.TimeoutError:
            return None
        return self.credential

    def stop(self) -> None:
        self._server.shutdown()
        self._server.server_close()
