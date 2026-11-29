"""离线验证底座：假服务端 + 独立工作目录。

    HAR 里的真实响应被改写成了 fixtures/venue_api.json（只保留结构与字段，
    人员姓名/手机号等已替换为占位值），服务端按这份结构返回。
    所有测试都在 tmp_path 里的 config.toml 上运行，不触碰用户的真实配置，
    也不发出任何真实请求。
"""
from __future__ import annotations

import json
import shutil
import sys
from datetime import datetime, timedelta
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

FIXTURES = Path(__file__).parent / "fixtures"


class FakeResponse:
    def __init__(self, payload: dict, status_code: int = 200):
        self._payload = payload
        self.status_code = status_code
        self.text = json.dumps(payload, ensure_ascii=False)

    def json(self):
        return self._payload


class FakeServer:
    """记录每一个经过 cffi session 的请求，并按接口返回预设响应。"""

    def __init__(self):
        self.calls: list[dict] = []
        self.token = "tok-new-0000"
        self.saved_orders: list[dict] = []
        self.orders: list[dict] = []
        self.save_reply: dict | None = None
        self.unavailable: set[str] = set()

    # ── 记录 ──
    def of(self, endpoint: str) -> list[dict]:
        return [c for c in self.calls if c["url"].endswith("/" + endpoint)]

    async def get(self, url, *, params=None, **kwargs):
        self.calls.append({"method": "GET", "url": url, "params": params})
        endpoint = url.rsplit("/", 1)[-1]
        if endpoint in self.unavailable:
            raise ConnectionError(f"{endpoint} unreachable")
        if endpoint == "getOrderPageListByParam":
            return FakeResponse({"success": True, "code": 200,
                                 "data": {"records": list(self.orders), "pages": 1}})
        raise AssertionError(f"unexpected GET {url}")

    async def post(self, url, *, params=None, json=None, **kwargs):
        self.calls.append({"method": "POST", "url": url, "params": params, "json": json})
        endpoint = url.rsplit("/", 1)[-1]
        if endpoint == "saveOrder":
            self.saved_orders.append(json)
            if self.save_reply is not None:
                return FakeResponse(self.save_reply)
            return FakeResponse(SAVE_OK)
        raise AssertionError(f"unexpected POST {url}")

    def close(self):
        return None


SAVE_OK = {"success": True, "code": 200, "msg": "操作成功",
           "data": {"id": "2126974020653015042", "status": 2}}


def load_api() -> dict:
    return json.loads((FIXTURES / "venue_api.json").read_text(encoding="utf-8"))


def query_reply(ground_id: str, date: str) -> dict:
    """getOrderTimeConfigList 的成功响应：把 fixture 的配置平移到目标日期。"""
    api = load_api()["time_config"]
    fixture_date = api["configList"][0]["date"]
    payload = json.loads(json.dumps(api))
    for cfg in payload["configList"]:
        cfg["date"] = date if cfg["date"] == fixture_date else date
    return {"success": True, "code": 200, "msg": "操作成功", "data": payload}


def iso(days: int = 0) -> str:
    return (datetime.now() + timedelta(days=days)).strftime("%Y-%m-%d")


@pytest.fixture()
def with_token(workdir):
    """写入一个占位 Token：下单流程只在已登录时才走。"""
    text = (workdir / "config.toml").read_text(encoding="utf-8")
    (workdir / "config.toml").write_text(
        text.replace('token = ""', SERVICE_CONFIG), encoding="utf-8")


@pytest.fixture()
def workdir(tmp_path, monkeypatch):
    """每个测试一个独立目录：CONFIG_PATH 与日志都落在 tmp_path。"""
    import utils

    config = tmp_path / "config.toml"
    shutil.copy(ROOT / "config.example.toml", config)
    monkeypatch.setattr(utils, "CONFIG_PATH", config)
    (tmp_path / "logs").mkdir(exist_ok=True)
    return tmp_path


@pytest.fixture()
def server(monkeypatch):
    import engine
    import utils

    fake = FakeServer()
    monkeypatch.setattr(utils, "limited_get", fake.get)
    monkeypatch.setattr(utils, "get_cffi_session", lambda: fake)
    # 验证码离线求解：固定 VID，不访问网络
    async def vid_once(timeout=2.0, impersonate="chrome"):
        return "vid-offline", {}

    monkeypatch.setattr(engine, "get_vid_once", vid_once)
    return fake


SERVICE_CONFIG = 'token = "tok-test-0001"'


@pytest.fixture()
def engine_obj(workdir, server, monkeypatch, request):
    import engine

    # 测试里不启动 lifespan：只替换引擎，避免真实 mitmdump / 配置监听。
    if "with_token" in request.fixturenames:
        request.getfixturevalue("with_token")
    monkeypatch.setattr(engine, "spawn_mitmdump", lambda: None)
    monkeypatch.setattr(engine, "port_listening", lambda host, port, timeout=0.4: False)
    engine.bus = engine.EventBus()
    eng = engine.Engine()
    eng.reload_config(force=True)
    # app.py 在导入时绑定 engine 单例：直接把它替换为测试实例（共享同一模块对象），
    # 并按新实例重建任务表，避免持有模块导入期的旧绑定。
    import app as app_module

    monkeypatch.setattr(app_module, "engine", eng)
    monkeypatch.setattr(app_module, "VENUE_JOBS", {
        "auto": (eng.start_auto, eng.stop_auto),
        "leak": (eng.start_leak, eng.stop_leak),
        "refresh": (eng.start_refresh, eng.stop_refresh),
    })
    monkeypatch.setattr(app_module, "GLOBAL_JOBS",
                        {"vid": (eng.start_vid_pool, eng.stop_vid_pool)})
    return eng


def write_config(path: Path, text: str) -> None:
    path.write_text(text, encoding="utf-8")
