"""装配主服务，管理生命周期和部署入口。"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import subprocess
import sys
import time
from contextlib import asynccontextmanager
from pathlib import Path

from server import listeners
from server.app import create_app, run_git
from server.core.api import ReservationAPI
from server.core.auth import AuthError, AuthManager
from server.core.device import Device
from server.core.http import HttpClient
from server.core.scheduler import Scheduler, Task
from server.core.vid import VidPool
from server.data.config import Config, device_address, read_toml
from server.data.models import Result, ResultStatus
from server.data.store import Store
from server.tasks.auto import daily_restart
from server.utils.log import LogBuffer, close_logging, log, setup_logging


async def _check_version(app):
    while True:
        version = app.state.version.copy()
        try:
            if not version["current"]:
                version["current"] = await asyncio.to_thread(run_git, "rev-parse", "HEAD")
            remote = await asyncio.to_thread(run_git, "ls-remote", "--exit-code", "origin", "refs/heads/main")
            version["latest"] = remote.partition("\t")[0]
            version["error"] = ""
        except subprocess.TimeoutExpired:
            version["error"] = "检查更新超时"
        except (OSError, ValueError) as exc:
            version["error"] = str(exc)
        app.state.version = version
        app.state.changed()
        await asyncio.sleep(30 if version["error"] else 1800)


def assemble(folder: Path, template: Path | None = None):
    store = Store()
    config = Config(folder / "config.toml", store)
    configure_collector(config, template)
    device = Device()
    auth = AuthManager(device, expected_user=lambda: config.user)

    def config_ready() -> bool:
        user, expected = auth.user, config.user
        return bool(store.venues and expected and user and
                    (user.id, user.customer_id) == (expected.id, expected.customer_id))

    def vid_ready() -> bool:
        user = auth.user
        if not (store.venues and config.user and user and config.user.id == user.id):
            return False
        state = auth.snapshot()
        expires = state["expires_epoch"]
        return state["token_set"] and (expires is None or expires > time.time())

    http, vid = HttpClient(), VidPool(vid_ready)
    api = ReservationAPI(http, auth, vid, store)
    scheduler, logs = Scheduler(), LogBuffer()
    initialized = asyncio.Event()

    async def sync_config(*, automatic: bool = False) -> Result:
        try:
            if automatic and not auth.user:
                await auth.refresh()
            if automatic and (config_ready() or not auth.user):
                result = Result(ResultStatus.SUCCESS, "配置已就绪" if auth.user else "等待账号资料")
            else:
                credential = await auth.get()
                result = await config.sync(credential.user, api.list_venues, api.list_courts)
        except AuthError as exc:
            result = Result(ResultStatus.AUTH_FAILED, str(exc))
        except (OSError, ValueError, TypeError) as exc:
            result = Result(ResultStatus.REJECTED, str(exc))
        config.sync_error = "" if result.ok or config_ready() else result.message
        if not result.ok:
            log.warning("[配置] 同步失败：%s", result.message)
        initialized.set()
        return result

    async def load_config(*, startup: bool = False) -> None:
        token, issued_at = config.load(expected_user=config.user or auth.user)
        if token:
            try:
                credential = await auth.verify_manual(token, verify=api.verify_user, issued_at=issued_at)
                if not issued_at:
                    config.update("", {}, manual=credential)
                auth.update(credential)
            except (AuthError, OSError, ValueError) as exc:
                if not startup:
                    raise
                log.warning("[凭证] 无法载入手动 Token：%s", exc)
        if config.user:
            ensure_config()
        app.state.restore_plans()
        if device.url != config.device_url:
            await device.close()
            device.url = config.device_url
            await device.connect()

    def ensure_config() -> None:
        if config_ready():
            config.sync_error = ""
            initialized.set()
        elif scheduler.get("config:sync") is None:
            async def initialize() -> Result:
                return await sync_config(automatic=True)
            scheduler.add(Task("config:sync", "初始化业务配置", initialize, time.time()))

    @asynccontextmanager
    async def lifespan(app):
        changed = app.state.changed
        loop = asyncio.get_running_loop()
        store.on_change = scheduler.on_change = device.on_change = changed
        logs.on_change = lambda: loop.call_soon_threadsafe(changed)

        def credential_changed():
            ensure_config()
            changed()

        auth.on_change = credential_changed
        device.on_connected = ensure_config
        setup_logging(folder / "logs" / "debug.log", logs)
        restart = asyncio.create_task(
            daily_restart(scheduler, store.venues, config.auto, app.state.start_auto, changed),
            name="daily-restart",
        )
        checker = None
        try:
            await scheduler.start()
            await load_config(startup=True)
            if app.state.session:
                app.state.version = {"current": "", "latest": "", "error": "", "previous": os.environ.get("COURT_UPDATE_ERROR", "")}
                checker = asyncio.create_task(_check_version(app))
            await vid.start()
            if not device.url:
                initialized.set()
            log.info("[系统] 服务已启动")
            yield
        finally:
            device.on_connected = auth.on_change = device.on_credential = None
            if checker:
                checker.cancel()
                await asyncio.gather(checker, return_exceptions=True)
            restart.cancel()
            await asyncio.gather(restart, return_exceptions=True)
            await scheduler.shutdown()
            await auth.close()
            await device.close()
            await vid.close()
            await http.close()
            close_logging()
            logs.on_change = None

    app = create_app(config, store, auth, device, vid, api, scheduler, logs,
                     lifespan=lifespan, sync_config=sync_config, reload_config=load_config)
    session = os.environ.get("COURT_SESSION") if sys.platform == "win32" else None
    app.state.session = Path(session) if session else None
    return app, initialized


def configure_collector(config: Config, template: Path | None) -> None:
    path = config.path
    data = read_toml(path)
    if not path.exists() and template:
        data = read_toml(template)
        config.save(data)
    host, port = device_address(data)
    if host:
        return
    if sys.platform == "win32":
        address = listeners.LOOPBACK
    elif sys.stdin.isatty():
        try:
            output = subprocess.run(["tailscale", "status", "--json"], capture_output=True,
                                    check=True, text=True, timeout=5)
            peers = json.loads(output.stdout).get("Peer") or {}
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            print(f"Collector discovery unavailable ({exc}). Set [device].host in {path}.")
            return
        choices = sorted((peer.get("HostName", ip), ip) for peer in peers.values()
                         if peer.get("OS", "").lower() == "windows" and peer.get("Online")
                         if (ip := next((ip for ip in peer.get("TailscaleIPs", []) if "." in ip), "")))
        if not choices:
            print(f"No online Windows Collector found. Set [device].host in {path}.")
            return
        for index, (name, ip) in enumerate(choices, 1):
            print(f"  {index}. {name} ({ip})")
        while True:
            entry = input(f"Select Collector [1–{len(choices)}, 0 to skip]: ").strip()
            if entry == "0":
                return
            if entry.isdigit() and 1 <= int(entry) <= len(choices):
                address = choices[int(entry) - 1][1]
                break
            print("Enter one of the numbers above.")
    else:
        print(f"[device].host is empty. Set it in {path} and reload to connect.")
        return
    config.save({**data, "device": {**data.get("device", {}), "host": address, "port": port}})
    print(f"Collector saved in {path}: {address}:{port}")


def main() -> None:
    parser = argparse.ArgumentParser(description="场馆预约助手主服务")
    parser.add_argument("--host", default=listeners.LOOPBACK)
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument("--data-dir", type=Path)
    parser.add_argument("--config-template", type=Path)
    parser.add_argument("--open-browser", action="store_true")
    args = parser.parse_args()
    if not 1 <= args.port <= 65535:
        parser.error("--port must be between 1 and 65535.")
    folder = (args.data_dir or Path(os.environ.get("SERVER_DATA_DIR") or Path.cwd())).expanduser().resolve()
    try:
        app, initialized = assemble(folder, args.config_template)
        listeners.run(app, args.host, args.port, args.open_browser, initialized)
    except (OSError, ValueError, TypeError) as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    main()
