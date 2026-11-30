"""Offline test fixtures: fake reservation server and isolated config file."""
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
    """Record every cffi request and return fixture-shaped responses."""

    def __init__(self):
        self.calls: list[dict] = []
        self.token = "tok-new-0000"
        self.saved_orders: list[dict] = []
        self.orders: list[dict] = []
        self.save_reply: dict | None = None
        self.unavailable: set[str] = set()

    def of(self, endpoint: str) -> list[dict]:
        return [call for call in self.calls if call["url"].endswith("/" + endpoint)]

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


def iso(days: int = 0) -> str:
    return (datetime.now() + timedelta(days=days)).strftime("%Y-%m-%d")


@pytest.fixture()
def with_token(workdir):
    text = (workdir / "config.toml").read_text(encoding="utf-8")
    (workdir / "config.toml").write_text(
        text.replace('token = ""', SERVICE_CONFIG), encoding="utf-8")


@pytest.fixture()
def workdir(tmp_path, monkeypatch):
    import config

    config_path = tmp_path / "config.toml"
    shutil.copy(ROOT / "config.example.toml", config_path)
    monkeypatch.setattr(config, "CONFIG_PATH", config_path)
    (tmp_path / "logs").mkdir(exist_ok=True)
    return tmp_path


@pytest.fixture()
def server(monkeypatch):
    import engine
    import reservation_api

    fake = FakeServer()
    monkeypatch.setattr(reservation_api, "limited_get", fake.get)
    monkeypatch.setattr(reservation_api, "get_cffi_session", lambda: fake)
    monkeypatch.setattr(engine, "get_vid_once",
                        lambda timeout=2.0, impersonate="chrome": _vid())
    return fake


async def _vid():
    return "vid-offline", {}


SERVICE_CONFIG = 'token = "tok-test-0001"'


@pytest.fixture()
def engine_obj(workdir, server, monkeypatch, request):
    import app as app_module
    import engine

    if "with_token" in request.fixturenames:
        request.getfixturevalue("with_token")
    monkeypatch.setattr(engine, "spawn_mitmdump", lambda: None)
    monkeypatch.setattr(engine, "_port_listening", lambda: False)
    eng = engine.Engine()
    eng.reload_config(force=True)
    monkeypatch.setattr(app_module, "engine", eng)
    monkeypatch.setattr(app_module, "VENUE_JOBS", {
        "auto": (eng.automation.start_auto, eng.automation.stop_auto),
        "leak": (eng.automation.start_leak, eng.automation.stop_leak),
        "refresh": (eng.booking.start_refresh, eng.booking.stop_refresh),
    })
    monkeypatch.setattr(app_module, "GLOBAL_JOBS", {"vid": (eng.vids.start, eng.vids.stop)})
    return eng


def write_config(path: Path, text: str) -> None:
    path.write_text(text, encoding="utf-8")
