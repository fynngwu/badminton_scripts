"""采集端连接与凭证接收。

    主服务只消费采集端上报的凭证更新：它不知道窗口操作与 mitmproxy 的存在，
    也不保存采集端的任何配置。凭证的唯一写入入口在这里。

    设备通信使用 Tailscale 私有网络：加密与设备访问控制由 Tailscale 提供，
    应用层使用普通 ws://，主服务不校验设备身份。第一版只允许一个采集端连接：
    第二个连接以 4409 关闭，不替换现有连接。
"""
from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass, field

from fastapi import WebSocket
from starlette.websockets import WebSocketDisconnect

from protocol.messages import Credential, MessageType, refresh_request


log = logging.getLogger("court")

CLOSE_ALREADY_CONNECTED = 4409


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
        log.info("凭证已更新（来源 %s）", source)
        for listener in self._listeners:
            listener()
        return True

    def preview(self) -> str:
        return f"{self.token[:8]}..." if self.token else ""


class CollectorLink:
    """唯一采集端连接：在线状态、在途请求与消息处理。"""

    def __init__(self, store: CredentialStore, default_wait: float = 5.0,
                 default_rounds: int = 3) -> None:
        self.store = store
        self.default_wait = default_wait
        self.default_rounds = default_rounds
        self.connected = False
        self.device = ""
        self.last_seen = 0.0
        self._websocket: WebSocket | None = None
        self._pending: dict[str, asyncio.Future] = {}

    def state(self) -> dict:
        return {"connected": self.connected, "device": self.device,
                "token_set": bool(self.store.token), "token_preview": self.store.preview(),
                "issued_at": self.store.issued_at}

    async def handle(self, websocket: WebSocket) -> None:
        if self._websocket is not None:
            log.warning("拒绝第二个采集端连接：已有采集端 %r 在线", self.device)
            await websocket.close(code=CLOSE_ALREADY_CONNECTED)
            return
        peer = websocket.client.host if websocket.client else "?"
        self._websocket = websocket
        self.connected = True
        self.device = peer
        self.last_seen = time.time()
        log.info("采集端已连接：%s", peer)
        try:
            while True:
                envelope = await websocket.receive_json()
                self.last_seen = time.time()
                await self._dispatch(envelope)
        except asyncio.CancelledError:
            raise
        except WebSocketDisconnect as closed:
            if closed.code != 1000:
                log.warning("采集端连接异常断开（code=%s）", closed.code)
        except Exception as exc:
            log.warning("采集端连接异常终止：%r", exc)
        finally:
            self._websocket = None
            self.connected = False
            self.last_seen = time.time()
            for future in self._pending.values():
                if not future.done():
                    future.set_result(None)
            self._pending.clear()
            log.warning("采集端已断开：%s", peer)

    async def _dispatch(self, envelope: dict) -> None:
        kind = envelope.get("type")
        if kind == MessageType.HELLO:
            name = str((envelope.get("payload") or {}).get("device") or "")
            if name:
                self.device = name
            log.info("采集端握手：%s", self.device)
        elif kind == MessageType.CREDENTIAL_REPORT:
            payload = envelope.get("payload") or {}
            token = str(payload.get("token") or "")
            if token:
                self.store.update(Credential(token, str(payload.get("issued_at") or "")),
                                  "采集端")
        elif kind == MessageType.REFRESH_RESULT:
            payload = envelope.get("payload") or {}
            allowed = ("ok", "reason", "attempts", "elapsed_ms")
            self._resolve(str(envelope.get("id") or ""),
                          {key: payload.get(key) for key in allowed})
        else:
            log.warning("采集端发来主服务不处理的消息：%r", kind)

    def _resolve(self, request_id: str, result: dict) -> None:
        future = self._pending.get(request_id)
        if future is not None and not future.done():
            future.set_result(result)

    async def request_refresh(self, wait: float | None = None,
                              rounds: int | None = None) -> dict:
        if not self.connected or self._websocket is None:
            return {"ok": False, "msg": "采集端未连接，无法获取 Token"}
        wait = self.default_wait if wait is None else wait
        rounds = self.default_rounds if rounds is None else rounds
        request_id = f"refresh-{int(time.time() * 1000)}"
        future: asyncio.Future = asyncio.get_running_loop().create_future()
        self._pending[request_id] = future
        started = time.monotonic()
        try:
            await self._websocket.send_json(
                refresh_request(request_id, wait, rounds).to_dict())
            try:
                result = await asyncio.wait_for(future, timeout=wait * rounds + 5.0)
            except asyncio.TimeoutError:
                log.warning("采集端刷新超时：%s", request_id)
                return {"ok": False, "msg": "采集端刷新超时"}
        finally:
            self._pending.pop(request_id, None)
        elapsed_ms = int((time.monotonic() - started) * 1000)
        if result is None:
            return {"ok": False, "msg": "采集端连接已断开，本次获取 Token 已结束",
                    "elapsed_ms": elapsed_ms}
        if not result.get("ok"):
            return {"ok": False,
                    "msg": result.get("reason") or "刷新失败，采集端未捕获新凭证",
                    "elapsed_ms": elapsed_ms}
        return {"ok": True, "msg": "Token 已更新", "token_preview": self.store.preview(),
                "elapsed_ms": elapsed_ms}
