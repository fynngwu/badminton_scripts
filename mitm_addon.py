"""mitm_addon.py — mitmproxy 入口。

- response: 捕获平台签发的 Token 与 getUserInfoByUserid 的用户资料，自动写入 config.toml。
- running:  启动时把实际生效的规则打到日志，判断「抓不到 Token」是否方向配错。

实机验证窗口刷新：
    python mitm_addon.py refresh
结果写入 logs/debug.log，可直接用于诊断报告。
"""
from __future__ import annotations

import json
import logging
import sys
import time

from utils import (RESERVATION_HOST, ConfigWrite, read_config_dict,
                   write_config, write_string)

log = logging.getLogger("court")


PROFILE_API = "/api/blade-app/qywx/getUserInfoByUserid"


def running() -> None:  # type: ignore[no-untyped-def]
    from mitmproxy import ctx

    mode = ctx.options.mode
    log.info("[mitm] 规则: mode=%s | 目标主机 %s", mode, RESERVATION_HOST)


def _payload(flow):  # type: ignore[no-untyped-def]
    try:
        return flow.response.json()
    except Exception:
        try:
            return json.loads(flow.response.get_text())
        except Exception:
            return None


def _issued_token(flow) -> str | None:  # type: ignore[no-untyped-def]
    if not flow.response or flow.response.status_code != 200:
        return None
    payload = _payload(flow)
    if not isinstance(payload, dict) or payload.get("success") is not True:
        return None
    data = payload.get("data")
    token = data.get("token") if isinstance(data, dict) else None
    return token if isinstance(token, str) and token else None


def _capture_issued_token(flow) -> None:  # type: ignore[no-untyped-def]
    try:
        if flow.request.pretty_host != RESERVATION_HOST:
            return
        token = _issued_token(flow)
        if not token:
            return

        if flow.request.query.get("token") is not None:
            return
        path = flow.request.path.split("?", 1)[0]
        stamp = time.strftime("%H:%M:%S")

        if _current_token() == token:
            return
        write_string("order", "token", token, preserve_mtime=False)
        print(f"[{stamp}] [TOKEN] 签发成功 {token[:8]}... {path}")
    except Exception as e:
        print(f"[TOKEN] 写入失败: {e}", file=sys.stderr)


def _current_token() -> str:
    return str(read_config_dict().get("order", {}).get("token", "") or "")


def _capture_profile(flow) -> None:  # type: ignore[no-untyped-def]
    try:
        if flow.request.pretty_host != RESERVATION_HOST:
            return
        if flow.request.path.split("?", 1)[0] != PROFILE_API:
            return
        if not flow.response or flow.response.status_code != 200:
            return

        payload = _payload(flow)
        if not isinstance(payload, dict) or not payload.get("success"):
            return
        data = payload.get("data")
        if not isinstance(data, dict):
            return

        profile = {
            "id": data.get("code"),
            "customer_id": data.get("id"),
            "name": data.get("name"),
            "tel": data.get("tel"),
        }
        missing = [key for key, value in profile.items() if value in (None, "")]
        if missing:
            raise RuntimeError("用户资料缺少字段: " + ", ".join(missing))

        # getUserInfoByUserid 不签发 Token：只更新用户资料，绝不触碰 [order].token。
        write_config(*(ConfigWrite("user", key, str(value))
                       for key, value in profile.items()),
                     preserve_mtime=False)

        print(
            f"[{time.strftime('%H:%M:%S')}] [PROFILE] "
            f"自动配置成功 id={data['code']}"
        )
    except Exception as e:
        print(f"[PROFILE] 自动配置失败: {e}", file=sys.stderr)


def response(flow) -> None:  # type: ignore[no-untyped-def]
    _capture_issued_token(flow)
    _capture_profile(flow)


def _self_check() -> int:
    """实机自检：窗口刷新 + 3 秒内是否真的换发了新 Token。

    「已发出 Ctrl+R」不代表页面真的刷新了，只有拿到不同的新 Token 才算成功。
    """
    from utils import ROOT, refresh_window

    (ROOT / "logs").mkdir(exist_ok=True)
    handler = logging.FileHandler(ROOT / "logs" / "debug.log", encoding="utf-8")
    handler.setFormatter(logging.Formatter(
        "[%(asctime)s] [%(levelname)s] %(message)s", datefmt="%Y-%m-%d %H:%M:%S"))
    log.setLevel(logging.DEBUG)
    log.addHandler(handler)

    def current_token() -> str:
        try:
            return str(read_config_dict().get("order", {}).get("token", "") or "")
        except Exception:
            return ""

    old = current_token()
    log.info("[自检] 开始窗口刷新（当前 Token=%s）", (old[:8] + "...") if old else "无")
    started = time.monotonic()
    sent = refresh_window()
    window_ms = (time.monotonic() - started) * 1000
    if not sent:
        log.warning("[自检] 结果=失败（窗口操作未走到发送 Ctrl+R，耗时 %.0fms）", window_ms)
        print("❌ 窗口刷新失败：未走到发送 Ctrl+R，失败原因见 logs/debug.log")
        return 1

    sent_at = time.monotonic()
    deadline = sent_at + 3.0
    while time.monotonic() < deadline:
        token = current_token()
        if token and token != old:
            capture_ms = (time.monotonic() - sent_at) * 1000
            total_ms = window_ms + capture_ms
            log.info("[自检] 结果=成功（窗口操作 %.0fms，发送后捕获 %.0fms，合计 %.0fms）",
                     window_ms, capture_ms, total_ms)
            print(f"✅ 窗口已刷新并换发新 Token（窗口操作 {window_ms:.0f}ms，"
                  f"发送后 {capture_ms:.0f}ms 拿到新 Token，合计 {total_ms:.0f}ms）")
            return 0
        time.sleep(0.1)

    log.warning("[自检] 结果=失败（已发送 Ctrl+R，但 3s 内未换发新 Token；"
                "窗口操作 %.0fms）", window_ms)
    print("❌ 已发送 Ctrl+R，但 3 秒内没有新 Token：刷新可能没有生效，见 logs/debug.log")
    return 1


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "refresh":
        sys.exit(_self_check())
    print("用法：")
    print("  python mitm_addon.py refresh")
