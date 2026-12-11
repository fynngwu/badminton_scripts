"""主服务与采集端之间的消息定义。

    两端只共享这一份定义：采集端不知道场馆与订单，主服务不知道窗口与 mitmproxy。
    连接由主服务发起：采集端在本机监听 WebSocket，主服务拨号并主动握手。
    完整凭证与签发事件分别上报。主服务按请求 ID 匹配窗口回执，再用采集机上的
    请求接收时间与 HTTP 请求开始时间关联实时签发事件。
"""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
from enum import StrEnum
from typing import Any


# 主服务连接后第一句话的协议版本；两端版本不一致时拒绝握手，避免静默不兼容。
PROTOCOL_VERSION = 3


class ReservationSite(StrEnum):
    """采集端操作的预约站点：mitm 过滤与窗口查找共用同一份定义。

        窗口标题只用于定位，不是业务判断；界面文案来自站点本身，随站点一起维护。
    """

    host = "reservation.sustech.edu.cn"
    nav_title = "场地预约"
    search_title = "请输入搜索的场馆"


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
class UserInfo:
    """登录账号的身份信息，全部取自用户本人登录会话中的用户资料接口。

        四个字段都是字符串：平台 ID 是 19 位整数，转成数字会丢失精度，也避免
        电话号码被前导零或格式处理改写。
    """

    id: str
    customer_id: str
    name: str
    tel: str

    @classmethod
    def from_dict(cls, raw: Any) -> "UserInfo":
        if not isinstance(raw, dict):
            raise ValueError("用户信息不是 JSON 对象")
        fields = {}
        for name in ("id", "customer_id", "name", "tel"):
            value = raw.get(name)
            if not isinstance(value, str) or not value:
                raise ValueError(f"用户信息缺少字段 {name}")
            fields[name] = value
        return cls(**fields)


@dataclass(frozen=True)
class Credential:
    """一次登录会话的完整凭证：token、签发时间与账号身份。

        平台把 token 放在业务请求的查询参数里，同一个会话内恒定。用户资料必须
        来自同一个会话，token 与 user 一起才能完成鉴权与业务查询。
    """

    token: str
    issued_at: str
    user: UserInfo

    @classmethod
    def from_dict(cls, raw: Any) -> "Credential":
        """从消息 payload（或本地投递的 JSON）恢复凭证。"""
        if not isinstance(raw, dict):
            raise ValueError("凭证不是 JSON 对象")
        token = raw.get("token")
        issued_at = raw.get("issued_at")
        if not isinstance(token, str) or not token:
            raise ValueError("凭证缺少 token")
        if not isinstance(issued_at, str):
            raise ValueError("凭证缺少 issued_at")
        return cls(token=token, issued_at=issued_at,
                   user=UserInfo.from_dict(raw.get("user")))


@dataclass(frozen=True)
class TokenUpdate:
    token: str
    issued_at: str
    request_started_at: float


CredentialUpdate = Credential | TokenUpdate


def parse_credential_update(payload: Any) -> CredentialUpdate:
    if not isinstance(payload, dict):
        raise ValueError("投递内容不是 JSON 对象")
    if payload.get("kind") == "credential":
        return Credential.from_dict(payload)
    token, issued_at = payload.get("token"), payload.get("issued_at")
    started_at = payload.get("request_started_at")
    if (payload.get("kind") != "token" or not isinstance(token, str) or not token
            or not isinstance(issued_at, str) or type(started_at) not in (int, float)
            or not 0 < started_at < float("inf")):
        raise ValueError("签发事件类型或字段无效")
    return TokenUpdate(token, issued_at, started_at)


@dataclass(frozen=True)
class RefreshResult:
    """一次窗口刷新的结果：是否成功发出刷新快捷键；失败时给出原因。"""

    ok: bool
    received_at: float
    reason: str = ""
    elapsed_ms: int = 0


def hello(protocol: int = PROTOCOL_VERSION) -> Envelope:
    return Envelope(MessageType.HELLO, "", {"protocol": protocol})


def credential_report(update: CredentialUpdate, *, replay: bool = False) -> Envelope:
    payload = asdict(update)
    payload.update(kind="token" if isinstance(update, TokenUpdate) else "credential", replay=replay)
    return Envelope(MessageType.CREDENTIAL_REPORT, "", payload)


def refresh_request(request_id: str) -> Envelope:
    return Envelope(MessageType.REFRESH_REQUEST, request_id)


def refresh_result(request_id: str, ok: bool, reason: str = "",
                   elapsed_ms: int = 0, *, received_at: float) -> Envelope:
    return Envelope(MessageType.REFRESH_RESULT, request_id,
                    asdict(RefreshResult(ok, received_at, reason, elapsed_ms)))
