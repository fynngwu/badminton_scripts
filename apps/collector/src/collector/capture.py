"""采集端进程内的凭证接收端。

    mitmdump 子进程捕获到的凭证经本地回环 POST 投递到这里（127.0.0.1:8765），再由
    事件循环交给 Collector.accept。本模块只做"外部 JSON → 凭证更新 → 交给事件循环"，
    不保存凭证、不判断初始化状态，也不管理刷新任务。

    - 初始化：投递完整凭证（token + 用户资料）。
    - Token 更新：投递新 Token，用户资料由 Collector 沿用已捕获的值。
"""
from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread

from protocol.messages import Credential


log = logging.getLogger("collector")

KIND_CREDENTIAL = "credential"
KIND_TOKEN = "token"
# 事件循环一侧完成一次投递的最长时间；等待比 Collector 的发送超时多 2 秒。
RECEIVE_TIMEOUT = 7.0


@dataclass(frozen=True)
class TokenUpdate:
    """平台重新签发 Token：只更新 token 与签发时间，用户资料沿用已捕获的值。"""

    token: str
    issued_at: str


CredentialUpdate = Credential | TokenUpdate


def parse_update(body: bytes) -> CredentialUpdate:
    """投递体 → 凭证更新；投递体来自另一个进程，在这里集中校验。"""
    payload = json.loads(body)
    if not isinstance(payload, dict):
        raise ValueError("投递内容不是 JSON 对象")
    kind = payload.get("kind")
    if kind == KIND_CREDENTIAL:
        return Credential.from_dict(payload)
    token = payload.get("token")
    issued_at = payload.get("issued_at")
    if kind != KIND_TOKEN or not isinstance(token, str) or not token \
            or not isinstance(issued_at, str):
        raise ValueError(f"未知投递类型或字段无效：kind={kind!r}")
    return TokenUpdate(token, issued_at)


class Capture:
    """把 mitmdump 投递的凭证交给 Collector，对外只提供 start 与 stop。"""

    def __init__(self, settings, *, mitm: bool,
                 on_update: Callable[[CredentialUpdate], Awaitable[None]]) -> None:
        self.settings = settings
        self.mitm = mitm
        self.on_update = on_update
        self.loop: asyncio.AbstractEventLoop | None = None
        self.http_server: ThreadingHTTPServer | None = None
        self.http_thread: Thread | None = None

    async def start(self) -> None:
        self.loop = asyncio.get_running_loop()
        try:
            self.start_http_receiver()
        except OSError as exc:
            await self.stop()
            raise SystemExit(f"凭证接收端无法监听 127.0.0.1:{self.settings.inbox_port}：{exc}") from None

    async def stop(self) -> None:
        await self.stop_http_receiver()

    # ── 本地 HTTP 接收 ─────────────────────────────────────
    def start_http_receiver(self) -> None:
        """在守护线程里监听回环端口；每个 POST 交回事件循环处理。"""
        server = _Receiver(("127.0.0.1", self.settings.inbox_port), _Handler)
        server.receive = self.receive
        thread = Thread(target=server.serve_forever, args=(0.1,),
                        name="credential-inbox", daemon=True)
        # 端口被占用时 bind 已经抛错；线程启动失败同样在启动阶段暴露。
        thread.start()
        self.http_server = server
        self.http_thread = thread
        log.info("[collector] 凭证接收已就绪：http://127.0.0.1:%d/credential",
                 self.settings.inbox_port)

    async def stop_http_receiver(self) -> None:
        server, thread = self.http_server, self.http_thread
        self.http_server = self.http_thread = None
        if server is None or thread is None:
            return
        # shutdown() 会等到 serve_forever 的下一个 poll 周期才返回：放到线程里执行，
        # 避免阻塞正在等待投递的事件循环。
        await asyncio.to_thread(server.shutdown)
        server.server_close()
        await asyncio.to_thread(thread.join, 2.0)
        log.info("[collector] 凭证接收已停止")

    def receive(self, body: bytes) -> None:
        """HTTP 线程调用：把投递交给事件循环，并等待 Collector 处理完成。"""
        try:
            update = parse_update(body)
        except ValueError as invalid:
            log.warning("[TOKEN] 投递数据无效：%s", invalid)
            raise
        loop = self.loop
        if loop is None:
            raise RuntimeError("采集端尚未启动事件循环")
        future = asyncio.run_coroutine_threadsafe(self.on_update(update), loop)
        future.result(timeout=RECEIVE_TIMEOUT)


class _Receiver(ThreadingHTTPServer):
    # 端口被占用时直接报错，不要悄悄复用别的进程的接收端。
    allow_reuse_address = False
    daemon_threads = True
    receive: Callable[[bytes], None]


class _Handler(BaseHTTPRequestHandler):
    def do_POST(self) -> None:  # noqa: N802
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length) if length else b"{}"
        status = 204
        try:
            self.server.receive(body)
        except (ValueError, RuntimeError, TimeoutError) as failed:
            log.warning("[TOKEN] 投递未被接受：%s", failed)
            status = 400
        self.send_response(status)
        self.end_headers()

    def log_message(self, format: str, *args) -> None:
        pass
