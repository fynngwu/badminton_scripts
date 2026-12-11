"""捕获平台的 Token 签发响应与完整初始化凭证，投递到本机采集端。"""
from __future__ import annotations

import logging
from datetime import datetime
from typing import Any

import httpx

from protocol.messages import ReservationSite

from collector.settings import INBOX_TIMEOUT, MITM_READY, Settings, inbox_url


log = logging.getLogger("mitm")

TOKEN_API = "/api/blade-app/qywx/getUserIdByCode"
PROFILE_API = "/api/blade-app/qywx/getUserInfoByUserid"
# 投递地址由采集端作为脚本参数传入；缺省值是默认的本地接收端。
INBOX = inbox_url(Settings.inbox_host, Settings.inbox_port)
# 采集端用户字段 → 平台用户资料字段。
USER_FIELDS = {"id": "code", "customer_id": "id", "name": "name", "tel": "tel"}


def running() -> None:
    print(MITM_READY, flush=True)


def done() -> None:
    _inbox.close()


# 投递只走本机回环：不读取环境变量里的代理设置。
# 发送方与接收方共用 INBOX_TIMEOUT：接收端没有在这个时限内应答，这次投递就按失败处理。
_inbox = httpx.Client(timeout=INBOX_TIMEOUT, trust_env=False)


def is_target_response(flow) -> bool:
    """只处理目标域名上的成功响应。"""
    return (flow.request.pretty_host == ReservationSite.host
            and flow.response is not None
            and flow.response.status_code == 200)


def parse_token_update(flow) -> dict | None:
    """从成功的签发响应提取非空 Token。"""
    data = _success_data(flow)
    token = data.get("token") if data is not None else None
    if not isinstance(token, str) or not token:
        return None
    return {"kind": "token", "token": token, "issued_at": _stamp(),
            "request_started_at": flow.request.timestamp_start}


def parse_initial_credential(flow) -> dict | None:
    """业务请求 + 用户资料响应 → 完整凭证投递体。

        请求里的 token 与 userid 确定会话归属，响应必须回显同一个 Token（或没有回显），
        用户资料的四个字段齐全才算可用资料。任一条件不满足就等待下一次响应。
    """
    token = str(flow.request.query.get("token") or "")
    user_id = str(flow.request.query.get("userid") or "")
    if not token or not user_id:
        return None
    data = _success_data(flow)
    if data is None:
        return None
    user = _user_info(data)
    if user is None:
        return None
    echoed = data.get("token")
    if isinstance(echoed, str) and echoed and echoed != token:
        return None
    return {"kind": "credential", "token": token, "issued_at": _stamp(), "user": user}


def deliver(update: dict) -> None:
    """把投递体 POST 到采集端的本地接收端；失败只记日志，等下一次捕获。"""
    try:
        response = _inbox.post(INBOX, json=update)
        # 采集端拒绝时会回状态与原因；只记录状态码，不携带投递体。
        response.raise_for_status()
    except httpx.HTTPStatusError as rejected:
        log.warning("[TOKEN] 投递失败：%s 返回 %d", update["kind"],
                    rejected.response.status_code)
    except httpx.HTTPError as failed:
        log.warning("[TOKEN] 投递失败：%s（%s）", update["kind"], type(failed).__name__)


def response(flow) -> None:
    if not is_target_response(flow):
        return

    path = flow.request.path.partition("?")[0]
    if path == TOKEN_API:
        update = parse_token_update(flow)
    elif path == PROFILE_API:
        update = parse_initial_credential(flow)
    else:
        return

    if update is not None:
        deliver(update)


def _stamp() -> str:
    return datetime.now().astimezone().isoformat(sep=" ", timespec="seconds")


def _success_data(flow) -> dict | None:
    """成功响应里的 data；格式不符时返回 None。"""
    try:
        payload = flow.response.json()
    except (ValueError, AttributeError):
        return None
    if not isinstance(payload, dict) or payload.get("success") is not True:
        return None
    data = payload.get("data")
    return data if isinstance(data, dict) else None


def _user_info(data: dict) -> dict | None:
    """平台用户资料 → 采集端字段；四个必需字段任一缺失就不是可用资料。"""
    user = {name: _text(data.get(source)) for name, source in USER_FIELDS.items()}
    return user if all(user.values()) else None


def _text(value: Any) -> str:
    return "" if value is None else str(value)
