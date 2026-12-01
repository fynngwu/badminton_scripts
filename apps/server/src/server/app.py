"""FastAPI shell: HTTP, SSE and static files only.

    Booking, task scheduling and platform details live in their own modules.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
from contextlib import asynccontextmanager
from datetime import date as Date
from pathlib import Path

from fastapi import FastAPI, HTTPException, WebSocket
from fastapi.responses import FileResponse, PlainTextResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from server import listeners, paths
from server.engine import engine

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


@app.get("/api/health")
async def health():
    return {"app": "badminton-server", "status": "ok"}


@app.get("/api/state")
async def get_state():
    return engine.snapshot()


class ConfigIn(BaseModel):
    venue: str | None = None
    offset_days: int | None = None
    token: str | None = None
    slot_start: str | None = None
    slot_end: str | None = None
    save_order_at: str | None = None
    court_no: str | None = None
    daily_restart: bool | None = None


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
    return await engine.booking.reserve(
        venue, d.court_no, d.start, d.end,
        d.date.isoformat() if d.date else None)


@app.get("/api/device")
async def device_state():
    return engine.link.state()


@app.websocket("/api/device/ws")
async def device_ws(websocket: WebSocket):
    await websocket.accept()
    await engine.link.handle(websocket)


@app.post("/api/token/fetch")
async def token_fetch():
    return await engine.fetch_token(only_if_idle=True)


@app.get("/api/orders")
async def orders_ep():
    return await engine.orders.submit("refresh")


@app.delete("/api/orders/{order_id}")
async def cancel_order_ep(order_id: str):
    return await engine.orders.submit("cancel", order_id=order_id)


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


def main() -> None:
    parser = argparse.ArgumentParser(prog="python -m server.app", description="场馆预约助手主服务")
    parser.add_argument("--no-tailnet", action="store_true",
                        help="listen on loopback only, even when Tailscale is available")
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
    if not config_file.is_file():
        if args.config_template is None:
            parser.error(f"{config_file} is missing; start the server with the launcher.")
        try:
            template = args.config_template.read_bytes()
            config_file.parent.mkdir(parents=True, exist_ok=True)
            with config_file.open("xb") as file:
                file.write(template)
        except FileExistsError:
            if not config_file.is_file():
                parser.error(f"{config_file} is not a file.")
        except OSError as exc:
            parser.error(f"Could not initialize {config_file}: {exc}")
        else:
            parser.exit(2, f"Created {config_file}. Replace the YOUR_* values, then run the launcher again.\n")
    try:
        listeners.run(app, args.port, tailnet=not args.no_tailnet)
    except OSError as exc:
        parser.error(f"Could not start the server: {exc}")


if __name__ == "__main__":
    main()