"""主服务与采集端之间的消息定义。

    两端只共享这一份定义：采集端不知道场馆与订单，主服务不知道窗口与 mitmproxy。
    连接由主服务发起：采集端在本机监听 WebSocket，主服务拨号并主动握手。
    刷新请求与结果用请求 ID 关联；凭证上报是独立事件，不与刷新请求绑定。

    凭证只有一种形态：token、签发时间与用户资料。初始化时一次提供完整凭证；
    平台重新签发 Token 时只替换 token 与 issued_at，用户资料沿用已捕获的值。

    刷新事务完全属于主服务：采集端只执行一次窗口操作并回答"是否发出刷新快捷键"，
    是否拿到新 Token 由主服务比较凭证上报前后的 token 判断。
"""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
from enum import StrEnum
from typing import Any


# 主服务连接后第一句话的协议版本；两端版本不一致时拒绝握手，避免静默不兼容。
PROTOCOL_VERSION = 2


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

    def with_token(self, token: str, issued_at: str) -> "Credential":
        """平台重新签发 Token：只替换 token 与签发时间，用户资料沿用已捕获的值。"""
        return Credential(token=token, issued_at=issued_at, user=self.user)


@dataclass(frozen=True)
class RefreshResult:
    """一次窗口刷新的结果：是否成功发出刷新快捷键；失败时给出原因。"""

    ok: bool
    reason: str = ""
    elapsed_ms: int = 0


def hello(protocol: int = PROTOCOL_VERSION) -> Envelope:
    return Envelope(MessageType.HELLO, "", {"protocol": protocol})


def credential_report(credential: Credential) -> Envelope:
    # asdict 递归展开 UserInfo，payload 就是 Credential.from_dict 的输入格式。
    return Envelope(MessageType.CREDENTIAL_REPORT, "",
                    asdict(credential))


def refresh_request(request_id: str) -> Envelope:
    return Envelope(MessageType.REFRESH_REQUEST, request_id)


def refresh_result(request_id: str, ok: bool, reason: str = "",
                   elapsed_ms: int = 0) -> Envelope:
    return Envelope(MessageType.REFRESH_RESULT, request_id,
                    asdict(RefreshResult(ok, reason, elapsed_ms)))
