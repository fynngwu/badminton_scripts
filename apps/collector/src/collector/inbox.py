"""采集端进程内的凭证接收端。

    mitmdump 子进程捕获到的凭证仍经本地回环 POST 投递。采集端主进程只保留最新
    凭证，并用一个等待中的 Future 通知正在执行的刷新任务。

    - 初始化：投递完整凭证（token + 用户资料），只有还没有凭证时接受。
    - 刷新：投递新 Token，只替换 token 与签发时间，用户资料沿用已捕获的值；
      普通业务请求携带的旧 Token 不会改变已达成的凭证。

    凭证不写入任何配置文件。同一个 Token 重复出现不算新凭证。
"""
from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Event, Thread

from protocol.messages import Credential, UserInfo


log = logging.getLogger("collector")

KIND_INITIAL = "credential"
KIND_TOKEN = "token"


def _parse(body: bytes) -> tuple[str, str, str, UserInfo | None]:
    """投递体 → (kind, token, issued_at, user)。刷新投递不带用户资料。"""
    payload = json.loads(body)
    if not isinstance(payload, dict):
        raise ValueError("投递内容不是 JSON 对象")
    kind = payload.get("kind")
    token = payload.get("token")
    issued_at = payload.get("issued_at")
    if kind not in (KIND_INITIAL, KIND_TOKEN):
        raise ValueError(f"未知投递类型 {kind!r}")
    if not isinstance(token, str) or not token or not isinstance(issued_at, str):
        raise ValueError("token 或 issued_at 无效")
    user = UserInfo.from_dict(payload.get("user")) if kind == KIND_INITIAL else None
    return kind, token, issued_at, user


class _Handler(BaseHTTPRequestHandler):
    def do_POST(self) -> None:  # noqa: N802
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length) if length else b"{}"
        try:
            kind, token, issued_at, user = _parse(body)
        except (ValueError, KeyError) as invalid:
            log.warning("[TOKEN] 投递数据无效: %s", invalid)
            self.send_response(400)
            self.end_headers()
            return
        self.server.sink(kind, token, issued_at, user)
        self.send_response(204)
        self.end_headers()

    def log_message(self, format: str, *args) -> None:
        pass


class CredentialInbox:
    """最新凭证与等待新凭证的 Future；投递线程只投递，事件循环负责状态。"""

    def __init__(self, host: str, port: int) -> None:
        self.credential: Credential | None = None
        self.waiter: asyncio.Future[Credential] | None = None
        # 凭证更新回调：由连接层设置，把新凭证直接加入发送队列主动上报。
        self.on_update: Callable[[Credential], None] | None = None
        self._loop = asyncio.get_running_loop()
        self._stopping = Event()
        self._server = ThreadingHTTPServer((host, port), _Handler)
        self._server.sink = self._receive
        self._thread = Thread(target=self._serve, daemon=True)
        self._thread.start()

    def _serve(self) -> None:
        # poll_interval：shutdown() 从事件循环线程调用，serve_forever 必须定期检查停止标志。
        self._server.serve_forever(poll_interval=0.1)

    def _receive(self, kind: str, token: str, issued_at: str,
                 user: UserInfo | None) -> None:
        self._loop.call_soon_threadsafe(self.accept, kind, token, issued_at, user)

    def accept(self, kind: str, token: str, issued_at: str,
               user: UserInfo | None) -> None:
        if kind == KIND_INITIAL:
            if self.credential is not None:
                return
            credential = Credential(token, issued_at, user)
        else:
            if self.credential is None:
                # 还没有完整凭证：刷新投递不含用户资料，必须等初始化完成。
                log.warning("[TOKEN] 初始化尚未完成，忽略新 Token")
                return
            if token == self.credential.token:
                return
            credential = self.credential.with_token(token, issued_at)
        self.credential = credential
        log.info("[TOKEN] 已更新凭证 @ %s", credential.issued_at)
        if self.waiter is not None and not self.waiter.done():
            self.waiter.set_result(credential)
        if self.on_update is not None:
            self.on_update(credential)

    def stop(self) -> None:
        if self._stopping.is_set():
            return
        self._stopping.set()
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=2.0)
