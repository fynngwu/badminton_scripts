"""采集端到主服务的设备连接。

    采集端主动连接主服务的 WebSocket（与页面共用同一个监听端口），
    处理主服务下发的刷新请求，断线后自动重连，并把在线状态交给采集端入口。
"""
from __future__ import annotations

import asyncio
import json
import logging
import time

import websockets

from protocol.messages import (
    Credential, MessageType, credential_report, hello, refresh_result,
)


log = logging.getLogger("collector")

RECONNECT_DELAY = 3.0
OPEN_TIMEOUT = 10.0
SEND_TIMEOUT = 5.0
PING_INTERVAL = 20.0


class ServerConnection:
    def __init__(self, url: str, device: str, refresh) -> None:
        self.url = url
        self.device = device
        self.refresh = refresh
        self.connected = False
        self._websocket = None
        self._tasks: list[asyncio.Task] = []

    def start(self) -> None:
        self._tasks = [
            asyncio.create_task(self._maintain(), name="device-connection"),
            asyncio.create_task(self._credential_loop(), name="credential-report"),
        ]

    async def stop(self) -> None:
        for task in self._tasks:
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        self._tasks = []
        await self._close()

    async def _maintain(self) -> None:
        while True:
            try:
                async with websockets.connect(
                        self.url, open_timeout=OPEN_TIMEOUT,
                        ping_interval=PING_INTERVAL) as websocket:
                    self._websocket = websocket
                    self.connected = True
                    log.info("[device] 已连接主服务 %s", self.url)
                    await websocket.send(json.dumps(hello(self.device).to_dict()))
                    async for raw in websocket:
                        await self._dispatch(raw, websocket)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.warning("[device] 连接主服务失败：%s", exc)
            finally:
                self._websocket = None
                self.connected = False
                log.warning("[device] 与主服务的连接已断开，%.0fs 后重连", RECONNECT_DELAY)
            await asyncio.sleep(RECONNECT_DELAY)

    async def _dispatch(self, raw: str, websocket) -> None:
        try:
            envelope = json.loads(raw)
            kind = MessageType(envelope.get("type"))
        except ValueError:
            log.warning("[device] 收到无法解析的消息，已忽略")
            return
        if kind is not MessageType.REFRESH_REQUEST:
            return
        request_id = str(envelope.get("id") or "")
        payload = envelope.get("payload") or {}
        wait = float(payload.get("wait") or 5.0)
        rounds = int(payload.get("rounds") or 3)
        started = time.monotonic()
        log.info("[device] 收到刷新请求 %s（%d 轮，每轮最多 %.1fs）",
                 request_id, rounds, wait)
        credential: Credential | None = None
        try:
            credential = await self.refresh(wait, rounds)
        except Exception as exc:
            log.error("[device] 刷新请求 %s 处理失败：%r", request_id, exc)
            reason = f"采集端刷新失败：{exc}"
        else:
            reason = "" if credential is not None else "刷新失败，未捕获新凭证"
        elapsed_ms = int((time.monotonic() - started) * 1000)
        if credential is not None:
            await self._send(credential_report(credential))
        await self._send(refresh_result(request_id, credential is not None,
                                        reason, rounds, elapsed_ms))
        log.info("[device] 刷新请求 %s 结束：%s（%dms）", request_id,
                 "已捕获新凭证" if credential is not None else reason, elapsed_ms)

    async def _send(self, envelope) -> None:
        websocket = self._websocket
        if websocket is None:
            return
        try:
            await asyncio.wait_for(
                websocket.send(json.dumps(envelope.to_dict())), timeout=SEND_TIMEOUT)
        except Exception as exc:
            log.warning("[device] 发送消息失败：%s", exc)

    async def _close(self) -> None:
        websocket = self._websocket
        if websocket is not None:
            await websocket.close()

    def _reportable(self) -> Credential | None:
        return self.refresh.reportable()

    async def _credential_loop(self) -> None:
        while True:
            await asyncio.sleep(1.0)
            credential = self._reportable()
            if credential is None or not self.connected:
                continue
            if self.refresh.take_reported(credential):
                await self._send(credential_report(credential))
