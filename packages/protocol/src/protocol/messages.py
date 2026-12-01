"""主服务与采集端之间的消息定义。

    两端只共享这一份定义：采集端不知道场馆与订单，主服务不知道窗口与 mitmproxy。
    请求与应答都用请求 ID 关联；连接断开时，未完成的请求由两端各自以明确错误结束。
"""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
from enum import StrEnum
from typing import Any


# 每轮先操作窗口，再等待 refresh_request.wait 秒接收凭证。
WINDOW_REFRESH_BUDGET_SEC = 7.0


class MessageType(StrEnum):
    HELLO = "hello"
    REFRESH_REQUEST = "refresh_request"
    REFRESH_RESULT = "refresh_result"
    CREDENTIAL_REPORT = "credential_report"


@dataclass(frozen=True)
class Envelope:
    type: MessageType
    id: str
    payload: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {"type": str(self.type), "id": self.id, "payload": self.payload}

    @classmethod
    def from_dict(cls, raw: Any) -> "Envelope":
        if not isinstance(raw, dict):
            raise ValueError("消息不是 JSON 对象")
        try:
            kind = MessageType(raw.get("type"))
        except ValueError:
            raise ValueError(f"未知消息类型 {raw.get('type')!r}") from None
        request_id = raw.get("id")
        payload = raw.get("payload") or {}
        if not isinstance(request_id, str) or not isinstance(payload, dict):
            raise ValueError("消息缺少字符串 id 或 payload 不是对象")
        return cls(kind, request_id, payload)


@dataclass(frozen=True)
class Credential:
    token: str
    issued_at: str


@dataclass(frozen=True)
class RefreshRequest:
    wait: float
    rounds: int


@dataclass(frozen=True)
class RefreshResult:
    ok: bool
    reason: str = ""
    attempts: int = 0
    elapsed_ms: int = 0


def hello(device: str) -> Envelope:
    return Envelope(MessageType.HELLO, "", {"device": device})


def credential_report(credential: Credential) -> Envelope:
    return Envelope(MessageType.CREDENTIAL_REPORT, "",
                    asdict(credential))


def refresh_request(request_id: str, wait: float, rounds: int) -> Envelope:
    return Envelope(MessageType.REFRESH_REQUEST, request_id,
                    asdict(RefreshRequest(wait, rounds)))


def refresh_result(request_id: str, ok: bool, reason: str = "",
                   attempts: int = 0, elapsed_ms: int = 0) -> Envelope:
    return Envelope(MessageType.REFRESH_RESULT, request_id,
                    asdict(RefreshResult(ok, reason, attempts, elapsed_ms)))
