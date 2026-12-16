"""FastAPI、现有前端状态格式及 SSE 增量推送。"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import subprocess
import time
from dataclasses import asdict
from datetime import date as Date
from datetime import datetime, timedelta
from pathlib import Path
from uuid import uuid4

from fastapi import Body, FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, PlainTextResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from server.core.auth import AuthError
from server.core.scheduler import CRITICAL_PRIORITY, MANUAL_PRIORITY, Scheduler, Task
from server.data.models import ReservationTarget, Result, ResultStatus
from server.tasks.auto import create_auto_task
from server.tasks.watch import create_watch_task, target_dates
from server.utils.time import format_stamp

log = logging.getLogger("court")
WEB_DIST = Path(__file__).resolve().with_name("web_dist")


def run_git(*args: str) -> str:
    result = subprocess.run(["git", *args], capture_output=True, timeout=15,
                            env={**os.environ, "GIT_TERMINAL_PROMPT": "0", "GCM_INTERACTIVE": "never"},
                            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    if result.returncode:
        error = result.stderr.decode(errors="replace").strip()
        error = re.sub(r"://[^/\s]+@", "://***@", error)
        error = re.sub(r"""([?&][^=\s&]+)=[^&\s'"]*""", r"\1=***", error)
        error = re.sub(r"(?i)(authorization:\s*).+", r"\1***", error)
        raise ValueError(error[:500] or "Git 命令失败，请检查仓库、网络及访问权限")
    return result.stdout.decode(errors="replace").strip()


class ConfigIn(BaseModel):
    venue: str | None = None
    offset_days: int | None = None
    token: str | None = None
    impersonate: str | None = None
    slot_start: str | None = None
    slot_end: str | None = None
    save_order_at: str | None = None
    court_no: str | None = None
    daily_restart: bool | None = None
    watch: dict | None = None


class JobIn(BaseModel):
    venue: str | None = None
    running: bool
    date: Date | None = None


class ReserveIn(BaseModel):
    venue: str | None = None
    court_no: str
    start: str
    end: str
    date: Date | None = None


def response(result: Result) -> dict:
    return {"ok": result.ok, "msg": result.message, "status": result.status.value}


def stamp(value: float | None) -> str:
    return format_stamp(value) if value is not None else ""


def display_result(result: Result) -> dict:
    return {"result": "成功" if result.ok else "未知" if result.status == ResultStatus.UNKNOWN else "失败",
            "msg": result.message, "sent_at": stamp(result.sent_at), "returned_at": stamp(result.returned_at),
            "elapsed_ms": result.elapsed_ms}


def create_app(config, store, auth, device, vid, api, scheduler: Scheduler, logs, *,
               lifespan, sync_config, reload_config) -> FastAPI:
    app = FastAPI(title="Court Reserver", lifespan=lifespan)
    subscribers: set[asyncio.Queue] = set()
    if (WEB_DIST / "assets").is_dir():
        app.mount("/assets", StaticFiles(directory=WEB_DIST / "assets"), name="assets")

    def publish(topic=None, data=None) -> None:
        for queue in subscribers:
            if topic is None and not queue.empty():
                continue
            if queue.full():
                queue.get_nowait()
            queue.put_nowait((topic, data))

    app.state.changed = publish
    app.state.device = device
    app.state.stopping = False
    app.state.version = None
    app.state.update_wake = asyncio.Event()
    update_lock = asyncio.Lock()

    def gym_for(key: str | None):
        venue = store.venues.get(key or next(iter(store.venues), ""))
        if venue is None:
            raise HTTPException(404, f"未知场馆 {key!r}")
        return venue

    def start_auto(venue) -> Result:
        try:
            task = create_auto_task(venue, config.auto(venue.category),
                                    config.target_date(venue.category), api, scheduler)
            scheduler.add(task)
        except ValueError as exc:
            return Result(ResultStatus.REJECTED, str(exc))
        return Result(ResultStatus.SUCCESS, "自动模式已启动")

    async def run(key, name, action) -> Result:
        if not scheduler.get(key):
            scheduler.add(Task(key, name, action, time.time(), priority=MANUAL_PRIORITY))
        return await scheduler.wait(key)

    def auto_view(key) -> dict:
        task_id = f"auto:{key}"
        details = scheduler.details(task_id)
        plan = details.get("plan")
        result = scheduler.history.get(task_id)
        schedule = ({"venue": key, "venue_name": plan.venue_name, "date": plan.date,
                     "court_no": plan.court_no, "court_name": plan.court_name,
                     "start": plan.target.start, "end": plan.target.end,
                     "trigger_at": plan.trigger_at} if plan else None)
        applied = details.get("applied")
        if isinstance(applied, Result) and plan:
            applied = [{"court": plan.court_no, "name": plan.court_name,
                        "scheduled_at": stamp(plan.trigger_time), **display_result(applied)}]
        return {"running": scheduler.get(task_id) is not None, "plan": schedule,
                "phase": details.get("phase", "idle"),
                "msg": details.get("msg") or (result.message if result else ""),
                "applied": applied or []}

    def jobs_view() -> dict:
        venues = {}
        for key, venue in store.venues.items():
            task_id = f"watch:{key}"
            task = scheduler.get(task_id)
            details = scheduler.details(task_id)
            watch = details.get("config", config.watches[key]) if task else config.watches[key]
            dates = target_dates(venue, watch, store) if task else []
            refresh = next((row for row in scheduler.tasks.values() if row.id.startswith(f"refresh:{key}:")), None)
            venues[key] = {
                "auto": auto_view(key),
                "refresh": {"running": refresh is not None, **(refresh.details if refresh else {})},
                "leak": {"running": task is not None, "scanning": details.get("scanning", False),
                         "config": asdict(watch), "dates": dates,
                         "next_in": max(0, round(task.run_at - time.time())) if task else 0,
                         **{field: details.get(field, "" if field in ("date", "msg") else 0)
                            for field in ("date", "msg", "total", "done", "ok", "failed")}},
            }
        return {"venues": venues, "vid": vid.snapshot(), "scheduler": scheduler.snapshot()}

    def orders_view() -> dict:
        return {"ok": store.orders_known and not store.orders_error, "msg": store.orders_error, "orders": [
            {"id": order.id, "date": order.date, "start": order.target.start, "end": order.target.end,
             "gym_id": order.target.venue_id, "gym": order.venue_name,
             "court": order.court_name, "court_id": order.target.court_id}
            for order in store.orders
        ]}

    def order_view() -> dict:
        current = scheduler.current
        if current and (details := current.details.get("order")):
            return {"busy": True, "task_id": current.id, **details}
        return {"busy": False}

    def system_view() -> dict:
        ready = bool(store.venues and config.user and auth.user and config.user.id == auth.user.id)
        return {"ready": ready, "needs_sync": bool(auth.user and not ready),
                "syncing": scheduler.get("config:sync") is not None,
                "setup_error": config.sync_error,
                "http": api.http.describe(),
                "version": {**app.state.version, "auto": config.auto_update}
                if app.state.version and local_collector() else None}

    def local_collector():
        return device.url in ("ws://127.0.0.1:8766/device", "ws://localhost:8766/device")

    def device_view() -> dict:
        return {**device.snapshot(), **auth.snapshot()}

    def found_view(found: dict) -> dict:
        outcome = found["outcome"]
        kind = "ok" if outcome.ok else "unknown" if outcome.status == ResultStatus.UNKNOWN else "error"
        return {**{key: value for key, value in found.items() if key != "outcome"},
                **display_result(outcome), "result": kind}

    def snapshot(*, include_logs: bool = True) -> dict:
        venues = config.snapshot()
        device_state = device_view()
        system = system_view()
        courts = []
        for key, venue in store.venues.items():
            for day, entries in store.availability.get(venue.id, {}).items():
                for court in venue.courts.values():
                    entry = entries.get(court.id)
                    if entry:
                        courts.append({"venue": key, "gym": venue.name, "date": day, "court": court.no,
                                       "name": court.name, "ok": True, "ts": entry.queried_at.strftime("%H:%M:%S"),
                                       "avail": dict(entry.slots), "blocks": [dict(block) for block in entry.blocks]})
        return {
            "config": {"venues": venues, "venue_order": list(venues), "ready": system["ready"]},
            "jobs": jobs_view(), "courts": courts, "logs": logs.since() if include_logs else [],
            "leak_found": {key: found_view(found) for key in venues
                           if (found := scheduler.details(f"watch:{key}").get("found"))},
            "orders": orders_view(), "order": order_view(), "system": system, "device": device_state,
            "results": {key: response(value) for key, value in scheduler.history.items()},
        }

    app.state.start_auto = start_auto

    def drop_plan(order_id: str) -> None:
        if order_id in config.auto_cancel:
            plans = {key: at for key, at in config.auto_cancel.items() if key != order_id}
            config.save_auto_cancel(plans)
        scheduler.stop(f"auto_cancel:{order_id}")

    def finish_plan(order_id: str) -> None:
        try:
            drop_plan(order_id)
        except (OSError, ValueError) as exc:
            scheduler.stop(f"auto_cancel:{order_id}")
            log.warning("[自动退订] 订单 %s 的计划未能从配置中移除：%s", order_id, exc)

    def register_plan(order_id: str, cancel_at: int, name: str = "") -> None:
        key = f"auto_cancel:{order_id}"

        async def cancel():
            try:
                return await api.cancel_order(order_id, stop=scheduler.stop_event(key))
            finally:
                finish_plan(order_id)

        scheduler.add(Task(key, f"{name or order_id} 自动退订", cancel, cancel_at, priority=CRITICAL_PRIORITY))

    def restore_plans() -> None:
        plans = {key: at for key, at in config.auto_cancel.items() if at > time.time()}
        if plans != config.auto_cancel:
            config.save_auto_cancel(plans)
        for key, task in list(scheduler.tasks.items()):
            if key.startswith("auto_cancel:") and plans.get(key.split(":", 1)[1]) != task.run_at:
                scheduler.stop(key)
        for order_id, at in plans.items():
            key = f"auto_cancel:{order_id}"
            if not scheduler.get(key):
                register_plan(order_id, at)

    app.state.restore_plans = restore_plans

    @app.get("/")
    def index():
        page = WEB_DIST / "index.html"
        if not page.is_file():
            return PlainTextResponse("前端未构建，请在 web/ 执行 npm ci && npm run build。", status_code=503)
        return FileResponse(page, headers={"Cache-Control": "no-store"})

    @app.get("/favicon.svg")
    def favicon():
        return FileResponse(WEB_DIST / "favicon.svg", media_type="image/svg+xml")

    @app.get("/api/health")
    async def health():
        return {"app": "badminton-server", "status": "ok"}

    @app.get("/api/state")
    async def get_state():
        return snapshot()

    def require_local_update(request: Request):
        session = app.state.session
        host = request.headers.get("host")
        port = request.scope["server"][1]
        suffix = f":{port}" if port != 80 else ""
        if (not session or not local_collector() or not request.client or request.client.host != "127.0.0.1"
                or host not in (f"127.0.0.1{suffix}", f"localhost{suffix}")
                or request.headers.get("origin") != f"http://{host}"):
            raise HTTPException(403, "仅支持 Windows 单机本地更新")
        if app.state.stopping or (session / "update").exists():
            raise HTTPException(409, "正在退出或更新")

    def can_install(version, manual):
        if app.state.stopping or not local_collector():
            return False
        if manual:
            return True
        if not config.auto_update or version["previous"] or app.state.update_wake.is_set():
            return False
        version["waiting"] = any(key.startswith(("auto:", "watch:", "reserve:", "cancel:", "auto_cancel:"))
                                 for key in scheduler.tasks)
        return not version["waiting"]

    async def check_update(*, manual=False):
        async with update_lock:
            version = app.state.version
            if version["updating"] or app.state.stopping or not local_collector():
                return 1800
            delay = 30
            try:
                if manual or not version["waiting"]:
                    version["current"] = await asyncio.to_thread(run_git, "rev-parse", "HEAD")
                    remote = await asyncio.to_thread(run_git, "ls-remote", "--exit-code", "origin", "refs/heads/main")
                    latest = remote.partition("\t")[0]
                    available = latest != version["current"] and latest not in (
                        await asyncio.to_thread(run_git, "rev-list", "HEAD")).splitlines()
                    version.update(latest=latest, available=available, error="", waiting=False)
                if not version["available"] or not can_install(version, manual):
                    return 30 if version["waiting"] else 1800
                delay = 1800
                if await asyncio.to_thread(run_git, "branch", "--show-current") != "main":
                    raise ValueError("请先切换到 main 分支")
                if await asyncio.to_thread(run_git, "status", "--porcelain", "-uno"):
                    raise ValueError("本地有未提交的修改，已取消更新")
                # Git 检查期间开关和任务可能变化，复核与发出通知之间不再让出执行权。
                if can_install(version, manual):
                    (app.state.session / "update").touch(exist_ok=False)
                    version["updating"] = True
            except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
                version.update(error="检查更新超时" if isinstance(exc, subprocess.TimeoutExpired) else str(exc), waiting=False)
            finally:
                publish()
            return 30 if version["waiting"] else delay

    app.state.check_update = check_update

    @app.post("/api/update")
    async def update(request: Request):
        require_local_update(request)
        await check_update(manual=True)
        version = app.state.version
        if version["error"]:
            raise HTTPException(409, version["error"])
        return {"ok": True, "updating": version["updating"],
                "msg": "正在更新并重启" if version["updating"] else "已是最新版本"}

    @app.patch("/api/update")
    async def set_auto_update(request: Request, auto: bool = Body(embed=True)):
        require_local_update(request)
        try:
            config.save_auto_update(auto)
        except (OSError, ValueError, TypeError) as exc:
            raise HTTPException(409, str(exc))
        app.state.version["waiting"] = False
        if auto:
            app.state.update_wake.set()
        return {"ok": True}

    @app.post("/api/config/sync")
    async def sync():
        return response(await run("config:sync", "同步配置", sync_config))

    @app.post("/api/config/reload")
    async def reload():
        async def action():
            try:
                await reload_config()
            except (AuthError, OSError, ValueError, TypeError) as exc:
                return Result(ResultStatus.REJECTED, str(exc))
            return Result(ResultStatus.SUCCESS, "已重新加载 config.toml")
        return response(await run("config:reload", "重载配置", action))

    @app.patch("/api/config")
    async def set_config(data: ConfigIn):
        changes = data.model_dump(exclude_none=True, exclude={"venue", "token", "impersonate"})
        venue = gym_for(data.venue) if changes else None
        key = venue.category if venue else ""

        async def update():
            try:
                court = changes.get("court_no")
                if court and not venue.court(court):
                    raise ValueError(f"{venue.label} 没有场地 {court!r}")
                token = data.token.strip() if data.token else ""
                credential = await auth.verify_manual(token, verify=api.verify_user) if token else None
                if data.impersonate is not None:
                    config.save_impersonate(data.impersonate)
                    api.http.configure(data.impersonate)
                if changes or credential:
                    config.update(key, changes, manual=credential)
                if credential:
                    auth.update(credential)
            except (AuthError, OSError, TypeError, ValueError) as exc:
                return Result(ResultStatus.REJECTED, str(exc))
            return Result(ResultStatus.SUCCESS)

        result = await run(f"config:patch:{uuid4().hex}", "保存配置", update)
        return {**response(result), "venues": {key: config.target_date(key) for key in store.venues}}

    @app.put("/api/jobs/{name}")
    async def control_job(name: str, data: JobIn):
        if name == "vid":
            await (vid.start if data.running else vid.close)()
            publish()
            return {"ok": True, "started": data.running, "count": vid.snapshot()["count"]}
        if name not in ("auto", "leak", "refresh"):
            raise HTTPException(404, f"未知任务 {name!r}")
        venue = gym_for(data.venue)
        key = venue.category
        if not data.running:
            if name == "refresh":
                for task_id in list(scheduler.tasks):
                    if task_id.startswith(f"refresh:{key}:"):
                        scheduler.stop(task_id)
            else:
                task_id = f"{'watch' if name == 'leak' else name}:{key}"
                task = scheduler.get(task_id)
                if task and task is not scheduler.current:
                    task.details.update(msg="已停止", phase="stopped")
                scheduler.stop(task_id)
            return {"ok": True}
        if name == "auto":
            return response(start_auto(venue))
        if name == "leak":
            try:
                scheduler.add(create_watch_task(venue, config.watches[key], api, store, scheduler))
            except ValueError as exc:
                return {"ok": False, "msg": str(exc)}
            return {"ok": True}
        day = data.date.isoformat() if data.date else config.target_date(key)
        task_id = f"refresh:{key}:{day}"
        details = {"done": 0, "total": len(venue.courts)}

        def progress():
            details["done"] += 1
            scheduler.changed()

        async def action():
            return await api.refresh_courts(venue, day, stop=scheduler.stop_event(task_id),
                                            on_progress=progress)

        if scheduler.get(task_id) is None:
            scheduler.add(Task(task_id, f"刷新 {venue.label}", action, time.time(), priority=MANUAL_PRIORITY,
                               details=details))
        return {"ok": True, "total": len(venue.courts)}

    @app.post("/api/token/fetch")
    async def token_fetch():
        async def action():
            try:
                await auth.refresh()
            except AuthError as exc:
                return Result(ResultStatus.AUTH_FAILED, str(exc))
            return Result(ResultStatus.SUCCESS, "已获取 Token")
        return response(await run("token", "获取 Token", action))

    @app.post("/api/reserve")
    async def reserve(data: ReserveIn):
        if not store.venues:
            return {"accepted": False, "kind": "setup", "msg": "尚未生成配置，请先获取 Token 并同步"}
        venue = gym_for(data.venue)
        key = venue.category
        day = data.date.isoformat() if data.date else config.target_date(key)
        court = venue.court(data.court_no)
        problem = (f"{venue.label} 没有场地 {data.court_no!r}" if not court else
                   "不能预约过去的日期" if day < Date.today().isoformat() else
                   venue.validate_slot(data.start, data.end))
        if problem:
            return {"accepted": False, "kind": "err", "label": "无法预约", "msg": problem}
        target = ReservationTarget(venue.id, court.id, data.start, data.end)
        task_id = f"reserve:{key}:{court.no}:{day}:{data.start}-{data.end}"
        if scheduler.get(task_id):
            return {"accepted": False, "kind": "warn", "label": "该时段已在提交"}
        details = {"venue": key, "gym": venue.name, "court": court.no, "name": court.name,
                   "date": day, "start": data.start, "end": data.end, "scope": "manual"}

        async def action():
            started_at = time.monotonic()
            result = await api.reserve(target, venue=venue, date=day,
                                       stop=scheduler.stop_event(task_id),
                                       manual_timing=(registered_at, started_at, holder))
            kind = "ok" if result.ok else "uncertain" if result.status == ResultStatus.UNKNOWN else "err"
            log.log(logging.INFO if result.ok else logging.WARNING, "%s %s %s %s–%s：%s",
                    venue.label, day, court.name, data.start, data.end, result.message)
            publish("order.result", {**details, **response(result), "kind": kind})
            return result

        holder = scheduler.current.id if scheduler.current else "idle"
        registered_at = time.monotonic()
        scheduler.add(Task(task_id, f"手动预约 {court.name} {data.start}-{data.end}", action,
                           time.time(), priority=MANUAL_PRIORITY, details={"order": {**details, "phase": "submitting"}}))
        return {"accepted": True, **details}

    @app.delete("/api/reserve/{task_id}")
    async def stop_reserve(task_id: str):
        return {"ok": task_id.startswith("reserve:") and scheduler.stop(task_id)}

    @app.get("/api/orders")
    async def list_orders():
        if not store.venues:
            return {"ok": False, "kind": "setup", "msg": "尚未生成配置，请先获取 Token 并同步", "orders": []}
        result = await run("orders", "刷新订单", api.refresh_orders)
        return {**orders_view(), **response(result)}

    @app.delete("/api/orders/{order_id}")
    async def cancel_order(order_id: str):
        async def action():
            result = await api.cancel_order(order_id)
            if result.ok:
                finish_plan(order_id)
            return result
        return response(await run(f"cancel:{order_id}", "取消订单", action))

    @app.put("/api/orders/{order_id}/auto-cancel")
    async def auto_cancel(order_id: str, data: JobIn):
        key = f"auto_cancel:{order_id}"
        try:
            if not data.running:
                drop_plan(order_id)
                return {"ok": True, "msg": "已关闭自动退订"}
            if scheduler.get(key):
                return {"ok": True, "msg": "自动退订已在计划中"}
            order = next((order for order in store.orders if order.id == order_id), None)
            if order is None:
                return {"ok": False, "msg": "订单列表中找不到该订单，请先刷新订单"}
            at = int((datetime.fromisoformat(f"{order.date}T{order.target.start}") -
                      timedelta(minutes=15)).timestamp())
            if at <= time.time():
                return {"ok": False, "msg": "已过自动退订时间，请使用「立即取消」"}
            config.save_auto_cancel({**config.auto_cancel, order_id: at})
            register_plan(order_id, at, order.court_name)
        except (OSError, ValueError) as exc:
            return {"ok": False, "msg": str(exc)}
        return {"ok": True, "msg": "已计划开场前 15 分钟自动退订"}

    @app.get("/api/stream")
    async def stream():
        async def events():
            queue: asyncio.Queue = asyncio.Queue(maxsize=128)
            subscribers.add(queue)

            def frame(event, data):
                return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"

            try:
                previous = snapshot()
                log_seq = previous["logs"][-1]["seq"] if previous["logs"] else 0
                yield frame("snapshot", previous)
                while not app.state.stopping:
                    tick = 1 if vid.running or any(task.interval for task in scheduler.tasks.values()) else 20
                    try:
                        topic, data = await asyncio.wait_for(queue.get(), timeout=tick)
                        if topic:
                            yield frame(topic, data)
                    except TimeoutError:
                        if tick == 20:
                            yield ": ping\n\n"
                    current = snapshot(include_logs=False)
                    current.pop("logs")
                    patch = {key: value for key, value in current.items() if value != previous[key]}
                    if entries := logs.since(log_seq):
                        patch["logs"] = entries
                        log_seq = entries[-1]["seq"]
                    if patch:
                        yield frame("update", patch)
                    previous = current
            finally:
                subscribers.discard(queue)

        return StreamingResponse(events(), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})

    return app


if __name__ == "__main__":
    from server.main import main

    main()
