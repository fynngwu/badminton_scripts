"""主服务与采集端之间的消息定义。

    两端只共享这一份定义：采集端不知道场馆与订单，主服务不知道窗口与 mitmproxy。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any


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


@dataclass(frozen=True)
class Credential:
    token: str
    issued_at: str


def credential_report(credential: Credential, request_id: str = "") -> Envelope:
    return Envelope(
        type=MessageType.CREDENTIAL_REPORT,
        id=request_id,
        payload={"token": credential.token, "issued_at": credential.issued_at},
    )


def refresh_request(request_id: str, wait: float, rounds: int) -> Envelope:
    return Envelope(
        type=MessageType.REFRESH_REQUEST,
        id=request_id,
        payload={"wait": wait, "rounds": rounds},
    )


def refresh_result(request_id: str, ok: bool, reason: str = "",
                   attempts: int = 0, elapsed_ms: int = 0) -> Envelope:
    return Envelope(
        type=MessageType.REFRESH_RESULT,
        id=request_id,
        payload={"ok": ok, "reason": reason, "attempts": attempts,
                 "elapsed_ms": elapsed_ms},
    )
