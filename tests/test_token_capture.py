"""mitm 插件的凭证写入：Token 与用户资料互不覆盖。"""
from __future__ import annotations

import os
import tomllib
from types import SimpleNamespace

import mitm_addon
import utils


def _flow(path: str, payload: dict):
    return SimpleNamespace(
        request=SimpleNamespace(pretty_host=utils.RESERVATION_HOST, path=path, query={}),
        response=SimpleNamespace(status_code=200, json=lambda: payload),
    )


def test_profile_capture_does_not_overwrite_new_token(workdir):
    path = workdir / "config.toml"
    text = path.read_text(encoding="utf-8").replace(
        'token = ""', 'token = "old-token"')
    path.write_text(text, encoding="utf-8")

    # 签发响应：只写 [order].token，不动用户资料
    os.utime(path, ns=(1_000_000_000, 1_000_000_000))
    mitm_addon._capture_issued_token(_flow(
        "/api/blade-app/qywx/login",
        {"success": True, "data": {"token": "new-token"}}))
    data = tomllib.loads(path.read_text(encoding="utf-8"))
    assert data["order"]["token"] == "new-token"
    assert data["user"]["id"] == "YOUR_USER_ID"
    # 外部写入必须更新 mtime，运行中的服务才会重载新凭证
    assert path.stat().st_mtime_ns > 1_000_000_000

    # 资料响应即使携带旧 Token，也只更新 [user]
    os.utime(path, ns=(1_000_000_000, 1_000_000_000))
    mitm_addon._capture_profile(_flow(
        mitm_addon.PROFILE_API,
        {"success": True, "data": {
            "code": "U1", "id": "C1", "name": "张三",
            "tel": "13800000000", "token": "old-token"}}))
    data = tomllib.loads(path.read_text(encoding="utf-8"))
    assert data["order"]["token"] == "new-token"
    assert data["user"] == {"id": "U1", "customer_id": "C1",
                            "name": "张三", "tel": "13800000000"}
    assert path.stat().st_mtime_ns > 1_000_000_000
