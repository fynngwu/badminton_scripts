"""mitmproxy 插件：捕获平台签发的 Token 与登录会话的用户资料，投递给采集端主进程。

    用户资料只取自 PROFILE_API 在用户本人在线会话中的成功响应：请求携带的 token
    决定资料归属，响应里的 data 提供身份字段。因此 Token 与用户资料一定来自同一个
    已认证会话，不查询、不猜测、也不复用别的账号。

    由采集端在本机拉起，不作为独立程序运行。
"""
from __future__ import annotations

import json
import os
import sys
import time
import urllib.request

RESERVATION_HOST = "reservation.sustech.edu.cn"
PROFILE_API = "/api/blade-app/qywx/getUserInfoByUserid"
INBOX = os.environ.get("COLLECTOR_INBOX", "http://127.0.0.1:8765/credential")


def running() -> None:
    from mitmproxy import ctx

    print(f"[collector] 规则: mode={ctx.options.mode} | 目标主机 {RESERVATION_HOST}",
          file=sys.stderr, flush=True)


# token → 该会话已确认的用户资料；只在该 token 的 PROFILE_API 响应到达时写入。
_known_users: dict[str, dict] = {}
_MAX_KNOWN_USERS = 8
# 收到新 Token 但资料尚未到达：token → 投递时使用的签发时间。
_pending_tokens: dict[str, str] = {}
# 最近一次上报的完整凭证；token 与用户资料都相同的重复投递直接忽略。
_reported: dict | None = None


def _now() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S")


def _text(value) -> str:
    return "" if value is None else str(value)


def _payload(flow) -> dict | None:
    try:
        payload = flow.response.json()
    except (ValueError, AttributeError):
        return None
    return payload if isinstance(payload, dict) else None


def _user_from(data: dict) -> dict | None:
    """响应 data → UserInfo 字段；任一字段缺失都不是可用的身份资料。"""
    user = {"id": _text(data.get("code")), "customer_id": _text(data.get("id")),
            "name": _text(data.get("name")), "tel": _text(data.get("tel"))}
    return user if all(user.values()) else None


def _issued_token(flow) -> tuple[str, str] | None:
    """(token, 签发时间)：平台签发 Token 的成功响应。

        签发响应里的 data 属于账号绑定接口，身份字段不能由它单独确认；该 token
        记为待上报，等同一会话的 PROFILE_API 响应补齐资料后才组成凭证。
    """
    payload = _payload(flow)
    if not payload or payload.get("success") is not True:
        return None
    data = payload.get("data")
    if not isinstance(data, dict):
        return None
    token = data.get("token")
    if not isinstance(token, str) or not token:
        return None
    return token, _now()


def _profile(flow) -> tuple[str, dict] | None:
    """(token, 用户资料)：PROFILE_API 成功响应，token 取自该次请求。"""
    token = _text(flow.request.query.get("token"))
    payload = _payload(flow)
    if not token or not payload or payload.get("success") is not True:
        return None
    data = payload.get("data")
    if not isinstance(data, dict):
        return None
    user = _user_from(data)
    if user is None:
        return None
    echoed = data.get("token")
    if isinstance(echoed, str) and echoed and echoed != token:
        # 响应里的 token 与请求不一致说明会话已被替换，这份资料不属于该 token。
        return None
    return token, user


def _deliver(credential: dict) -> bool:
    request = urllib.request.Request(
        INBOX, data=json.dumps(credential).encode("utf-8"),
        headers={"Content-Type": "application/json"}, method="POST")
    try:
        with urllib.request.urlopen(request, timeout=3):
            pass
    except OSError as delivery_failed:
        print(f"[{time.strftime('%H:%M:%S')}] [TOKEN] 投递失败: {delivery_failed}",
              file=sys.stderr, flush=True)
        return False
    print(f"[{time.strftime('%H:%M:%S')}] [TOKEN] 已交付完整凭证（含用户资料）",
          file=sys.stderr, flush=True)
    return True


def _report(token: str, issued_at: str, user: dict) -> None:
    global _reported
    credential = {"token": token, "issued_at": issued_at, "user": user}
    if _reported is not None and _reported["token"] == token and _reported["user"] == user:
        return
    if _deliver(credential):
        _reported = credential
        _pending_tokens.pop(token, None)


def _remember(token: str, user: dict) -> None:
    """记录会话关联；只保留本次运行中最近的几次，避免长期积累过期 Token。"""
    _known_users.pop(token, None)
    _known_users[token] = user
    while len(_known_users) > _MAX_KNOWN_USERS:
        _known_users.pop(next(iter(_known_users)))


def _capture_user(flow) -> None:
    """PROFILE_API 响应：记录该会话的用户资料，并补齐等待中的同会话 Token。

        同一 token 的资料变化（身份切换后重新登录）也立即上报，避免主服务继续
        使用旧账号的场馆配置。
    """
    profile = _profile(flow)
    if profile is None:
        return
    token, user = profile
    changed = _known_users.get(token) != user
    _remember(token, user)
    issued_at = _pending_tokens.get(token)
    if issued_at is not None:
        _report(token, issued_at, user)
    elif changed:
        _report(token, _now(), user)


def _capture_token(flow) -> None:
    """签发 Token 的响应：先记为待上报，等同一会话的 PROFILE_API 响应完成组装。"""
    issued = _issued_token(flow)
    if issued is None:
        return
    token, issued_at = issued
    # 同一会话重复签发时保留最早的签发时间；复用资料时同样使用这个签发时间。
    issued_at = _pending_tokens.setdefault(token, issued_at)
    if token in _known_users:
        _report(token, issued_at, _known_users[token])


def response(flow) -> None:
    if flow.request.pretty_host != RESERVATION_HOST:
        return
    if flow.response is None or flow.response.status_code != 200:
        return
    if flow.request.path.split("?", 1)[0] == PROFILE_API:
        _capture_user(flow)
        return
    _capture_token(flow)
