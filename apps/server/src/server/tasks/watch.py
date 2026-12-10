"""检漏执行一轮，轮次之间交还调度器。"""
from __future__ import annotations

import asyncio
import logging
import time
from datetime import datetime, timedelta

from server.core.api import ReservationAPI
from server.core.scheduler import WATCH_PRIORITY, Scheduler, Task
from server.data.models import ReservationTarget, Result, ResultStatus, Venue, WatchConfig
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


def create_watch_task(venue: Venue, config: WatchConfig, api: ReservationAPI,
                      store: Store, scheduler: Scheduler) -> Task:
    if not config.slots(venue):
        raise ValueError(f"{venue.label} 没有满足检漏配置的合法时段")
    task_id = f"watch:{venue.category}"
    details = {"config": config, "msg": "等待检查", "scanning": False}

    async def action() -> Result:
        stop = scheduler.stop_event(task_id)
        current = store.venues[venue.category]
        courts = [current.courts[no] for no in config.courts if no in current.courts]
        if not courts:
            scheduler.stop(task_id)
            details["msg"] = "检漏所选场地已不存在"
            return Result(ResultStatus.REJECTED, details["msg"])

        details.update(scanning=True, date="", total=0, done=0, ok=0, failed=0)
        scheduler.changed()
        try:
            if not store.orders_known:
                orders = await api.refresh_orders(quiet=True, stop=stop)
                if not orders.ok:
                    details["msg"] = f"查询订单失败：{orders.message}"
                    log.warning("%s %s", current.label, details["msg"])
                    return orders
            for date in target_dates(current, config, store):
                slots = config.slots(current)
                if stop.is_set():
                    break
                if not slots:
                    continue
                details.update(date=date, total=len(courts), done=0, ok=0, failed=0)
                scheduler.changed()

                async def query(court):
                    return court, await api.query_court(current, court, date, stop=stop)

                queries = [asyncio.create_task(query(court)) for court in courts]
                found = None
                try:
                    for completed in asyncio.as_completed(queries):
                        court, result = await completed
                        if stop.is_set():
                            break
                        details["done"] += 1
                        details["ok" if result.ok else "failed"] += 1
                        scheduler.changed()
                        if not result.ok:
                            log.debug("%s 检漏 %s %s 查询失败：%s", current.label, date, court.name, result.message)
                            continue
                        block = current.booking_rules().block
                        found = next(((start, end) for start, end in slots
                                      if f"{date} {start}" > datetime.now().strftime("%Y-%m-%d %H:%M")
                                      and result.data.available(start, end, block)), None)
                        if found:
                            break
                finally:
                    for pending in queries:
                        pending.cancel()
                    await asyncio.gather(*queries, return_exceptions=True)
                if found:
                    start, end = found
                    record = {"venue": current.category, "date": date, "court": court.no, "name": court.name,
                              "start": start, "end": end, "found_at": format_stamp()}
                    details.update(scanning=False, msg=f"发现 {date} {court.name} {start}–{end}",
                                   order={**record, "scope": "leak", "phase": "sending"})
                    log.info("%s %s，进入预约", current.label, details["msg"])
                    scheduler.changed()
                    result = await api.reserve(ReservationTarget(current.id, court.id, start, end),
                                               venue=current, date=date, owner=task_id, stop=stop)
                    details.update(found={**record, "outcome": result}, msg=result.message)
                    log.log(logging.INFO if result.ok else logging.WARNING,
                            "%s 检漏 %s %s %s–%s：%s", current.label, date, court.name, start, end, result.message)
                    # 成功或结果未知都结束轮询：未知时平台可能已受理，重复预约会产生第二笔订单。
                    task.interval = None
                    return result
            details["msg"] = "已停止" if stop.is_set() else "本轮未发现可约场地"
            return Result(ResultStatus.REJECTED if stop.is_set() else ResultStatus.SUCCESS, details["msg"])
        except Exception:
            details["msg"] = "本轮异常，请查看日志"
            raise
        finally:
            details.update(scanning=False)
            details.pop("order", None)

    task = Task(task_id, f"{venue.label} 检漏模式", action, time.time(), WATCH_PRIORITY,
                interval=config.interval, details=details, keep_details=True)
    return task
