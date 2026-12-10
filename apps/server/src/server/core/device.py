"""主服务主动连接 Windows Collector，并发送刷新请求。"""
from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Callable
from dataclasses import dataclass
from uuid import uuid4

from websockets.asyncio.client import ClientConnection, connect
from websockets.exceptions import InvalidHandshake, WebSocketException

from protocol.messages import (
    PROTOCOL_VERSION, Credential, Envelope, MessageType, hello, refresh_request,
)


log = logging.getLogger("court")
RECONNECT_DELAY = 3.0
CONNECT_TIMEOUT = 5.0
REFRESH_TIMEOUT = 3.0


class DeviceError(RuntimeError):
    pass


@dataclass
class PendingRefresh:
    id: str
    outcome: asyncio.Future[Credential | str]


class Device:
    def __init__(self, url: str = "", on_connected: Callable[[], None] | None = None):
        self.url = url
        self.on_connected = on_connected
        self.on_change: Callable[[], None] | None = None
        self.on_credential: Callable[[Credential], bool] | None = None
        self._connection: ClientConnection | None = None
        self._task: asyncio.Task | None = None
        self._pending: PendingRefresh | None = None
        self._last_refresh: dict | None = None
        self._error = ""

    async def connect(self) -> None:
        if self.url and (self._task is None or self._task.done()):
            self._task = asyncio.create_task(self._run(), name="collector")

    async def close(self) -> None:
        if self._task is not None:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
            self._task = None

    def snapshot(self) -> dict:
        status = "offline"
        if self._connection is not None:
            status = "refreshing" if self._pending is not None else "online"
        return {"status": status, "device": self.url,
                "last_refresh": self._last_refresh, "error": self._error}

    def _changed(self) -> None:
        if self.on_change is not None:
            self.on_change()

    async def _run(self) -> None:
        while True:
            try:
                await self._link()
            except (OSError, TimeoutError, WebSocketException, ValueError) as exc:
                error = str(exc) or type(exc).__name__
                if error != self._error:
                    self._error = error
                    log.warning("[设备] 采集端连接失败：%s", error)
                    self._changed()
            await asyncio.sleep(RECONNECT_DELAY)

    async def _link(self) -> None:
        async with connect(self.url, open_timeout=CONNECT_TIMEOUT,
                           ping_interval=20.0, ping_timeout=20.0, max_queue=None,
                           proxy=None) as connection:
            async with asyncio.timeout(CONNECT_TIMEOUT):
                await connection.send(json.dumps(hello().to_dict()))
                reply = Envelope.from_dict(json.loads(await connection.recv()))
            if reply.type is not MessageType.HELLO:
                raise InvalidHandshake("采集端首条消息不是握手消息")
            version = reply.payload.get("protocol")
            if version != PROTOCOL_VERSION:
                raise InvalidHandshake(f"主服务协议版本 {PROTOCOL_VERSION}，采集端版本 {version!r}")

            self._connection = connection
            self._error = ""
            log.info("[设备] 已连接采集端：%s", self.url)
            try:
                self._changed()
                if self.on_connected is not None:
                    self.on_connected()
                async for raw in connection:
                    self._receive(raw)
            finally:
                self._connection = None
                if self._pending is not None:
                    self._finish(self._pending, "采集端连接已断开，本次获取 Token 已结束")
                else:
                    self._changed()
                log.info("[设备] 采集端已断开：%s", self.url)

    def _receive(self, raw: str | bytes) -> None:
        try:
            envelope = Envelope.from_dict(json.loads(raw))
        except ValueError:
            log.warning("[设备] 采集端消息格式无效，已忽略")
            return
        if envelope.type is MessageType.CREDENTIAL_REPORT:
            try:
                credential = Credential.from_dict(envelope.payload)
            except ValueError:
                log.warning("[设备] 采集端凭证格式无效，已忽略")
                return
            if self.on_credential is not None and self.on_credential(credential) and self._pending is not None:
                self._finish(self._pending, credential)
        elif envelope.type is MessageType.REFRESH_RESULT:
            pending = self._pending
            if pending is not None and pending.id == envelope.id and envelope.payload.get("ok") is not True:
                self._finish(pending, "窗口刷新失败")

    def _finish(self, pending: PendingRefresh, outcome: Credential | str) -> None:
        if self._pending is not pending:
            return
        self._pending = None
        ok = isinstance(outcome, Credential)
        self._last_refresh = {"ok": ok, "msg": "Token 已更新" if ok else outcome}
        pending.outcome.set_result(outcome)
        self._changed()

    async def refresh(self) -> Credential:
        connection = self._connection
        if connection is None:
            message = "采集端未连接，无法获取 Token" if self.url else "config.toml 未配置采集端（[device] host）"
            self._last_refresh = {"ok": False, "msg": message}
            self._changed()
            raise DeviceError(message)
        if self._pending is not None:
            raise DeviceError("采集端已有刷新请求")
        pending = PendingRefresh(uuid4().hex, asyncio.get_running_loop().create_future())
        self._pending = pending
        self._changed()
        log.debug("[设备] 请求采集端刷新（%s）", pending.id)
        try:
            async with asyncio.timeout(REFRESH_TIMEOUT):
                await connection.send(json.dumps(refresh_request(pending.id).to_dict()))
                await asyncio.shield(pending.outcome)
        except TimeoutError:
            self._finish(pending, "获取 Token 超时")
        except (WebSocketException, OSError):
            self._finish(pending, "采集端连接已断开，本次获取 Token 已结束")
        except asyncio.CancelledError:
            self._finish(pending, "刷新请求已取消")
            raise

        outcome = pending.outcome.result()
        if isinstance(outcome, str):
            raise DeviceError(outcome)
        return outcome
