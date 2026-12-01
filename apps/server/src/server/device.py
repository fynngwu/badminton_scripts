"""Server-side Collector connection and in-memory credentials."""
from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import TypedDict
from uuid import uuid4

from fastapi import WebSocket
from starlette.websockets import WebSocketDisconnect

from protocol.messages import (
    WINDOW_REFRESH_BUDGET_SEC, Credential, Envelope, MessageType, refresh_request,
)
from server.structures.job import EventBus


log = logging.getLogger("court")

CLOSE_ALREADY_CONNECTED = 4409
OFFLINE = "采集端未连接，无法获取 Token"
DISCONNECTED = "采集端连接已断开，本次获取 Token 已结束"
REFRESH_BUSY = "采集端正在刷新 Token"


@dataclass
class CredentialStore:
    token: str = ""
    issued_at: str = ""
    _listeners: list[Callable[[], None]] = field(default_factory=list)

    def update(self, credential: Credential, source: str) -> bool:
        if credential.token == self.token:
            return False
        self.token = credential.token
        self.issued_at = credential.issued_at
        log.info("凭证已更新（来源 %s）", source)
        for listener in self._listeners:
            listener()
        return True


class RefreshOutcome(TypedDict):
    ok: bool
    msg: str


@dataclass
class PendingRefresh:
    request_id: str
    outcome: asyncio.Future[RefreshOutcome]
    started: float
    credential_updated: bool = False


class CollectorLink:
    """One active Collector and at most one refresh request."""

    def __init__(self, store: CredentialStore, bus: EventBus, default_wait: float,
                 default_rounds: int = 3) -> None:
        self.store = store
        self.bus = bus
        self.default_wait = default_wait
        self.default_rounds = default_rounds
        self.device = ""
        self._websocket: WebSocket | None = None
        self._pending: PendingRefresh | None = None
        self._last_refresh: RefreshOutcome | None = None

    def state(self) -> dict:
        if self._websocket is None:
            status = "offline"
        elif self._pending is not None:
            status = "refreshing"
        else:
            status = "online"
        return {"status": status, "device": self.device, "token_set": bool(self.store.token),
                "issued_at": self.store.issued_at, "last_refresh": self._last_refresh}

    async def publish_state(self) -> None:
        await self.bus.publish("device.updated", self.state())

    async def handle(self, websocket: WebSocket) -> None:
        if self._websocket is not None:
            log.warning("拒绝第二个采集端连接：已有采集端 %r 在线", self.device)
            await websocket.close(code=CLOSE_ALREADY_CONNECTED)
            return
        peer = websocket.client.host if websocket.client else "?"
        self._websocket = websocket
        self.device = peer
        log.info("采集端已连接：%s", peer)
        try:
            await self.publish_state()
            while True:
                try:
                    envelope = Envelope.from_dict(await websocket.receive_json())
                except ValueError:
                    log.warning("采集端发来无法解析的消息，已忽略")
                    continue
                await self._dispatch(envelope)
        except WebSocketDisconnect as closed:
            if closed.code != 1000:
                log.warning("采集端连接异常断开（code=%s）", closed.code)
        finally:
            self._websocket = None
            self.device = ""
            pending = self._pending
            if pending is None:
                await self.publish_state()
            else:
                outcome: RefreshOutcome = {"ok": False, "msg": DISCONNECTED}
                if not pending.outcome.done():
                    pending.outcome.set_result(outcome)
                elif not pending.outcome.cancelled():
                    outcome = pending.outcome.result()
                await self._finish_refresh(pending, outcome)
            log.info("采集端已断开：%s", peer)

    async def _dispatch(self, envelope: Envelope) -> None:
        payload = envelope.payload
        pending = self._pending
        if envelope.type is MessageType.HELLO:
            name = payload.get("device")
            if isinstance(name, str) and name.strip():
                self.device = name.strip()
                await self.publish_state()
            log.info("采集端握手：%s", self.device)
        elif envelope.type is MessageType.CREDENTIAL_REPORT:
            token, issued_at = payload.get("token"), payload.get("issued_at")
            if isinstance(token, str) and token.strip() and isinstance(issued_at, str):
                if self.store.update(Credential(token, issued_at), "采集端"):
                    if pending is not None:
                        pending.credential_updated = True
                    await self.publish_state()
        elif envelope.type is MessageType.REFRESH_RESULT:
            if pending is None or pending.request_id != envelope.id or pending.outcome.done():
                return
            if payload.get("ok") is True:
                outcome: RefreshOutcome = ({"ok": True, "msg": "Token 已更新"} if pending.credential_updated
                                           else {"ok": False, "msg": "采集端未上报新凭证"})
            else:
                reason = payload.get("reason")
                outcome = {"ok": False, "msg": reason if isinstance(reason, str) and reason
                           else "刷新失败，采集端未捕获新凭证"}
            pending.outcome.set_result(outcome)
        else:
            log.warning("采集端发来主服务不处理的消息：%s", envelope.type)

    async def _finish_refresh(self, pending: PendingRefresh, outcome: RefreshOutcome) -> None:
        if self._pending is not pending:
            return
        self._pending = None
        self._last_refresh = outcome
        elapsed = (time.monotonic() - pending.started) * 1000
        log.log(logging.INFO if outcome["ok"] else logging.WARNING,
                "采集端刷新结束（%s，%.0fms）：%s", pending.request_id, elapsed, outcome["msg"])
        await self.publish_state()

    async def request_refresh(self, wait: float | None, rounds: int | None) -> RefreshOutcome:
        websocket = self._websocket
        if websocket is None:
            return {"ok": False, "msg": OFFLINE}
        wait = self.default_wait if wait is None else wait
        rounds = self.default_rounds if rounds is None else rounds
        pending = PendingRefresh(uuid4().hex, asyncio.get_running_loop().create_future(), time.monotonic())
        self._pending = pending
        outcome: RefreshOutcome = {"ok": False, "msg": "采集端刷新已取消"}
        try:
            await self.publish_state()
            log.info("请求采集端刷新（%s，%d 轮）", pending.request_id, rounds)
            async with asyncio.timeout((wait + WINDOW_REFRESH_BUDGET_SEC) * rounds + 5.0):
                await websocket.send_json(refresh_request(pending.request_id, wait, rounds).to_dict())
                outcome = await pending.outcome
        except TimeoutError:
            outcome = {"ok": False, "msg": "采集端刷新超时"}
        except (WebSocketDisconnect, OSError):
            outcome = {"ok": False, "msg": DISCONNECTED}
        finally:
            await self._finish_refresh(pending, outcome)
        return outcome
