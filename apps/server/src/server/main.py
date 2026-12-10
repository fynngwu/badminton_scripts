"""装配主服务，管理生命周期和部署入口。"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import platform
import subprocess
import sys
import time
from contextlib import asynccontextmanager
from pathlib import Path

from server import listeners
from server.app import create_app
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


def assemble(folder: Path, template: Path | None = None):
    store = Store()
    config = Config(folder / "config.toml", store)
    configure_collector(config, template)
    device = Device()
    auth = AuthManager(device, expected_user=lambda: config.user)
    http, vid = HttpClient(), VidPool()
    api = ReservationAPI(http, auth, vid, store)
    scheduler, logs = Scheduler(store.results), LogBuffer()
    initialized = asyncio.Event()

    async def sync_config(*, automatic: bool = False) -> Result:
        config.sync_error = ""
        try:
            credential = await auth.get()
            if automatic and store.venues:
                return Result(ResultStatus.SUCCESS, "配置已就绪")
            result = await config.sync(credential.user, api.list_venues, api.list_courts)
        except AuthError as exc:
            result = Result(ResultStatus.AUTH_FAILED, str(exc))
        except (OSError, ValueError, TypeError) as exc:
            result = Result(ResultStatus.REJECTED, str(exc))
        if not result.ok:
            config.sync_error = result.message
            log.warning("[配置] 同步失败：%s", result.message)
        return result

    async def apply_manual(token: str, issued_at: str) -> None:
        if token:
            credential = await auth.verify_manual(token, verify=api.verify_user, issued_at=issued_at)
            if not issued_at:
                config.update("", {}, manual=credential)
            auth.update(credential)

    async def reload_config() -> None:
        token, issued_at = config.load(expected_user=config.user or auth.user)
        if device.url != config.device_url:
            await device.close()
            device.url = config.device_url
            await device.connect()
        app.state.restore_plans()
        await apply_manual(token, issued_at)

    async def initialize() -> Result:
        try:
            return await sync_config(automatic=True)
        finally:
            initialized.set()

    def on_connected() -> None:
        if auth.user and store.venues:
            initialized.set()
        elif scheduler.get("config:sync") is None:
            scheduler.add(Task("config:sync", "初始化业务配置", initialize, time.time(), priority=20))

    @asynccontextmanager
    async def lifespan(app):
        token, issued_at = config.load()
        device.url = config.device_url
        changed = app.state.changed
        loop = asyncio.get_running_loop()
        store.on_change = scheduler.on_change = device.on_change = changed
        logs.on_change = lambda: loop.call_soon_threadsafe(changed)

        def credential_changed():
            changed()
            if auth.user and not store.venues:
                on_connected()

        auth.on_change = credential_changed
        device.on_connected = on_connected
        setup_logging(folder / "logs" / "debug.log", logs)
        restart = asyncio.create_task(
            daily_restart(scheduler, store.venues, config.auto, app.state.start_auto, changed),
            name="daily-restart",
        )
        try:
            await scheduler.start()
            app.state.restore_plans()
            if token:
                async def manual():
                    try:
                        await apply_manual(token, issued_at)
                    except (AuthError, OSError, ValueError) as exc:
                        log.warning("[凭证] 无法载入手动 Token：%s", exc)
                        return Result(ResultStatus.AUTH_FAILED, str(exc))
                    return Result(ResultStatus.SUCCESS, "已加载手动 Token")
                scheduler.add(Task("token:manual", "加载手动 Token", manual, time.time(), priority=20))
                await scheduler.wait("token:manual")
                token = ""
            if not device.url:
                initialized.set()
            await device.connect()
            log.info("[系统] 服务已启动")
            yield
        finally:
            device.on_connected = auth.on_change = None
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
                     lifespan=lifespan, sync_config=sync_config, reload_config=reload_config)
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
    if platform.system() == "Windows":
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
