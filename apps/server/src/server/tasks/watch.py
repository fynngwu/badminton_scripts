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


async def settle_unknown(venue: Venue, api: ReservationAPI, store: Store,
                         target: ReservationTarget, date: str, court_name: str,
                         stop: asyncio.Event) -> bool | None:
    """结果未知后立即核对一次订单，只看本次预约的目标是否已创建。

        返回 True 表示该目标已有订单（应结束检漏），False 表示确认没有
        （可以继续），None 表示订单查询失败（无法判断，下一轮先重新查询）。
    """
    result = await api.refresh_orders(quiet=True, stop=stop)
    if not result.ok:
        store.orders_known = False
        log.warning("%s 结果未知且订单查询失败，下一轮先重新查询订单：%s",
                    venue.label, result.message)
        return None
    created = any(order.matches(target, date, court_name) for order in store.orders)
    log.info("%s 结果未知，订单核对完成：%s", venue.label,
             "目标已预约，结束检漏" if created else "目标未预约，继续检漏")
    return created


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
                    target = ReservationTarget(current.id, court.id, start, end)
                    result = await api.reserve(target, venue=current, date=date, stop=stop)
                    details.update(found={**record, "outcome": result}, msg=result.message)
                    log.log(logging.INFO if result.ok else logging.WARNING,
                            "%s 检漏 %s %s %s–%s：%s", current.label, date, court.name, start, end, result.message)
                    if result.ok:
                        task.interval = None
                        return result
                    if result.status == ResultStatus.UNKNOWN:
                        # 平台可能已受理：立即核对本次预约的目标。已创建则结束检漏并
                        # 把结果记为成功；确认没有则继续本轮；核对失败无法判断，结束
                        # 本轮并保留轮询，下一轮开始前会先重新查询订单。
                        settled = await settle_unknown(current, api, store, target,
                                                       date, court.name, stop)
                        if settled:
                            task.interval = None
                            result.status = ResultStatus.SUCCESS
                            result.message = "预约已确认创建"
                            details.update(found={**record, "outcome": result}, msg=result.message)
                            return result
                        if settled is None:
                            return Result(ResultStatus.UNKNOWN,
                                          f"{result.message}；订单核对失败，下一轮先重新查询")
                        continue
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
