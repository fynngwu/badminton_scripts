"""Server-side Collector connection and in-memory credentials.

    P6.2 反转连接方向：采集端在本机监听 WebSocket，主服务按 config.toml 中固定的
    Tailscale 地址主动拨号。主服务因此不需要接受任何远程入站连接，采集端也不需要
    知道主服务地址或端口。断线后按固定间隔重连，重连期间的获取请求立即失败而不是排队。

    刷新重试由主服务决定：每次发起都是一次窗口刷新。同一时刻只保留一个刷新请求，
    并发调用共享同一个结果。
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import TypedDict
from uuid import uuid4

from websockets.asyncio.client import ClientConnection, connect
from websockets.exceptions import ConnectionClosed, InvalidHandshake, WebSocketException

from protocol.messages import (
    PROTOCOL_VERSION, WINDOW_REFRESH_BUDGET_SEC, Credential, Envelope, MessageType, UserInfo,
    hello, refresh_request,
)
from server.structures.job import EventBus
from server.structures.settings import DeviceConfig


log = logging.getLogger("court")

RECONNECT_DELAY = 3.0
OPEN_TIMEOUT = 5.0
HANDSHAKE_TIMEOUT = 5.0
SEND_TIMEOUT = 5.0
OFFLINE = "采集端未连接，无法获取 Token"
DISCONNECTED = "采集端连接已断开，本次获取 Token 已结束"
REFRESH_BUSY = "采集端正在刷新 Token"


@dataclass
class CredentialStore:
    """当前完整凭证（token + 用户资料），只在内存中保存。

        token 与用户资料一起更换：身份变化时不会出现旧账号 token 配新账号资料的中间态。
    """

    credential: Credential | None = None
    _listeners: list[Callable[[], None]] = field(default_factory=list)

    @property
    def token(self) -> str:
        return self.credential.token if self.credential else ""

    @property
    def issued_at(self) -> str:
        return self.credential.issued_at if self.credential else ""

    @property
    def user(self) -> UserInfo | None:
        return self.credential.user if self.credential else None

    def update(self, credential: Credential, source: str) -> bool:
        previous = self.credential
        if previous is not None and previous.token == credential.token:
            return False
        self.credential = credential
        if previous is not None and previous.user.id != credential.user.id:
            log.info("凭证已更新（来源 %s）：登录账号已变化", source)
        else:
            log.info("凭证已更新（来源 %s，签发 %s）", source, credential.issued_at)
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
    timeout: float
    credential_updated: bool = False


class CollectorLink:
    """One outbound link to the Collector and at most one refresh request."""

    def __init__(self, config: DeviceConfig, store: CredentialStore, bus: EventBus,
                 default_timeout: float) -> None:
        self.config = config
        self.store = store
        self.bus = bus
        self.default_timeout = default_timeout
        self._connection: ClientConnection | None = None
        self._pending: PendingRefresh | None = None
        self._last_refresh: RefreshOutcome | None = None
        self._errors = ""
        self._recent_errors: deque[str] = deque(maxlen=3)

    def state(self) -> dict:
        if self._connection is None:
            status = "offline"
        elif self._pending is not None:
            status = "refreshing"
        else:
            status = "online"
        return {"status": status, "device": self.config.url if self.config.configured else "",
                "token_set": bool(self.store.token), "issued_at": self.store.issued_at,
                "last_refresh": self._last_refresh, "error": self._errors}

    async def publish_state(self) -> None:
        await self.bus.publish("device.updated", self.state())

    # ── outbound connection ────────────────────────────────
    async def run(self) -> None:
        if not self.config.configured:
            log.warning("[设备] config.toml 未配置 [device] host，自动获取 Token 不可用")
            return
        log.info("[设备] 主服务主动连接采集端：%s", self.config.url)
        while True:
            try:
                await self._link()
            except asyncio.CancelledError:
                raise
            except (OSError, TimeoutError, WebSocketException) as exc:
                self._note_error(f"{type(exc).__name__}: {exc}")
            await asyncio.sleep(RECONNECT_DELAY)

    def _note_error(self, message: str) -> None:
        if message not in self._recent_errors:
            self._recent_errors.append(message)
            log.warning("[设备] 采集端连接失败：%s", message)
        text = "；".join(self._recent_errors)
        if text != self._errors:
            self._errors = text
            asyncio.ensure_future(self.publish_state())

    async def _link(self) -> None:
        async with connect(self.config.url, open_timeout=OPEN_TIMEOUT,
                           ping_interval=20.0, ping_timeout=20.0,
                           max_queue=None, proxy=None) as connection:
            await self._send(connection, hello(PROTOCOL_VERSION))
            # 握手：采集端必须先回 hello，版本不一致时主服务立即放弃本次连接。
            async with asyncio.timeout(HANDSHAKE_TIMEOUT):
                hello_reply = Envelope.from_dict(json.loads(await connection.recv()))
            if hello_reply.type is not MessageType.HELLO:
                raise InvalidHandshake(f"握手失败：采集端首条消息为 {hello_reply.type}")
            version = hello_reply.payload.get("protocol")
            if version != PROTOCOL_VERSION:
                raise InvalidHandshake(
                    f"协议版本不一致：主服务 {PROTOCOL_VERSION}，采集端 {version!r}；请同时更新两端")
            self._connection = connection
            self._errors = ""
            log.info("[设备] 已连接采集端：%s", self.config.url)
            try:
                await self.publish_state()
                while True:
                    try:
                        envelope = Envelope.from_dict(json.loads(await connection.recv()))
                    except ValueError:
                        log.warning("[设备] 采集端发来无法解析的消息，已忽略")
                        continue
                    await self._dispatch(envelope)
            except ConnectionClosed as closed:
                if closed.code not in (1000, 1001):
                    log.warning("[设备] 采集端连接异常断开（code=%s）：%s", closed.code, closed.reason)
            finally:
                self._connection = None
                pending = self._pending
                if pending is None:
                    await self.publish_state()
                else:
                    # 断线时结束在途刷新，_pending 必须清除，下一次刷新才能重新发起。
                    outcome: RefreshOutcome = {"ok": False, "msg": DISCONNECTED}
                    if pending.outcome.done() and not pending.outcome.cancelled():
                        outcome = pending.outcome.result()
                    await self._finish_refresh(pending, outcome)
                log.info("[设备] 采集端连接已断开：%s", self.config.url)

    @staticmethod
    async def _send(connection: ClientConnection, envelope: Envelope) -> None:
        await asyncio.wait_for(connection.send(json.dumps(envelope.to_dict())),
                               timeout=SEND_TIMEOUT)

    # ── messages ───────────────────────────────────────────
    async def _dispatch(self, envelope: Envelope) -> None:
        payload = envelope.payload
        pending = self._pending
        if envelope.type is MessageType.HELLO:
            log.debug("[设备] 采集端重复握手：%s", payload.get("protocol"))
        elif envelope.type is MessageType.CREDENTIAL_REPORT:
            try:
                credential = Credential.from_dict(payload)
            except ValueError as invalid:
                log.warning("[设备] 采集端上报的凭证无效，已忽略：%s", invalid)
                return
            if self.store.update(credential, "采集端"):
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
            await self._finish_refresh(pending, outcome)
        else:
            log.warning("[设备] 采集端发来主服务不处理的消息：%s", envelope.type)

    async def _finish_refresh(self, pending: PendingRefresh, outcome: RefreshOutcome) -> None:
        """结束一次刷新：清除在途请求、结束 Future、记录结果并广播状态。

            结果、超时、发送失败与断线都走这里，任何情况下 _pending 都不会残留。
        """
        if not pending.outcome.done():
            pending.outcome.set_result(outcome)
        if self._pending is pending:
            self._pending = None
        self._last_refresh = outcome
        elapsed = (time.monotonic() - pending.started) * 1000
        log.log(logging.INFO if outcome["ok"] else logging.WARNING,
                "[设备] 采集端刷新结束（%s，%.0fms）：%s", pending.request_id, elapsed, outcome["msg"])
        await self.publish_state()

    async def request_refresh(self, timeout: float | None = None) -> RefreshOutcome:
        """请求一次窗口刷新；已有刷新在等待时返回同一个结果。"""
        timeout = self.default_timeout if timeout is None else timeout
        pending = self._pending
        if pending is not None and pending.outcome.done():
            # 上一次刷新已结束但未清理：先收尾，避免下一次调用拿到旧结果。
            await self._finish_refresh(pending, pending.outcome.result())
            pending = None
        if pending is None:
            connection = self._connection
            if connection is None:
                return {"ok": False, "msg": OFFLINE}
            pending = PendingRefresh(uuid4().hex, asyncio.get_running_loop().create_future(),
                                     time.monotonic(), timeout=timeout)
            self._pending = pending
            await self.publish_state()
            log.info("[设备] 请求采集端刷新（%s，最多等待 %.1fs）", pending.request_id, timeout)
            try:
                await self._send(connection, refresh_request(pending.request_id, timeout))
            except TimeoutError:
                await self._finish_refresh(pending, {"ok": False, "msg": "采集端刷新超时"})
            except (ConnectionClosed, OSError) as exc:
                await self._finish_refresh(pending, {"ok": False, "msg": f"{DISCONNECTED}（{exc}）"})
        else:
            log.info("[设备] 刷新请求与 %s 合并", pending.request_id)
        # 超时覆盖整个等待响应的过程：采集端窗口操作与等待新 Token 都在这个预算内。
        try:
            async with asyncio.timeout(timeout + WINDOW_REFRESH_BUDGET_SEC + 5.0):
                return await asyncio.shield(pending.outcome)
        except TimeoutError:
            await self._finish_refresh(pending, {"ok": False, "msg": "采集端刷新超时"})
            return {"ok": False, "msg": "采集端刷新超时"}
        finally:
            if self._pending is pending and pending.outcome.done():
                await self._finish_refresh(pending, pending.outcome.result())
