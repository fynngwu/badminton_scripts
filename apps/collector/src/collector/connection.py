"""采集端到主服务的连接：上报凭证、响应刷新请求。

    连接由主服务发起：采集端在本机监听 WebSocket，主服务拨号并主动握手。每次连接
    建立后立即上报当前缓存凭证（包括断线重连），因此主服务重启后不需要等待下一次
    刷新。

    刷新请求在独立的异步任务里执行，不阻塞 WebSocket 消息接收；同一时刻只运行一次
    窗口刷新，刷新期间到达的请求与它合并。刷新期间捕获的凭证由刷新任务统一上报，
    空闲期间捕获的凭证直接上报。所有发送都在接收循环里按顺序执行。
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
from collections import deque
from collections.abc import Awaitable, Callable

from websockets.asyncio.server import ServerConnection
from websockets.exceptions import ConnectionClosed

from protocol.messages import (
    PROTOCOL_VERSION, Credential, Envelope, MessageType, credential_report, hello, refresh_result,
)


log = logging.getLogger("collector")

SEND_TIMEOUT = 5.0
CLOSE_PROTOCOL_MISMATCH = 4000

# 一次刷新：完成窗口操作并等待新凭证；未捕获到新凭证时返回 None。
Refresh = Callable[[float], Awaitable[Credential | None]]


class CollectorConnection:
    def __init__(self, refresh: Refresh, cached: Callable[[], Credential | None]) -> None:
        self.refresh = refresh
        self.cached = cached
        self._outbox: deque[Envelope] = deque()
        self._outbox_ready = asyncio.Event()
        self._task: asyncio.Task | None = None
        self._request_id = ""
        self._followers: list[str] = []
        # 最近一次上报的凭证：相同凭证不重复发送。
        self._reported: Credential | None = None

    async def session(self, connection: ServerConnection) -> None:
        peer = connection.remote_address[0]
        try:
            if not await self._handshake(connection):
                await connection.close(CLOSE_PROTOCOL_MISMATCH, "protocol mismatch")
                return
            log.info("[device] 主服务已连接：%s", peer)
            # 每次连接（含断线重连）都先同步当前缓存凭证，不依赖上一次会话的上报状态。
            self._reported = None
            await self._report(connection)
            await self._receive_loop(connection)
        except ConnectionClosed as exc:
            log.info("[device] 主服务连接已断开：%s", exc)
        except (OSError, TimeoutError) as exc:
            log.warning("[device] 设备通道异常：%s", exc)
        finally:
            self._outbox.clear()
            log.info("[device] 主服务已离线：%s", peer)

    async def _handshake(self, connection: ServerConnection) -> bool:
        await self._send(connection, hello(PROTOCOL_VERSION))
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

    async def _receive_loop(self, connection: ServerConnection) -> None:
        """接收主服务消息；发送队列由同一个循环按顺序发出。"""
        receiver = asyncio.create_task(connection.recv())
        sender = asyncio.create_task(self._outbox_ready.wait())
        try:
            while True:
                done, _ = await asyncio.wait({receiver, sender},
                                             return_when=asyncio.FIRST_COMPLETED)
                if sender in done and self._outbox:
                    sender = asyncio.create_task(self._outbox_ready.wait())
                    try:
                        await self._flush(connection)
                    except Exception as exc:
                        # 连接已不可用：关闭并结束本次会话。
                        log.warning("[device] 发送失败：%s", exc)
                        await connection.close()
                        return
                if receiver in done:
                    raw = receiver.result()
                    receiver = asyncio.create_task(connection.recv())
                    self._dispatch(raw)
                    # 初始化或其他时机捕获的凭证：立即上报；刷新任务自己上报。
                    await self._report(connection)
        finally:
            for task in (receiver, sender):
                task.cancel()
            await asyncio.gather(receiver, sender, return_exceptions=True)

    def _dispatch(self, raw: str) -> None:
        try:
            envelope = Envelope.from_dict(json.loads(raw))
        except ValueError:
            log.warning("[device] 收到无法解析的消息，已忽略")
            return
        if envelope.type is not MessageType.REFRESH_REQUEST:
            log.warning("[device] 收到主服务不处理的消息：%s", envelope.type)
            return
        self._request_refresh(envelope)

    async def _flush(self, connection: ServerConnection) -> None:
        while self._outbox:
            await self._send(connection, self._outbox[0])
            self._outbox.popleft()
        # 只在队列清空后复位信号：期间新入队的消息会重新置位并触发下一轮发送。
        self._outbox_ready.clear()

    def _post(self, envelope: Envelope) -> None:
        self._outbox.append(envelope)
        self._outbox_ready.set()

    # ── refresh ────────────────────────────────────────────
    def _request_refresh(self, envelope: Envelope) -> None:
        timeout = envelope.payload.get("timeout")
        if not isinstance(timeout, (int, float)) or timeout <= 0:
            log.warning("[device] 刷新请求缺少有效 timeout，已忽略：%s", envelope.payload)
            return
        if self._task is not None and not self._task.done():
            # 同一时刻只执行一次窗口刷新：新请求与正在进行的那次共用结果，
            # 两个请求 ID 都收到同一个结果。
            log.info("[device] 刷新请求 %s 与 %s 合并", envelope.id, self._request_id)
            self._followers.append(envelope.id)
            return
        log.info("[device] 收到刷新请求 %s（最多等待 %.1fs）", envelope.id, timeout)
        self._request_id = envelope.id
        self._followers = []
        self._task = asyncio.create_task(self._refresh(envelope.id, float(timeout)),
                                         name="window-refresh")

    async def _refresh(self, request_id: str, timeout: float) -> None:
        started = time.monotonic()
        credential: Credential | None = None
        try:
            credential = await self.refresh(timeout)
        except Exception:
            log.exception("[device] 刷新任务异常")
        elapsed_ms = int((time.monotonic() - started) * 1000)
        if credential is not None and credential != self._reported:
            self._post(credential_report(credential))
            self._reported = credential
        reason = "" if credential is not None else "未捕获新凭证"
        # 合并进来的请求与本次刷新共用同一个结果，各自收到一次。
        for pending_id in [request_id, *self._followers]:
            self._post(refresh_result(pending_id, credential is not None, reason,
                                      elapsed_ms=elapsed_ms))
        log.info("[device] 刷新请求 %s 结束：%s（%dms）", request_id,
                 "已捕获新凭证" if credential is not None else "未捕获新凭证", elapsed_ms)

    async def _report(self, connection: ServerConnection) -> None:
        current = self.cached()
        if current is None or current == self._reported:
            return
        self._reported = current
        await self._send(connection, credential_report(current))
        log.info("[device] 已上报凭证 @ %s", current.issued_at)

    @staticmethod
    async def _send(connection: ServerConnection, envelope: Envelope) -> None:
        await asyncio.wait_for(connection.send(json.dumps(envelope.to_dict())),
                               timeout=SEND_TIMEOUT)
