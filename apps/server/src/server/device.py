"""Server-side Collector connection and in-memory credentials.

    连接方向：采集端在本机监听 WebSocket，主服务按 config.toml 中固定的 Tailscale
    地址主动拨号。主服务因此不需要接受任何远程入站连接，采集端也不需要知道主服务
    地址或端口。断线后按固定间隔重连，重连期间的获取请求立即失败而不是排队。

    刷新事务完全由主服务管理：发出 refresh_request 时记下当时的 token，采集端只回答
    窗口操作是否完成（refresh_result），是否拿到新 Token 由凭证上报（credential_report）
    判断。两条消息可以按任意顺序到达；窗口刷新成功但 Token 尚未更新时继续等待，直到
    收到新的 token 或 Server 超时。同一时刻只保留一个刷新事务，并发调用共享同一个结果。
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from typing import TypedDict
from uuid import uuid4

from websockets.asyncio.client import ClientConnection, connect
from websockets.exceptions import ConnectionClosed, InvalidHandshake, WebSocketException

from protocol.messages import (
    PROTOCOL_VERSION, Credential, Envelope, MessageType, UserInfo, hello, refresh_request,
)
from server.structures.job import EventBus
from server.structures.settings import DeviceConfig


log = logging.getLogger("court")

RECONNECT_DELAY = 3.0
OPEN_TIMEOUT = 5.0
HANDSHAKE_TIMEOUT = 5.0
SEND_TIMEOUT = 5.0
REFRESH_TIMEOUT_SEC = 3.0
OFFLINE = "采集端未连接，无法获取 Token"
DISCONNECTED = "采集端连接已断开，本次获取 Token 已结束"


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
    def issued_epoch(self) -> float | None:
        if not self.issued_at:
            return None
        try:
            return datetime.fromisoformat(self.issued_at).timestamp()
        except ValueError:
            return None

    @property
    def age(self) -> float:
        stamp = self.issued_epoch
        return max(0.0, time.time() - stamp) if stamp is not None else float("inf")

    @property
    def user(self) -> UserInfo | None:
        return self.credential.user if self.credential else None

    def update(self, credential: Credential, source: str) -> bool:
        previous = self.credential
        if previous is not None and previous.token == credential.token:
            return False
        self.credential = credential
        # 只记录签发时间与变化类型：凭证内容与账号身份不写入日志。
        changed = previous is not None and previous.user.id != credential.user.id
        log.log(logging.WARNING if changed else logging.DEBUG,
                "凭证已更新（来源 %s，签发 %s）%s", source, credential.issued_at,
                 "：登录账号已变化" if changed else "")
        for listener in self._listeners:
            listener()
        return True


class RefreshOutcome(TypedDict):
    ok: bool
    msg: str


@dataclass
class PendingRefresh:
    """一次在途刷新：token_before 是发出请求前的快照，window_result 是采集端的回答。"""

    request_id: str
    outcome: asyncio.Future[RefreshOutcome]
    started: float
    timeout: float

    token_before: str
    window_result: bool | None = None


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
        # 每次握手成功后调用一次；初始化任务由 Engine 在这里启动。
        self.on_connected: Callable[[], None] | None = None

    def state(self) -> dict:
        if self._connection is None:
            status = "offline"
        elif self._pending is not None:
            status = "refreshing"
        else:
            status = "online"
        return {"status": status, "device": self.config.url if self.config.configured else "",
                "token_set": bool(self.store.token), "issued_at": self.store.issued_at,
                "issued_epoch": self.store.issued_epoch,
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
                if self.on_connected is not None:
                    self.on_connected()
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
                    await self._finish_refresh(pending, {"ok": False, "msg": DISCONNECTED})
                log.info("[设备] 采集端连接已断开：%s", self.config.url)

    @staticmethod
    async def _send(connection: ClientConnection, envelope: Envelope) -> None:
        await asyncio.wait_for(connection.send(json.dumps(envelope.to_dict())),
                               timeout=SEND_TIMEOUT)

    # ── messages ───────────────────────────────────────────
    async def _dispatch(self, envelope: Envelope) -> None:
        if envelope.type is MessageType.CREDENTIAL_REPORT:
            await self.on_credential_report(envelope)
        elif envelope.type is MessageType.REFRESH_RESULT:
            await self.on_refresh_result(envelope)
        elif envelope.type is MessageType.HELLO:
            log.debug("[设备] 采集端重复握手：%s", envelope.payload.get("protocol"))
        else:
            log.warning("[设备] 采集端发来主服务不处理的消息：%s", envelope.type)

    async def on_credential_report(self, envelope: Envelope) -> None:
        """采集端上报当前完整凭证：写入凭证存储，再检查在途刷新是否已拿到新 Token。"""
        try:
            credential = Credential.from_dict(envelope.payload)
        except ValueError as invalid:
            log.warning("[设备] 采集端上报的凭证无效，已忽略：%s", invalid)
            return
        if self.store.update(credential, "采集端"):
            await self.publish_state()
        await self.try_finish_refresh()

    async def on_refresh_result(self, message: Envelope) -> None:
        """采集端的窗口操作结果；只接受当前刷新事务的回答。

            结论交给统一的完成判定：窗口失败立即结束本次刷新；窗口成功时是否算完成
            取决于当前 Token，因为凭证上报可能先于这条消息到达。
        """
        pending = self._pending
        if pending is None or pending.request_id != message.id:
            return
        pending.window_result = message.payload.get("ok") is True
        await self.try_finish_refresh()

    async def try_finish_refresh(self) -> None:
        """凭证上报与窗口结果都到达后决定刷新是否成功；未拿到新 Token 时继续等待。"""
        pending = self._pending

        if pending is None:
            return

        if pending.window_result is False:
            await self._finish_refresh(
                pending,
                {"ok": False, "msg": "窗口刷新失败"},
            )
        elif pending.window_result is True:
            if self.store.token != pending.token_before:
                await self._finish_refresh(
                    pending,
                    {"ok": True, "msg": "Token 已更新"},
                )

    async def _finish_refresh(self, pending: PendingRefresh, outcome: RefreshOutcome) -> None:
        """结束一次刷新的唯一入口：清除在途请求、结束 Future、记录结果并广播状态。

            成功、失败、超时、发送失败与断线都走这里；已不是当前事务时直接返回，
            避免迟到的消息结束新事务。
        """
        if self._pending is not pending:
            return
        self._pending = None
        self._last_refresh = outcome
        if not pending.outcome.done():
            pending.outcome.set_result(outcome)
        elapsed = (time.monotonic() - pending.started) * 1000
        log.log(logging.DEBUG if outcome["ok"] else logging.WARNING,
                "[设备] 采集端刷新结束（%s，%.0fms）：%s", pending.request_id, elapsed, outcome["msg"])
        await self.publish_state()

    async def request_refresh(self, timeout: float | None = None) -> RefreshOutcome:
        """请求一次窗口刷新；已有刷新在等待时返回同一个结果。"""
        timeout = min(
            self.default_timeout if timeout is None else timeout,
            REFRESH_TIMEOUT_SEC,
        )
        pending = self._pending
        if pending is not None:
            # 已有在途刷新：沿用它的结果。已结束的请求只读取固定结果，不会误清理新事务。
            log.debug("[设备] 刷新请求与 %s 合并", pending.request_id)
            return await asyncio.shield(pending.outcome)
        connection = self._connection
        if connection is None:
            return {"ok": False, "msg": OFFLINE}
        pending = PendingRefresh(uuid4().hex, asyncio.get_running_loop().create_future(),
                                 time.monotonic(), timeout, self.store.token)
        self._pending = pending
        log.debug("[设备] 请求采集端刷新（%s，最多等待 %.1fs）", pending.request_id, timeout)
        try:
            # 只能由当前事务更新最终状态：已结束的旧事务直接返回。
            async with asyncio.timeout(pending.timeout):
                await self.publish_state()
                await self._send(connection, refresh_request(pending.request_id))
                # 超时覆盖整个等待过程：窗口操作、Token 签发与凭证上报都在这个预算内。
                await asyncio.shield(pending.outcome)
        except TimeoutError:
            await self._finish_refresh(pending, {"ok": False, "msg": "获取 Token 超时"})
        except (ConnectionClosed, OSError) as exc:
            log.warning("[设备] 刷新 %s 期间连接异常：%s", pending.request_id, exc)
            await self._finish_refresh(pending, {"ok": False, "msg": "采集端连接断开"})
        except asyncio.CancelledError:
            await self._finish_refresh(pending, {"ok": False, "msg": "刷新请求已取消"})
            raise
        return pending.outcome.result()
