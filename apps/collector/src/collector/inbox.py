"""采集端进程内的凭证接收端。

    mitmproxy 插件在 mitmdump 子进程里运行，捕获到的完整凭证（token + 用户资料）
    经本地回环投递，由采集端主进程持有并通过设备通道上报。凭证不写入任何配置文件。

    投递线程只入队，异步侧逐条取出。同一会话（token + 用户资料）即使被重复投递也
    只保留一份，不会唤醒等待中的刷新请求；Token 或账号身份变化都算新凭证。
"""
from __future__ import annotations

import asyncio
import json
import logging
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Event, Thread

from protocol.messages import Credential


log = logging.getLogger("collector")


def _same_session(credential: Credential, other: Credential | None) -> bool:
    """同一会话：Token 与账号身份都相同。Token 相同但身份变化必须按新凭证处理。"""
    return (other is not None and credential.token == other.token
            and credential.user == other.user)


class _Handler(BaseHTTPRequestHandler):
    def do_POST(self) -> None:  # noqa: N802
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length) if length else b"{}"
        try:
            credential = Credential.from_dict(json.loads(body))
        except (ValueError, KeyError) as invalid:
            log.warning("[TOKEN] 投递数据无效: %s", invalid)
            self.send_response(400)
            self.end_headers()
            return
        self.server.sink(credential)
        self.send_response(204)
        self.end_headers()

    def log_message(self, format: str, *args) -> None:
        pass


class CredentialInbox:
    def __init__(self, host: str, port: int) -> None:
        self.credential: Credential | None = None
        self.reported: Credential | None = None
        self._received: asyncio.Queue[Credential] = asyncio.Queue()
        self._loop = asyncio.get_running_loop()
        self._stopping = Event()
        self._server = ThreadingHTTPServer((host, port), _Handler)
        self._server.sink = self._receive
        self._thread = Thread(target=self._serve, daemon=True)
        self._thread.start()

    def _serve(self) -> None:
        # poll_interval：shutdown() 从事件循环线程调用，serve_forever 必须定期检查停止标志。
        self._server.serve_forever(poll_interval=0.1)

    def _receive(self, credential: Credential) -> None:
        self._loop.call_soon_threadsafe(self._received.put_nowait, credential)

    def pending(self) -> Credential | None:
        """空闲时消费本地投递，只上报最新的未发送凭证。"""
        while not self._received.empty():
            self._accept(self._received.get_nowait())
        if self.credential is None or _same_session(self.credential, self.reported):
            return None
        return self.credential

    def mark_reported(self, credential: Credential) -> None:
        self.reported = credential
        log.info("[TOKEN] 已上报凭证 @ %s", credential.issued_at)

    async def wait_for_change(self, timeout: float) -> Credential | None:
        deadline = self._loop.time() + timeout
        while True:
            remain = deadline - self._loop.time()
            if remain <= 0:
                return None
            try:
                credential = await asyncio.wait_for(self._received.get(), timeout=remain)
            except asyncio.TimeoutError:
                return None
            if self._accept(credential):
                return credential

    def _accept(self, credential: Credential) -> bool:
        if self.credential is not None and _same_session(credential, self.credential):
            return False
        self.credential = credential
        log.info("[TOKEN] 捕获新凭证 @ %s", credential.issued_at)
        return True

    def stop(self) -> None:
        if self._stopping.is_set():
            return
        self._stopping.set()
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=2.0)
