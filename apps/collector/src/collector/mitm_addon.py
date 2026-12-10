"""mitmproxy 插件：捕获平台的完整凭证，投递给采集端主进程。

    两条互相独立的路径：

    - Token 更新：平台重新签发 Token 时 `getUserIdByCode` 的响应给出新 Token，只投递
      Token 与签发时间；用户资料由采集端沿用初始化得到的值。
    - 初始化：用户本人登录后的业务请求携带 userid 与 token，同一次请求的用户资料
      响应给出身份字段；二者属于同一个已认证会话，资料齐全时投递完整凭证。

    普通业务请求携带的旧 Token 不参与刷新上报，不会覆盖已经捕获的新 Token。
    是否接受初始化凭证由采集端决定，本插件不保存任何状态。凭证与用户资料只投递到
    采集端回环地址，不写入日志。

    由采集端在本机拉起，不作为独立程序运行。
"""
from __future__ import annotations

import logging
from datetime import datetime
from typing import Any

import httpx

from protocol.messages import ReservationSite

from collector.settings import INBOX_TIMEOUT, Settings, inbox_url


log = logging.getLogger("mitm")

TOKEN_API = "/api/blade-app/qywx/getUserIdByCode"
# 投递地址由采集端作为脚本参数传入；缺省值是默认的本地接收端。
INBOX = inbox_url(Settings.inbox_host, Settings.inbox_port)
# 采集端用户字段 → 平台用户资料字段。
USER_FIELDS = {"id": "code", "customer_id": "id", "name": "name", "tel": "tel"}


def running() -> None:
    log.info("[TOKEN] 规则：目标主机 %s，投递 %s", ReservationSite.host, INBOX)


def done() -> None:
    log.info("[TOKEN] 插件已退出")
    _inbox.close()


# 投递只走本机回环：不读取环境变量里的代理设置。
# 发送方与接收方共用 INBOX_TIMEOUT：接收端没有在这个时限内应答，这次投递就按失败处理。
_inbox = httpx.Client(timeout=INBOX_TIMEOUT, trust_env=False)


def is_target_response(flow) -> bool:
    """只处理目标域名上的成功响应。"""
    return (flow.request.pretty_host == ReservationSite.host
            and flow.response is not None
            and flow.response.status_code == 200)


def is_token_issuance_response(flow) -> bool:
    """平台重新签发 Token 的响应。"""
    return flow.request.path.split("?")[0] == TOKEN_API


def parse_token_update(flow) -> dict | None:
    """签发响应 → 投递体；只接受成功响应里非空的新 Token。"""
    data = _success_data(flow)
    token = data.get("token") if data is not None else None
    if not isinstance(token, str) or not token:
        return None
    return {"kind": "token", "token": token, "issued_at": _stamp()}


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
        log.info("[TOKEN] 用户资料不完整，等待下一次响应")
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
        return
    except httpx.HTTPError as failed:
        log.warning("[TOKEN] 投递失败：%s（%s）", update["kind"], type(failed).__name__)
        return
    log.info("[TOKEN] 已投递 %s", update["kind"])


def request(flow) -> None:
    if flow.request.pretty_host == ReservationSite.host:
        log.info("[TOKEN] 请求 %s %s",
                 flow.request.method,
                 flow.request.path.split("?")[0])


def response(flow) -> None:
    if flow.request.pretty_host == ReservationSite.host:
        log.info("[TOKEN] 响应 %s HTTP %s",
                 flow.request.path.split("?")[0],
                 flow.response.status_code)
    if not is_target_response(flow):
        return

    # 两条路径的相似结构直接展开：初始化必须始终可用（采集端重启后需要重新取得完整凭证）。
    if is_token_issuance_response(flow):
        update = parse_token_update(flow)
    else:
        update = parse_initial_credential(flow)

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
