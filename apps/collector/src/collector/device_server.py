"""采集端提供给主服务的设备通道。

    P6.2：连接方向反转。采集端在本机监听 WebSocket（默认 0.0.0.0:8766，经 Tailscale
    私有网络可达），主服务按固定 Tailscale 地址拨号并主动握手；采集端因此不需要知道
    主服务的地址，也不接受任何主服务之外的控制指令。握手校验协议版本，版本不一致
    立即关闭连接，主服务据此给出明确原因而不是静默失败。
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
from collections.abc import Awaitable, Callable

from websockets.asyncio.server import ServerConnection, serve
from websockets.exceptions import ConnectionClosed

from protocol.messages import (
    PROTOCOL_VERSION, Credential, Envelope, MessageType, credential_report, hello, refresh_result,
)


log = logging.getLogger("collector")

SEND_TIMEOUT = 5.0
CLOSE_PROTOCOL_MISMATCH = 4000


class DeviceServer:
    def __init__(self, host: str, port: int,
                 refresh: Callable[[float, int], Awaitable[tuple[Credential | None, int]]],
                 reportable: Callable[[], Credential | None],
                 mark_reported: Callable[[Credential], None]) -> None:
        self.host = host
        self.port = port
        self.refresh = refresh
        self.reportable = reportable
        self.mark_reported = mark_reported

    async def run(self) -> None:
        async with serve(self._session, self.host, self.port, ping_interval=20.0,
                         ping_timeout=20.0, max_queue=None):
            log.info("[device] 设备通道已就绪：ws://%s:%d/device（等待主服务连接）",
                     self.host, self.port)
            await asyncio.Future()

    async def _session(self, connection: ServerConnection) -> None:
        peer = connection.remote_address[0]
        try:
            if not await self._handshake(connection):
                await connection.close(CLOSE_PROTOCOL_MISMATCH, "protocol mismatch")
                return
            log.info("[device] 主服务已连接：%s", peer)
            # 新连接重建状态：当前完整凭证先上报一次，主服务重启后不必等下一次刷新。
            current = self.reportable()
            if current is not None:
                await self._send(connection, credential_report(current))
                self.mark_reported(current)
            while True:
                try:
                    envelope = Envelope.from_dict(json.loads(await connection.recv()))
                except ValueError:
                    log.warning("[device] 收到无法解析的消息，已忽略")
                    continue
                if envelope.type is not MessageType.REFRESH_REQUEST:
                    log.warning("[device] 收到主服务不处理的消息：%s", envelope.type)
                    continue
                await self._refresh(connection, envelope)
        except ConnectionClosed as exc:
            log.info("[device] 主服务连接已断开：%s", exc)
        except (OSError, TimeoutError) as exc:
            log.warning("[device] 设备通道异常：%s", exc)
        finally:
            log.info("[device] 主服务已离线：%s", peer)

    async def _handshake(self, connection: ServerConnection) -> bool:
        reply = hello(PROTOCOL_VERSION)
        await self._send(connection, reply)
        try:
            envelope = Envelope.from_dict(json.loads(await connection.recv()))
        except ValueError:
            log.warning("[device] 握手消息无法解析")
            return False
        if envelope.type is not MessageType.HELLO:
            log.warning("[device] 握手失败：主服务首条消息为 %s", envelope.type)
            return False
        version = envelope.payload.get("protocol")
        if version != PROTOCOL_VERSION:
            log.error("[device] 协议版本不一致：采集端 %d，主服务 %r；请同时更新两端",
                      PROTOCOL_VERSION, version)
            return False
        return True

    async def _refresh(self, connection: ServerConnection, envelope: Envelope) -> None:
        try:
            wait = float(envelope.payload["wait"])
            rounds = int(envelope.payload["rounds"])
        except (TypeError, KeyError, ValueError):
            log.warning("[device] 刷新请求参数无效，已忽略：%s", envelope.payload)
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
            await self._send(connection, credential_report(credential))
            self.mark_reported(credential)
        await self._send(connection, refresh_result(request_id, credential is not None,
                                                    reason, attempts, elapsed_ms))
        log.info("[device] 刷新请求 %s 结束：%s（%dms）", request_id,
                 "已捕获新凭证" if credential is not None else reason, elapsed_ms)

    @staticmethod
    async def _send(connection: ServerConnection, envelope: Envelope) -> None:
        await asyncio.wait_for(connection.send(json.dumps(envelope.to_dict())),
                               timeout=SEND_TIMEOUT)
