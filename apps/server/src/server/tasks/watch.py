"""检漏业务执行一轮，下一轮时间由调度器安排。"""
from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable
from datetime import datetime, timedelta
from uuid import uuid4

from server.core.api import ReservationAPI
from server.core.scheduler import Scheduler, Task
from server.data.models import Court, ReservationTarget, Result, ResultStatus, Venue, WatchConfig
from server.data.store import Store
from server.utils.time import format_stamp

log = logging.getLogger("court")


def target_dates(venue: Venue, config: WatchConfig, store: Store) -> list[str]:
    now = datetime.now()
    booked = store.booked_dates(venue.id)
    offsets = (1, 2) if now.hour >= 20 else (0, 1)
    return [day.isoformat() for offset in offsets
            if (day := now.date() + timedelta(days=offset)).weekday() in config.weekdays
            and day.isoformat() not in booked]


def target_slots(venue: Venue, config: WatchConfig, date: str) -> list[tuple[str, str]]:
    now = datetime.now()
    return [(start, end) for start, end in config.slots(venue)
            if datetime.fromisoformat(f"{date}T{start}") > now]


def create_watch_task(venue: Venue, config: WatchConfig, api: ReservationAPI,
                      store: Store, scheduler: Scheduler) -> Task:
    if not venue.courts:
        raise ValueError(f"请先配置 {venue.name} 的场地")
    if not config.slots(venue):
        raise ValueError(f"{venue.label} 没有满足检漏配置的合法时段")

    task_id = f"watch:{venue.category}"
    failed_rounds = 0
    details = {"config": config, "msg": "等待检查", "scanning": False, "found": None,
               "date": "", "total": 0, "done": 0, "ok": 0, "failed": 0}

    def record_round(error: str = "") -> None:
        nonlocal failed_rounds
        if error:
            failed_rounds += 1
            if failed_rounds == 3:
                log.warning("%s 检漏连续3轮异常：%s", venue.label, error)
        else:
            if failed_rounds >= 3:
                log.info("%s 检漏已恢复正常", venue.label)
            failed_rounds = 0

    async def action() -> Result:
        current_venue = store.venues.get(venue.category)
        if current_venue is None or not any(no in current_venue.courts for no in config.courts):
            msg = f"{venue.label} 检漏所选场地已不存在，任务已停止"
            details["msg"] = msg
            log.warning(msg)
            scheduler.stop(task_id)
            return Result(ResultStatus.REJECTED, msg)
        return await scan_once(current_venue, config, api, store, scheduler, details, record_round)

    log.info("%s 检漏模式启动：星期 %s 场地 %s %s–%s 起 %d 分钟，间隔 %gs",
             venue.label, config.weekdays, config.courts, config.start, config.end,
             config.duration, config.interval)
    return Task(task_id, f"{venue.label} 检漏模式", action, time.time(),
                interval=config.interval, details=details, keep_details=True)


async def scan_once(venue: Venue, config: WatchConfig, api: ReservationAPI, store: Store,
                    scheduler: Scheduler, details: dict,
                    record_round: Callable[[str], None]) -> Result:
    task_id = f"watch:{venue.category}"
    stop = scheduler.stop_event(task_id)

    def stopped() -> Result:
        details["msg"] = "已停止"
        return Result(ResultStatus.REJECTED, details["msg"])

    details.update(scanning=True, date="", total=0, done=0, ok=0, failed=0)
    scheduler.changed()
    try:
        orders = await api.refresh_orders(quiet=True, stop=stop)
        if stop.is_set():
            found = details["found"]
            if found is not None and found["outcome"].ok:
                return found["outcome"]
            return stopped()
        if not orders.ok:
            details["msg"] = f"订单核对失败：{orders.message}"
            record_round(details["msg"])
            return orders

        courts = [venue.courts[no] for no in config.courts if no in venue.courts]
        failed = 0
        last_failure = None
        for date in target_dates(venue, config, store):
            if stop.is_set():
                return stopped()
            slots = target_slots(venue, config, date)
            if not slots:
                continue
            details.update(date=date, total=len(courts), done=0, ok=0, failed=0)
            scheduler.changed()
            query_stop = asyncio.Event()

            async def stop_pending() -> None:
                await stop.wait()
                query_stop.set()

            async def query(court: Court) -> tuple[Court, Result]:
                return court, await api.query_court(venue, court, date, stop=query_stop)

            watcher = asyncio.create_task(stop_pending())
            queries = [asyncio.create_task(query(court)) for court in courts]
            try:
                for completed in asyncio.as_completed(queries):
                    court, result = await completed
                    if stop.is_set():
                        return stopped()
                    details["done"] += 1
                    details["ok" if result.ok else "failed"] += 1
                    scheduler.changed()
                    if not result.ok:
                        failed += 1
                        last_failure = result.status
                        log.debug("%s 检漏 %s %s 查询失败：%s", venue.label, date,
                                  court.name, result.message)
                        continue
                    block = venue.booking_rules().block
                    for start, end in slots:
                        if (datetime.fromisoformat(f"{date}T{start}") > datetime.now()
                                and result.data.available(start, end, block)):
                            query_stop.set()
                            record_round("")
                            return await _reserve(venue, court, date, start, end, api,
                                                  scheduler, task_id, details)
            finally:
                query_stop.set()
                watcher.cancel()
                await asyncio.gather(watcher, *queries, return_exceptions=True)

        details["msg"] = (f"本轮有 {failed} 个场地查询失败" if failed
                          else "本轮未发现可约场地")
        record_round(details["msg"] if failed else "")
        return Result(last_failure or ResultStatus.SUCCESS, details["msg"])
    finally:
        details["scanning"] = False


async def _reserve(venue: Venue, court: Court, date: str, start: str, end: str,
                   api: ReservationAPI, scheduler: Scheduler, task_id: str,
                   details: dict) -> Result:
    stop = scheduler.stop_event(task_id)
    found = {"venue": venue.category, "court": court.no, "name": court.name,
             "date": date, "start": start, "end": end}
    previous = details["found"]
    repeated = previous is not None and all(previous[key] == value for key, value in found.items())
    details.update(scanning=False, msg=f"发现 {date} {court.name} {start}–{end}，正在预约",
                   order={**found, "scope": "leak", "phase": "sending"})
    scheduler.changed()
    found["found_at"] = format_stamp()
    if not repeated:
        log.info("%s %s", venue.label, details["msg"])
    try:
        result = await api.reserve(ReservationTarget(venue.id, court.id, start, end),
                                   venue=venue, date=date, stop=stop,
                                   link_id=f"{task_id}:{uuid4().hex}",
                                   send_before=datetime.fromisoformat(f"{date}T{start}").timestamp())
    finally:
        details.pop("order", None)
    if stop.is_set() and result.sent_at is None:
        details["msg"] = "已停止"
        return result
    details["found"] = {**found, "outcome": result}
    if result.ok:
        details["msg"] = f"预约成功：{date} {court.name} {start}–{end}"
        scheduler.stop(task_id)
    else:
        details["msg"] = f"预约结果（继续检漏）：{result.message}"
    if not repeated or (result.status, result.message) != (
            previous["outcome"].status, previous["outcome"].message):
        elapsed_ms = result.elapsed_ms
        elapsed = f"耗时 {elapsed_ms}ms" if elapsed_ms is not None else "未发出请求"
        log.log(logging.INFO if result.ok else logging.WARNING,
                "%s %s（发现 %s，%s）", venue.label, details["msg"], found["found_at"], elapsed)
    scheduler.changed()
    return result
