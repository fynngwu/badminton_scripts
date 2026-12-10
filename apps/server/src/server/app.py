"""FastAPI、现有前端状态格式及 SSE 增量推送。"""
from __future__ import annotations

import asyncio
import json
import logging
import time
from dataclasses import asdict
from datetime import date as Date
from datetime import datetime, timedelta
from pathlib import Path
from uuid import uuid4

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse, PlainTextResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from server.core.auth import AuthError
from server.core.scheduler import Scheduler, Task
from server.data.models import ReservationTarget, Result, ResultStatus
from server.tasks.auto import auto_conflict, create_auto_task
from server.tasks.watch import create_watch_task, target_dates

log = logging.getLogger("court")
WEB_DIST = Path(__file__).resolve().with_name("web_dist")
TOPICS = {"config": "config.updated", "jobs": "jobs", "device": "device.updated",
          "system": "system.updated", "orders": "orders.updated", "order": "order.state",
          "auth": "auth.updated", "results": "results.updated"}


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
    return datetime.fromtimestamp(value).strftime("%Y-%m-%d %H:%M:%S.%f")[:-3] if value else ""


def display_result(result: Result) -> dict:
    return {"result": "成功" if result.ok else "待确认" if result.status == ResultStatus.UNKNOWN else "失败",
            "msg": result.message, "sent_at": stamp(result.sent_at), "returned_at": stamp(result.returned_at),
            "confirmed_at": stamp((result.data or {}).get("confirmed_at")),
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

    def gym_for(key: str | None):
        venue = store.venues.get(key or next(iter(store.venues), ""))
        if venue is None:
            raise HTTPException(404, f"未知场馆 {key!r}")
        return venue

    def start_auto(venue) -> Result:
        try:
            task = create_auto_task(venue, config.auto(venue.category),
                                    config.target_date(venue.category), api, vid, scheduler)
            scheduler.add(task)
        except ValueError as exc:
            return Result(ResultStatus.REJECTED, str(exc))
        return Result(ResultStatus.SUCCESS, "自动模式已启动")

    async def run(key, name, action) -> Result:
        if not scheduler.get(key):
            scheduler.add(Task(key, name, action, time.time(), priority=20))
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
        schedule = scheduler.snapshot()
        return {"venues": venues, "vid": vid.snapshot(),
                "scheduler": {key: schedule[key] for key in ("tasks", "holder")}}

    def orders_view() -> dict:
        return {"ok": not store.orders_error, "msg": store.orders_error, "orders": [
            {"id": order.id, "date": order.date, "start": order.target.start, "end": order.target.end,
             "gym_id": order.target.venue_id, "gym": order.venue_name,
             "court": order.court_name, "court_id": order.target.court_id}
            for order in store.orders.values()
        ]}

    def order_view() -> dict:
        current = scheduler.current
        details = scheduler.details(current.id).get("order") if current else None
        waiting = next(iter(store.pending_orders.values()), None)
        if details is None and waiting:
            venue = next((venue for venue in store.venues.values()
                          if venue.id == waiting.target.venue_id), None)
            details = {"venue": venue.category if venue else "", "name": waiting.court_name,
                       "date": waiting.date, "start": waiting.target.start, "end": waiting.target.end,
                       "scope": "cancel" if waiting.cancel_id else "reserve", "phase": "unconfirmed"}
        return {"busy": details is not None, "pending_count": len(store.pending_orders), **(details or {})}

    def system_view() -> dict:
        ready = bool(store.venues and config.user and auth.user and config.user.id == auth.user.id)
        return {"ready": ready, "needs_sync": bool(auth.user and not ready),
                "syncing": scheduler.get("config:sync") is not None,
                "setup_error": config.sync_error, "config_error": ""}

    def device_view() -> dict:
        credentials = auth.snapshot()
        state = device.snapshot()
        fields = ("token_set", "issued_at", "issued_epoch", "refresh_epoch", "valid")
        return {**state, **{key: credentials[key] for key in fields},
                "error": credentials["error"] or state["error"]}

    def found_view(found: dict) -> dict:
        outcome = found["outcome"]
        kind = "ok" if outcome.ok else "pending" if outcome.status == ResultStatus.UNKNOWN else "error"
        return {**{key: value for key, value in found.items() if key != "outcome"},
                **display_result(outcome), "result": kind}

    def order_settled(link_id, pending, result: Result) -> None:
        venue = next((row for row in store.venues.values() if row.id == pending.target.venue_id), None)
        key = venue.category if venue else ""
        auto = scheduler.details(f"auto:{key}")
        watch = scheduler.details(f"watch:{key}")
        found = watch.get("found") or {}
        for details, recorded in ((auto, auto.get("applied")), (watch, found.get("outcome"))):
            if isinstance(recorded, Result) and (recorded.data or {}).get("link_id") == link_id:
                recorded.status, recorded.message, recorded.order_id = result.status, result.message, result.order_id
                recorded.data["confirmed_at"] = time.time()
                details["msg"] = result.message
                if details is watch and result.ok:
                    scheduler.stop(f"watch:{key}", result=recorded)
        if pending.cancel_id and result.ok:
            finish_plan(pending.cancel_id)
        publish("order.result", {**response(result), "kind": "ok" if result.ok else "err",
                                 "label": "订单核对", "gym": venue.name if venue else "",
                                 "name": pending.court_name, "date": pending.date})

    api.on_settled = order_settled

    def snapshot(*, include_logs: bool = True) -> dict:
        venues = config.snapshot()
        credentials = auth.snapshot()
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
            "config": {"order": {"token_set": credentials["token_set"]}, "venues": venues,
                       "venue_order": list(venues), "default_venue": next(iter(venues), ""),
                       "ready": system["ready"], "syncing": system["syncing"], "error": system["config_error"]},
            "jobs": jobs_view(), "courts": courts, "logs": logs.since() if include_logs else [],
            "leak_found": {key: found_view(found) for key in venues
                           if (found := scheduler.details(f"watch:{key}").get("found"))},
            "orders": orders_view(), "order": order_view(), "system": system, "device": device_view(),
            "auth": credentials, "results": {key: response(value) for key, value in store.results.items()},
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

        scheduler.add(Task(key, f"{name or order_id} 自动退订", cancel, cancel_at, priority=30))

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
                conflict = auto_conflict(scheduler, start=at, end=at, exclude=key)
                if conflict:
                    log.warning("自动退订 %s 与 %s 时间冲突，计划未注册", order_id, conflict.name)
                else:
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

    @app.get("/api/system")
    async def system_state():
        return system_view()

    @app.get("/api/device")
    async def device_state():
        return device_view()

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
        changes = data.model_dump(exclude_none=True, exclude={"venue", "token"})
        venue = gym_for(data.venue) if changes else None
        key = venue.category if venue else ""

        async def update():
            try:
                court = changes.get("court_no")
                if court and not venue.court(court):
                    raise ValueError(f"{venue.label} 没有场地 {court!r}")
                token = data.token.strip() if data.token else ""
                credential = await auth.verify_manual(token, verify=api.verify_user) if token else None
                if changes or credential:
                    config.update(key, changes, manual=credential)
                if credential:
                    auth.update(credential)
            except (AuthError, OSError, TypeError, ValueError) as exc:
                return Result(ResultStatus.REJECTED, str(exc))
            return Result(ResultStatus.SUCCESS)

        result = (await run(f"config:patch:{uuid4().hex}", "保存配置", update)
                  if data.token else await update())
        return {**response(result), "venues": {key: config.target_date(key) for key in store.venues}}

    @app.put("/api/jobs/{name}")
    async def control_job(name: str, data: JobIn):
        if name == "vid":
            async def action():
                await (vid.start() if data.running else vid.stop())
                return Result(ResultStatus.SUCCESS)
            result = await run(f"vid:{data.running}", "启动 VID 池" if data.running else "停止 VID 池", action)
            return {**response(result), "started": data.running and result.ok, "count": vid.snapshot()["count"]}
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

        def progress(court, result):
            details["done"] += 1
            if not result.ok:
                publish("refresh.result", {"venue": key, "gym": venue.name, "date": day,
                                           "court": court.no, "name": court.name, "ok": False,
                                           "ts": stamp(result.returned_at), "error": result.message})
            scheduler.changed()

        async def action():
            return await api.refresh_courts(venue, day, stop=scheduler.stop_event(task_id),
                                            on_progress=progress)

        if scheduler.get(task_id) is None:
            scheduler.add(Task(task_id, f"刷新 {venue.label}", action, time.time(), priority=20,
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
            result = await api.reserve(target, venue=venue, date=day, stop=scheduler.stop_event(task_id))
            kind = "ok" if result.ok else "uncertain" if result.status == ResultStatus.UNKNOWN else "err"
            log.log(logging.INFO if result.ok else logging.WARNING, "%s %s %s %s–%s：%s",
                    venue.label, day, court.name, data.start, data.end, result.message)
            publish("order.result", {**details, **response(result), "kind": kind})
            return result

        scheduler.add(Task(task_id, f"手动预约 {court.name} {data.start}-{data.end}", action,
                           time.time(), priority=20, details={"order": {**details, "phase": "submitting"}}))
        return {"accepted": True, **details}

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
            order = store.orders.get(order_id)
            if order is None:
                return {"ok": False, "msg": "订单列表中找不到该订单，请先刷新订单"}
            at = int((datetime.fromisoformat(f"{order.date}T{order.target.start}") -
                      timedelta(minutes=15)).timestamp())
            if at <= time.time():
                return {"ok": False, "msg": "已过自动退订时间，请使用「立即取消」"}
            conflict = auto_conflict(scheduler, start=at, end=at, exclude=key)
            if conflict:
                return {"ok": False, "msg": f"自动退订与 {conflict.name} 时间冲突"}
            config.save_auto_cancel({**config.auto_cancel, order_id: at})
            register_plan(order_id, at, order.court_name)
        except (OSError, ValueError) as exc:
            return {"ok": False, "msg": str(exc)}
        return {"ok": True, "msg": "已计划开场前 15 分钟自动退订"}

    @app.get("/api/stream")
    async def stream():
        def courts_by_key(state):
            return {(row["venue"], row["date"], row["court"]): row for row in state["courts"]}

        async def events():
            queue: asyncio.Queue = asyncio.Queue(maxsize=128)
            subscribers.add(queue)
            seq = 0

            def frame(topic, data):
                nonlocal seq
                seq += 1
                payload = data if topic == "snapshot" else {"_seq": seq, "_topic": topic, "data": data}
                return f"id: {seq}\nevent: {topic}\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n"

            try:
                previous = snapshot()
                log_seq = previous["logs"][-1]["seq"] if previous["logs"] else 0
                yield frame("snapshot", previous)
                while True:
                    tick = 1 if any(task.interval for task in scheduler.tasks.values()) else 20
                    try:
                        topic, data = await asyncio.wait_for(queue.get(), timeout=tick)
                        if topic:
                            yield frame(topic, data)
                    except TimeoutError:
                        if tick == 20:
                            yield ": ping\n\n"
                    current = snapshot(include_logs=False)
                    for key, event in TOPICS.items():
                        if current[key] != previous[key]:
                            yield frame(event, current[key])
                    old, new = courts_by_key(previous), courts_by_key(current)
                    resets = {key[:2] for key in old.keys() - new.keys()}
                    for venue, day in sorted(resets):
                        yield frame("refresh.reset", {"venue": venue, "date": day})
                    for key, row in new.items():
                        if row != old.get(key) or key[:2] in resets:
                            yield frame("refresh.result", row)
                    for key in previous["leak_found"].keys() - current["leak_found"].keys():
                        yield frame("leak.found", {"venue": key})
                    for key, found in current["leak_found"].items():
                        if found != previous["leak_found"].get(key):
                            yield frame("leak.found", found)
                    for entry in logs.since(log_seq):
                        log_seq = entry["seq"]
                        yield frame("log", entry)
                    previous = current
            finally:
                subscribers.discard(queue)

        return StreamingResponse(events(), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})

    return app


if __name__ == "__main__":
    from server.main import main

    main()
