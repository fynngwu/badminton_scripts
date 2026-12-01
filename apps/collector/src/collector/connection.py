"""采集端到主服务的设备连接。

    采集端主动连接主服务的 WebSocket（与页面共用同一个监听端口），
    处理主服务下发的刷新请求，断线后自动重连。
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
from collections.abc import Awaitable, Callable

from websockets.asyncio.client import ClientConnection, connect
from websockets.exceptions import ConnectionClosed, WebSocketException

from protocol.messages import (
    Credential, Envelope, MessageType, credential_report, hello, refresh_result,
)


log = logging.getLogger("collector")

RECONNECT_DELAY = 3.0
OPEN_TIMEOUT = 10.0
SEND_TIMEOUT = 5.0
PING_INTERVAL = 20.0


class ServerConnection:
    def __init__(self, url: str, device: str,
                 refresh: Callable[[float, int], Awaitable[tuple[Credential | None, int]]],
                 reportable: Callable[[], Credential | None],
                 mark_reported: Callable[[Credential], None]) -> None:
        self.url = url
        self.device = device
        self.refresh = refresh
        self.reportable = reportable
        self.mark_reported = mark_reported

    async def run(self) -> None:
        while True:
            try:
                async with connect(self.url, open_timeout=OPEN_TIMEOUT,
                                   ping_interval=PING_INTERVAL, proxy=None) as websocket:
                    log.info("[device] 已连接主服务 %s", self.url)
                    await self._send(websocket, hello(self.device))
                    while True:
                        credential = self.reportable()
                        if credential is not None:
                            await self._send(websocket, credential_report(credential))
                            self.mark_reported(credential)
                        # 空闲上报与刷新共用同一 inbox，刷新期间不争抢凭证。
                        try:
                            raw = await asyncio.wait_for(websocket.recv(), timeout=1.0)
                        except TimeoutError:
                            continue
                        await self._dispatch(websocket, raw)
            except ConnectionClosed as exc:
                log.info("[device] 与主服务的连接已断开：%s", exc)
            except (OSError, TimeoutError, WebSocketException) as exc:
                log.warning("[device] WebSocket 通信失败：%s", exc)
            log.info("[device] %.0fs 后重连", RECONNECT_DELAY)
            await asyncio.sleep(RECONNECT_DELAY)

    async def _dispatch(self, websocket: ClientConnection, raw: str | bytes) -> None:
        try:
            envelope = Envelope.from_dict(json.loads(raw))
            if envelope.type is not MessageType.REFRESH_REQUEST:
                return
            wait = float(envelope.payload["wait"])
            rounds = int(envelope.payload["rounds"])
        except (ValueError, TypeError, KeyError):
            log.warning("[device] 收到无法解析的消息，已忽略")
            return
        request_id = envelope.id
        started = time.monotonic()
        log.info("[device] 收到刷新请求 %s（%d 轮，每轮最多 %.1fs）",
                 request_id, rounds, wait)
        try:
            credential, attempts = await self.refresh(wait, rounds)
        except Exception:
            log.exception("[device] 刷新请求 %s 处理异常", request_id)
            credential, attempts = None, 0
            reason = "采集端刷新异常，请检查 collector.log"
        else:
            reason = "" if credential is not None else "刷新失败，未捕获新凭证"
        elapsed_ms = int((time.monotonic() - started) * 1000)
        if credential is not None:
            await self._send(websocket, credential_report(credential))
            self.mark_reported(credential)
        await self._send(websocket, refresh_result(request_id, credential is not None,
                                                   reason, attempts, elapsed_ms))
        log.info("[device] 刷新请求 %s 结束：%s（%dms）", request_id,
                 "已捕获新凭证" if credential is not None else reason, elapsed_ms)

    @staticmethod
    async def _send(websocket: ClientConnection, envelope: Envelope) -> None:
        await asyncio.wait_for(websocket.send(json.dumps(envelope.to_dict())), timeout=SEND_TIMEOUT)
