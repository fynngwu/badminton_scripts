"""自动模式在临界阶段取得执行权，按冻结计划依次准备和下单。"""
from __future__ import annotations

import logging
import time
from collections.abc import Callable, Mapping
from uuid import uuid4

from server.core.api import ReservationAPI
from server.core.scheduler import Scheduler, Task
from server.core.vid import VidPool
from server.data.models import AutoConfig, AutoPlan, Court, Result, ResultStatus, Venue
from server.utils.time import format_stamp, local_time, next_midnight, wait_until

log = logging.getLogger("court")
CRITICAL_LEAD = 15 * 60
AUTH_LEAD = 45
VID_LEAD = 30
# 保留原来用于准备下单的 200ms 余量，容纳唤醒和开始发送的延迟。
SEND_WINDOW = 0.2


def auto_conflict(scheduler: Scheduler, *, start: float, end: float,
                  exclude: str = "") -> Task | None:
    for task in scheduler.tasks.values():
        if task.id == exclude or scheduler.stop_event(task.id).is_set():
            continue
        if task.id.startswith("auto:"):
            until = task.details["plan"].trigger_time
        elif task.id.startswith("auto_cancel:"):
            until = task.run_at
        else:
            continue
        if start <= until and task.run_at <= end:
            return task
    return None


def create_auto_task(venue: Venue, config: AutoConfig, date: str,
                     api: ReservationAPI, vid: VidPool, scheduler: Scheduler) -> Task:
    target = config.target
    court = venue.court_by_id(target.court_id) if target.selected else None
    if court is None:
        raise ValueError(f"{venue.label} 请选择一个目标场地后再启动")
    trigger = local_time(config.trigger_at).timestamp()
    if time.time() >= trigger:
        raise ValueError(f"{venue.label} 已错过触发时刻，本次取消")
    run_at = trigger - CRITICAL_LEAD
    conflict = auto_conflict(scheduler, start=run_at, end=trigger)
    if conflict is not None:
        raise ValueError(f"{venue.label} 自动模式的临界阶段与「{conflict.name}」时间冲突")
    plan = AutoPlan(venue.category, venue.name, target, date, config.trigger_at,
                    court.no, court.name, trigger)
    details = {"phase": "init", "msg": f"等待 {format_stamp(run_at)} 进入临界阶段",
               "plan": plan}

    async def action() -> Result:
        return await run_auto(plan, venue, court, api, vid, scheduler, details)

    return Task(f"auto:{venue.category}", f"{venue.label} 全自动", action, run_at, 50,
                details=details, keep_details=True)


async def run_auto(plan: AutoPlan, venue: Venue, court: Court, api: ReservationAPI,
                   vid: VidPool, scheduler: Scheduler, details: dict) -> Result:
    task_id = f"auto:{plan.venue}"
    stop = scheduler.stop_event(task_id)
    trigger = plan.trigger_time
    owns_vid = False

    def update(phase: str, msg: str) -> None:
        details.update(phase=phase, msg=msg)
        scheduler.changed()

    def stopped() -> Result:
        update("stopped", "自动模式已停止")
        return Result(ResultStatus.REJECTED, details["msg"])

    def missed() -> Result:
        msg = "错过触发时刻，本次取消"
        update("done", msg)
        log.warning("%s 自动模式: %s（计划 %s）", venue.label, msg, format_stamp(trigger))
        return Result(ResultStatus.REJECTED, msg)

    try:
        if time.time() >= trigger:
            return missed()
        update("critical", f"临界阶段：等待 {plan.trigger_at} 下单")
        log.info("%s 自动模式进入临界阶段，计划 %s 预约 %s %s–%s", venue.label,
                 format_stamp(trigger), plan.court_name, plan.target.start, plan.target.end)
        if not await wait_until(trigger - AUTH_LEAD, stop):
            return stopped()
        if time.time() >= trigger:
            return missed()
        probe = await api.probe(venue, court, plan.date, stop=stop)
        log.log(logging.INFO if probe.ok else logging.WARNING,
                "%s 自动模式鉴权探测%s：%s", venue.label,
                "成功" if probe.ok else "失败", probe.message or "已收到只读接口响应")
        if not await wait_until(trigger - VID_LEAD, stop):
            return stopped()
        if time.time() >= trigger:
            return missed()
        details["order"] = {"venue": plan.venue, "scope": "auto", "court": plan.court_no,
                            "name": plan.court_name, "date": plan.date,
                            "start": plan.target.start, "end": plan.target.end,
                            "phase": "preparing"}
        update("waiting", f"等待 {plan.trigger_at} 下单")
        owns_vid = True
        await vid.start(task_id)
        if not await wait_until(trigger, stop):
            return stopped()
        if time.time() > trigger + SEND_WINDOW:
            return missed()

        details["order"]["phase"] = "sending"
        update("ordering", f"{plan.court_name} 正在下单")
        result = await api.reserve(plan.target, venue=venue, date=plan.date, stop=stop,
                                   link_id=f"{task_id}:{uuid4().hex}",
                                   send_before=trigger + SEND_WINDOW)
        if stop.is_set() and result.sent_at is None:
            return stopped()
        details["applied"] = result
        update("done", f"结束：{result.message}（目标 {plan.court_name}）")
        log.log(logging.INFO if result.ok else logging.WARNING,
                "%s 自动模式: 计划 %s | 实际下单 %s | 返回 %s | %s",
                venue.label, format_stamp(trigger),
                format_stamp(result.sent_at) if result.sent_at is not None else "未下单",
                format_stamp(result.returned_at) if result.returned_at is not None else "",
                result.message)
        return result
    finally:
        details.pop("order", None)
        if owns_vid:
            await vid.stop(task_id)
        if details["phase"] not in ("done", "stopped"):
            update("done", "自动模式异常结束，请查看日志")


async def daily_restart(scheduler: Scheduler, venues: Mapping[str, Venue],
                        get_auto_config: Callable[[str], AutoConfig],
                        start_auto: Callable[[Venue], Result],
                        on_day_change: Callable[[], None]) -> None:
    while True:
        await wait_until(next_midnight())
        on_day_change()
        for key, venue in venues.items():
            if not get_auto_config(key).daily_restart or scheduler.get(f"auto:{key}"):
                continue
            result = start_auto(venue)
            log.log(logging.INFO if result.ok else logging.WARNING,
                    "%s 跨天自动启动%s：%s", venue.label,
                    "成功" if result.ok else "失败", result.message)
