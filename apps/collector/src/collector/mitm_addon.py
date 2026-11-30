"""mitmproxy 插件：捕获平台签发的 Token 与用户资料，投递给采集端主进程。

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

    print(f"[collector] 规则: mode={ctx.options.mode} | 目标主机 {RESERVATION_HOST}", file=sys.stderr, flush=True)


def _payload(flow) -> dict | None:
    try:
        payload = flow.response.json()
    except (ValueError, AttributeError):
        return None
    return payload if isinstance(payload, dict) else None


def _issued_token(flow) -> str | None:
    if not flow.response or flow.response.status_code != 200:
        return None
    payload = _payload(flow)
    if not payload or payload.get("success") is not True:
        return None
    data = payload.get("data")
    token = data.get("token") if isinstance(data, dict) else None
    return token if isinstance(token, str) and token else None


def _deliver(body: dict) -> None:
    request = urllib.request.Request(
        INBOX, data=json.dumps(body).encode("utf-8"),
        headers={"Content-Type": "application/json"}, method="POST")
    with urllib.request.urlopen(request, timeout=3):
        pass


def _capture_issued_token(flow) -> None:
    if flow.request.pretty_host != RESERVATION_HOST:
        return
    if flow.request.query.get("token") is not None:
        return
    token = _issued_token(flow)
    if not token:
        return
    try:
        _deliver({"token": token, "issued_at": time.strftime("%Y-%m-%d %H:%M:%S")})
        print(f"[{time.strftime('%H:%M:%S')}] [TOKEN] 交付 {token[:8]}...", file=sys.stderr, flush=True)
    except OSError as delivery_failed:
        print(f"[TOKEN] 投递失败: {delivery_failed}", file=sys.stderr, flush=True)


def response(flow) -> None:
    _capture_issued_token(flow)
