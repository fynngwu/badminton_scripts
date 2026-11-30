"""采集端连接与凭证接收。

    主服务只消费经过授权的凭证更新：它不知道窗口操作与 mitmproxy 的存在，
    也不保存采集端的任何配置。凭证的唯一写入入口在这里。
"""
from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass, field

from protocol.messages import Credential


log = logging.getLogger("court")


@dataclass
class CredentialStore:
    token: str = ""
    issued_at: str = ""
    _listeners: list = field(default_factory=list)

    def update(self, credential: Credential, source: str) -> bool:
        if credential.token == self.token:
            return False
        self.token = credential.token
        self.issued_at = credential.issued_at
        log.info("凭证已更新（来源 %s）：%s...", source, credential.token[:8])
        for listener in self._listeners:
            listener()
        return True

    def preview(self) -> str:
        return f"{self.token[:8]}..." if self.token else ""


class CollectorLink:
    """采集端的连接状态与刷新请求。"""

    def __init__(self, store: CredentialStore, default_wait: float = 5.0,
                 default_rounds: int = 3) -> None:
        self.store = store
        self.default_wait = default_wait
        self.default_rounds = default_rounds
        self.connected = False
        self.device = ""
        self.last_seen = 0.0
        self._pending: dict[str, asyncio.Future] = {}
        self._sender = None

    def attach(self, sender) -> None:
        self._sender = sender

    def mark_connected(self, device: str) -> None:
        self.connected = True
        self.device = device
        self.last_seen = time.time()
        log.info("采集端已连接：%s", device)

    def mark_disconnected(self) -> None:
        if not self.connected:
            return
        self.connected = False
        self.last_seen = time.time()
        for future in self._pending.values():
            if not future.done():
                future.set_result(False)
        self._pending.clear()
        log.warning("采集端已断开：%s", self.device)

    def state(self) -> dict:
        return {"connected": self.connected, "device": self.device,
                "token_set": bool(self.store.token), "token_preview": self.store.preview(),
                "issued_at": self.store.issued_at}

    async def request_refresh(self, wait: float | None = None,
                              rounds: int | None = None) -> dict:
        if not self.connected or self._sender is None:
            return {"ok": False, "msg": "采集端未连接"}
        wait = self.default_wait if wait is None else wait
        rounds = self.default_rounds if rounds is None else rounds
        request_id = f"refresh-{int(time.time() * 1000)}"
        future: asyncio.Future = asyncio.get_running_loop().create_future()
        self._pending[request_id] = future
        started = time.monotonic()
        await self._sender(request_id, wait, rounds)
        try:
            resolved = await asyncio.wait_for(future, timeout=wait * rounds + 5.0)
        except asyncio.TimeoutError:
            log.warning("采集端刷新超时：%s", request_id)
            return {"ok": False, "msg": "采集端刷新超时"}
        finally:
            self._pending.pop(request_id, None)
        elapsed_ms = int((time.monotonic() - started) * 1000)
        if not resolved:
            return {"ok": False, "msg": "刷新失败，采集端未捕获新凭证", "elapsed_ms": elapsed_ms}
        return {"ok": True, "msg": "Token 已更新", "token_preview": self.store.preview(),
                "elapsed_ms": elapsed_ms}

    def resolve(self, request_id: str, ok: bool) -> None:
        future = self._pending.get(request_id)
        if future is not None and not future.done():
            future.set_result(ok)
