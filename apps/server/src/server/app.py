"""FastAPI shell: HTTP, SSE and static files only.

    Booking, automation and platform details live in their own modules.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
from contextlib import asynccontextmanager
from datetime import date as Date

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse, PlainTextResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from server.structures import config
from server.engine import engine

WEB_DIST = config.ROOT / "web" / "dist"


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
        return engine.runtime.gym(venue).category
    except KeyError as exc:
        raise HTTPException(404, str(exc.args[0] if exc.args else exc)) from None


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
            auto = engine.runtime.gym(venue).auto
            await engine.update_auto_config(
                venue, d.slot_start or auto.slot_start, d.slot_end or auto.slot_end,
                d.save_order_at or auto.save_order_at,
                d.court_no if d.court_no is not None else None,
                d.daily_restart)
        await engine.apply_config_change()
        return {"ok": True, "venues": {key: engine.runtime.target_date(key)
                                       for key in engine.runtime.config.venues}}
    except HTTPException:
        raise
    except Exception as exc:
        return {"ok": False, "msg": str(exc)}


class JobIn(BaseModel):
    # 场馆目前没有用 PATCH 改名；id 与显示名只在任务启动时读取配置。
    venue: str | None = None
    running: bool
    date: Date | None = None


# 任务归属：auto/refresh/leak 属于某个场馆；vid 是全局共享资源。
VENUE_JOBS = {"auto": (engine.automation.start_auto, engine.automation.stop_auto),
              "leak": (engine.automation.start_leak, engine.automation.stop_leak),
              "refresh": (engine.booking.start_refresh, engine.booking.stop_refresh)}
GLOBAL_JOBS = {"vid": (engine.vids.start, engine.vids.stop)}


@app.put("/api/jobs/{name}")
async def control_job(name: str, d: JobIn):
    if name in GLOBAL_JOBS:
        start, stop = GLOBAL_JOBS[name]
        if not d.running:
            await stop()
            return {"ok": True}
        return await start()

    if name not in VENUE_JOBS:
        raise HTTPException(404, "Unknown job")
    venue = _venue_or_404(d.venue)
    start, stop = VENUE_JOBS[name]
    if not d.running:
        await stop(venue)
        return {"ok": True}
    if name == "refresh":
        return await start(venue, d.date.isoformat() if d.date else None)
    return await start(venue)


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


@app.post("/api/token/fetch")
async def token_fetch():
    return await engine.fetch_token()


@app.get("/api/orders")
async def orders_ep():
    return await engine.booking.refresh_orders()


@app.delete("/api/orders/{order_id}")
async def cancel_order_ep(order_id: str):
    return await engine.booking.cancel_order(order_id)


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
    import uvicorn

    uvicorn.run(app, host="0.0.0.0", port=8000, log_level="info")


if __name__ == "__main__":
    main()