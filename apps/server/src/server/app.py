"""FastAPI shell: HTTP, SSE and static files only.

    Operations, task scheduling and platform details live in their own modules.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import platform
import subprocess
import sys
from contextlib import asynccontextmanager
from datetime import date as Date
from ipaddress import ip_address
from pathlib import Path

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse, PlainTextResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from server import listeners, paths
from server.engine import engine
from server.structures import settings as config

WEB_DIST = paths.WEB_DIST


# ══════════════════════════════════════════════════════
# lifespan
# ══════════════════════════════════════════════════════
@asynccontextmanager
async def lifespan(app):
    logging.getLogger("court").info("[生命周期] FastAPI 启动 PID=%s, PPID=%s", os.getpid(), os.getppid())
    await engine.start()
    try:
        yield
    finally:
        logging.getLogger("court").warning("[生命周期] FastAPI lifespan 收到关闭流程，正在清理任务")
        await engine.stop()


app = FastAPI(title="Court Reserver", lifespan=lifespan)

if (WEB_DIST / "assets").is_dir():
    app.mount("/assets", StaticFiles(directory=WEB_DIST / "assets"), name="assets")


# ══════════════════════════════════════════════════════
# 静态页面
# ══════════════════════════════════════════════════════
@app.get("/")
def index():
    page = WEB_DIST / "index.html"
    if not page.is_file():
        return PlainTextResponse(
            "前端未构建：请在 web/ 目录执行 npm ci && npm run build，然后重启服务。",
            status_code=503)
    return FileResponse(page, headers={"Cache-Control": "no-store"})


@app.get("/favicon.svg")
def favicon():
    return FileResponse(WEB_DIST / "favicon.svg", media_type="image/svg+xml")


# ══════════════════════════════════════════════════════
# 配置
#
#   场馆归属由请求体显式给出：不同浏览器可以同时停在不同的场馆，
#   服务端不保存"当前选中场馆"。
# ══════════════════════════════════════════════════════
def _venue_or_404(venue: str | None) -> str:
    try:
        return engine.runtime.venue(venue).category
    except KeyError as exc:
        raise HTTPException(404, str(exc.args[0] if exc.args else exc)) from None


def _watch_or_400(venue: str, watch: dict):
    """检漏配置与 config.toml 走同一套校验，非法配置在写文件前拒绝。"""
    try:
        return config.parse_watch({"watch": watch}, venue, engine.runtime.venue(venue).courts)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None


@app.get("/api/health")
async def health():
    return {"app": "badminton-server", "status": "ok"}


@app.get("/api/state")
async def get_state():
    return engine.snapshot()


@app.get("/api/system")
async def system_state():
    """配置是否需要同步、上一次自动生成失败的原因。"""
    return await engine.system_state()


@app.post("/api/config/sync")
async def sync_config():
    """用当前完整凭证重新查询场馆与场地并生成配置；Token 失效时返回 ok=false。"""
    return await engine.request_sync()


class ConfigIn(BaseModel):
    venue: str | None = None
    offset_days: int | None = None
    token: str | None = None
    slot_start: str | None = None
    slot_end: str | None = None
    save_order_at: str | None = None
    court_no: str | None = None
    daily_restart: bool | None = None
    watch: dict | None = None


@app.patch("/api/config")
async def set_config(d: ConfigIn):
    # 配置解析失败时先说明原因，不要等写文件才失败。
    problem = engine.config_error
    if problem:
        return {"ok": False, "msg": problem}
    try:
        if d.offset_days is not None:
            venue = _venue_or_404(d.venue)
            engine.update_offset_days(venue, d.offset_days)
        if d.token:
            engine.update_token(d.token)
        if any(v is not None for v in (d.slot_start, d.slot_end, d.save_order_at,
                                       d.court_no, d.daily_restart)):
            venue = _venue_or_404(d.venue)
            auto = engine.runtime.config.auto(venue)
            await engine.update_auto_config(
                venue, d.slot_start or auto.target.start,
                d.slot_end or auto.target.end,
                d.save_order_at or auto.trigger_at,
                d.court_no if d.court_no is not None else None,
                d.daily_restart)
        if d.watch is not None:
            venue = _venue_or_404(d.venue)
            engine.update_watch_config(venue, _watch_or_400(venue, d.watch))
        await engine.apply_config_change()
        return {"ok": True, "venues": {key: engine.runtime.target_date(key)
                                       for key in engine.runtime.venues}}
    except HTTPException:
        raise
    except Exception as exc:
        return {"ok": False, "msg": str(exc)}


class JobIn(BaseModel):
    # 场馆目前没有用 PATCH 改名；id 与显示名只在任务启动时读取配置。
    venue: str | None = None
    running: bool
    date: Date | None = None


@app.put("/api/jobs/{name}")
async def control_job(name: str, d: JobIn):
    options = {"date": d.date.isoformat()} if d.date else {}
    try:
        return await engine.control_job(name, _venue_or_404(d.venue), d.running,
                                        **options)
    except ValueError as exc:
        raise HTTPException(404, str(exc)) from None


class ReserveIn(BaseModel):
    venue: str | None = None
    court_no: str
    start: str
    end: str
    date: Date | None = None


@app.post("/api/reserve")
async def reserve_ep(d: ReserveIn):
    venue = _venue_or_404(d.venue)
    return engine.reserve(
        venue, d.court_no, d.start, d.end,
        d.date.isoformat() if d.date else None)


@app.get("/api/device")
async def device_state():
    return engine.link.state()


@app.post("/api/token/fetch")
async def token_fetch():
    return await engine.refresh_token_action()


@app.get("/api/orders")
async def orders_ep():
    return await engine.refresh_orders()


@app.delete("/api/orders/{order_id}")
async def cancel_order_ep(order_id: str):
    return await engine.cancel_order(order_id)


class AutoCancelIn(BaseModel):
    running: bool


@app.put("/api/orders/{order_id}/auto-cancel")
async def auto_cancel_ep(order_id: str, d: AutoCancelIn):
    """开场前 15 分钟自动退订：只保存计划与注册定时任务，不立即取消订单。"""
    return await engine.control_auto_cancel(order_id, d.running)


@app.get("/api/stream")
async def stream_ep():
    def frame(topic, data, seq=None):
        prefix = f"id: {seq}\n" if seq is not None else ""
        return prefix + f"event: {topic}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"

    async def gen():
        q = engine.runtime.bus.subscribe()
        try:
            last = engine.runtime.bus.seq
            yield frame("snapshot", engine.snapshot(), last)
            while True:
                try:
                    event = await asyncio.wait_for(q.get(), timeout=20)
                except asyncio.TimeoutError:
                    yield ": ping\n\n"
                    continue
                if event is None:
                    last = engine.runtime.bus.seq
                    yield frame("snapshot", engine.snapshot(), last)
                elif event["_seq"] > last:
                    last = event["_seq"]
                    yield frame(event["_topic"], event, last)
        finally:
            engine.runtime.bus.unsubscribe(q)

    return StreamingResponse(gen(), media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


LOOPBACK = "127.0.0.1"


def _initial_config(template: str) -> str:
    """The launchable skeleton: [order] plus the [device] section of the template."""
    marker = "[device]"
    device = template[template.index(marker):] if marker in template else ""
    return "\n".join([
        "# Created by the launcher. [device] points at the Windows Collector; the",
        "# account, Token and venues are filled in automatically once it connects.",
        "",
        "[order]",
        'token = ""',
        "",
        device,
    ]).rstrip() + "\n"


LOCAL_COLLECTOR = {"name": "Local Collector (this machine)", "ip": LOOPBACK}


def discover_tailscale_peers() -> list[dict]:
    """当前在线的 Windows 设备：来自本机 Tailscale 的 Peer 列表，名称排序。

        Tailscale 未安装、未登录或输出无法解析时说明原因并返回空列表；调用方据此让
        主服务以采集端离线状态启动，而不是在启动阶段报错退出。
    """
    try:
        result = subprocess.run(["tailscale", "status", "--json"],
                                capture_output=True, text=True, check=True, timeout=5)
        status = json.loads(result.stdout)
    except FileNotFoundError:
        print("The tailscale command was not found; install and sign in to Tailscale "
              "on this machine to discover the Collector.")
        return []
    except subprocess.CalledProcessError as exc:
        print(f"tailscale status failed ({exc.stderr.strip() or exc}); "
              "check that Tailscale is signed in on this machine.")
        return []
    except (OSError, subprocess.SubprocessError) as exc:
        print(f"Could not run tailscale status ({exc}).")
        return []
    except ValueError as exc:
        print(f"tailscale status returned unreadable JSON ({exc}).")
        return []

    candidates = []
    for peer in (status.get("Peer") or {}).values():
        if str(peer.get("OS") or "").lower() != "windows" or peer.get("Online") is not True:
            continue
        for address in peer.get("TailscaleIPs") or []:
            if ip_address(address).version == 4:
                candidates.append({"name": peer.get("HostName") or address, "ip": address})
                break
    return sorted(candidates, key=lambda candidate: candidate["name"])


def _choose_collector(candidates: list[dict]) -> str | None:
    """展示候选设备并取得用户选择；返回所选地址，跳过时返回 None。"""
    print("Available Collector devices:")
    width = max(len(candidate["name"]) for candidate in candidates) + 2
    for number, candidate in enumerate(candidates, 1):
        print(f"  {number}. {candidate['name'].ljust(width)}({candidate['ip']})")
    print()
    while True:
        answer = input(f"Select Collector [1-{len(candidates)}, 0 to skip]: ").strip()
        if answer == "0":
            return None
        if answer.isdigit() and 1 <= int(answer) <= len(candidates):
            return candidates[int(answer) - 1]["ip"]
        print("Enter one of the numbers above.")


def _confirm_collector(candidate: dict) -> bool:
    """只有一个候选设备时请用户确认；无法识别的回答重新询问。"""
    while True:
        answer = input(f"Found Collector {candidate['name']} ({candidate['ip']}). "
                       "Use it as the Collector? [Y/n]: ").strip().lower()
        if answer in ("", "y", "yes"):
            return True
        if answer in ("n", "no"):
            return False


def configure_collector(config_file: Path) -> None:
    """首次启动时发现 Collector 并写入 [device].host。

        [device].host 已有值时直接沿用，不发现设备；否则在 Windows 上先以同机的
        127.0.0.1 为候选（同机部署不经过 Tailscale），再追加 Tailscale 上的在线 Windows
        设备。无论选中、跳过还是无法发现，都只打印原因，主服务照常启动。
    """
    try:
        device = config.parse_device(config.read_existing_config(config_file).get("device"))
    except (OSError, ValueError) as exc:
        print(f"Could not read [device] from {config_file} ({exc}); "
              "skipping Collector discovery and using the current settings.")
        return
    if device.configured:
        return
    if not sys.stdin.isatty():
        print(f"[device].host is empty and no interactive terminal is attached; "
              f"set it in {config_file} and restart. The Server starts with the "
              "Collector offline.")
        return

    local = platform.system() == "Windows"
    candidates = [dict(LOCAL_COLLECTOR)] if local else []
    if not local:
        print("Looking for Windows devices on Tailscale ...")
    candidates.extend(discover_tailscale_peers())
    if not candidates:
        print("No online Windows device found on Tailscale; the Server starts with the "
              "Collector offline. Configure the Collector, then clear [device].host "
              "and restart to try again.")
        return
    if len(candidates) == 1:
        address = candidates[0]["ip"] if _confirm_collector(candidates[0]) else None
    else:
        address = _choose_collector(candidates)
    if address is None:
        print(f"Skipped; the Server starts with the Collector offline. Set [device].host "
              f"in {config_file} to connect.")
        return

    try:
        config.write_config(config.ConfigWrite("device", "host", address),
                            config.ConfigWrite("device", "port", config.DEFAULT_DEVICE_PORT),
                            path=config_file, preserve_mtime=False)
    except (OSError, RuntimeError, ValueError) as exc:
        print(f"Could not save [device] to {config_file} ({exc}); "
              "the Server starts with the Collector offline.")
        return
    print(f"Collector saved in {config_file}: {address}:{config.DEFAULT_DEVICE_PORT}. "
          "The Server connects to it now.")


def main() -> None:
    parser = argparse.ArgumentParser(prog="python -m server.app", description="场馆预约助手主服务")
    parser.add_argument("--host", default=LOOPBACK,
                        help=f"监听地址（默认 {LOOPBACK}；主服务不需要接受远程入站连接）")
    parser.add_argument("--port", type=int, default=8000, help="监听端口（默认 8000）")
    parser.add_argument("--data-dir", default="",
                        help="数据目录，存放 config.toml 与 logs/（默认当前目录）")
    parser.add_argument("--config-template", type=Path,
                        help="template copied on first startup when config.toml is missing")
    args = parser.parse_args()
    if not 1 <= args.port <= 65535:
        parser.error("--port must be between 1 and 65535.")
    if args.data_dir:
        os.environ["SERVER_DATA_DIR"] = args.data_dir
    config_file = paths.config_path(paths.data_dir())
    if args.config_template is not None and not config_file.is_file():
        # 首次启动：只写 [device] 与空 token，之后照常启动服务。配置可以不存在或只有
        # [device]；用户资料与场馆在第一次取得凭证后由 Server 自动查询并写入。
        try:
            template = args.config_template.read_text(encoding="utf-8")
            config_file.parent.mkdir(parents=True, exist_ok=True)
            with config_file.open("x", encoding="utf-8") as file:
                file.write(_initial_config(template))
        except FileExistsError:
            if not config_file.is_file():
                parser.error(f"{config_file} is not a file.")
        except OSError as exc:
            parser.error(f"Could not initialize {config_file}: {exc}")
        else:
            print(f"Created {config_file}. Once the Collector connects, the Server "
                  "fetches the Token and fills in the account and venues by itself.")
    elif not config_file.is_file():
        print(f"{config_file} not found. The server starts without business configuration: "
              "set [device] after the first start; the Token and venues are then fetched "
              "automatically once the Collector connects.")
    configure_collector(config_file)
    try:
        listeners.run(app, args.host, args.port)
    except OSError as exc:
        parser.error(f"Could not start the server: {exc}")


if __name__ == "__main__":
    main()