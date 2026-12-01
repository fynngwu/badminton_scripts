"""mitmproxy 插件：捕获平台的完整凭证，投递给采集端主进程。

    初始化与刷新分成两个入口：

    - 初始化：复用原有采集机制。用户本人登录后的业务请求携带 userid 与 token，
      同一次请求的用户资料响应给出身份字段；二者属于同一个已认证会话，
      资料齐全后一次性投递完整凭证。
    - 刷新：平台重新签发 Token 时 `getUserIdByCode` 的响应给出新 Token，只更新
      Token 与签发时间，沿用初始化得到的用户资料。

    普通业务请求携带的旧 Token 不参与刷新上报，不会覆盖已经捕获的新 Token。

    由采集端在本机拉起，不作为独立程序运行。
"""
from __future__ import annotations

import json
import os
import sys
import time
import urllib.request

RESERVATION_HOST = "reservation.sustech.edu.cn"
TOKEN_API = "/api/blade-app/qywx/getUserIdByCode"
PROFILE_API = "/api/blade-app/qywx/getUserInfoByUserid"
INBOX = os.environ.get("COLLECTOR_INBOX", "http://127.0.0.1:8765/credential")

# 初始化完成后置位（作用在 mitmdump 进程内）；之后只接受刷新入口。
initialized = False


def running() -> None:
    from mitmproxy import ctx

    print(f"[collector] 规则: mode={ctx.options.mode} | 目标主机 {RESERVATION_HOST}",
          file=sys.stderr, flush=True)


def _stamp() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S")


def _text(value) -> str:
    return "" if value is None else str(value)


def _payload(flow) -> dict | None:
    try:
        payload = flow.response.json()
    except (ValueError, AttributeError):
        return None
    return payload if isinstance(payload, dict) else None


def _user_from(data) -> dict | None:
    """响应 data → 用户资料；初始化必需字段任一缺失就不是可用资料。"""
    if not isinstance(data, dict):
        return None
    user = {"id": _text(data.get("code")), "customer_id": _text(data.get("id")),
            "name": _text(data.get("name")), "tel": _text(data.get("tel"))}
    return user if all(user.values()) else None


def _deliver(credentials: dict) -> bool:
    request = urllib.request.Request(
        INBOX, data=json.dumps(credentials).encode("utf-8"),
        headers={"Content-Type": "application/json"}, method="POST")
    stamp = time.strftime("%H:%M:%S")
    try:
        with urllib.request.urlopen(request, timeout=3):
            pass
    except OSError as failed:
        print(f"[{stamp}] [TOKEN] 投递失败: {failed}", file=sys.stderr, flush=True)
        return False
    print(f"[{stamp}] [TOKEN] 已交付凭证 {credentials['kind']}", file=sys.stderr, flush=True)
    return True


def parse_issued_token(flow) -> str | None:
    """`getUserIdByCode` 成功响应里的新 Token。"""
    payload = _payload(flow)
    if not payload or payload.get("success") is not True:
        return None
    data = payload.get("data")
    token = data.get("token") if isinstance(data, dict) else None
    return token if isinstance(token, str) and token else None


def deliver_new_token(token: str) -> None:
    _deliver({"kind": "token", "token": token, "issued_at": _stamp()})


def capture_new_token(flow) -> None:
    token = parse_issued_token(flow)
    if token:
        deliver_new_token(token)


def capture_initial_credentials(flow) -> None:
    """原有初始化采集：同一次请求的 userid + token 与用户资料响应组成完整凭证。"""
    global initialized
    token = _text(flow.request.query.get("token"))
    user_id = _text(flow.request.query.get("userid"))
    if not token or not user_id:
        return
    payload = _payload(flow)
    if not payload or payload.get("success") is not True:
        return
    data = payload.get("data")
    user = _user_from(data)
    if user is None:
        print(f"[{time.strftime('%H:%M:%S')}] [TOKEN] 用户资料不完整，等待下一次响应",
              file=sys.stderr, flush=True)
        return
    echoed = data.get("token")
    if isinstance(echoed, str) and echoed and echoed != token:
        # 响应里的 Token 与请求不一致说明会话已被替换，这份资料不属于该 Token。
        return
    if _deliver({"kind": "credential", "token": token, "issued_at": _stamp(), "user": user}):
        # 投递成功才算初始化完成；失败时继续等待后续响应。
        initialized = True


def response(flow) -> None:
    if flow.request.pretty_host != RESERVATION_HOST:
        return
    if flow.response is None or flow.response.status_code != 200:
        return

    path = flow.request.path.split("?")[0]

    if path == TOKEN_API:
        capture_new_token(flow)
    elif not initialized:
        capture_initial_credentials(flow)
