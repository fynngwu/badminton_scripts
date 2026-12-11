"""自动预约各阶段按计划唤醒，阶段之间交还执行权。"""
from __future__ import annotations

import logging
import time
from collections.abc import Callable, Mapping

from server.core.api import ReservationAPI
from server.core.auth import AuthError
from server.core.scheduler import CRITICAL_PRIORITY, Scheduler, Task
from server.core.vid import VidPool
from server.data.models import AutoConfig, AutoPlan, Result, ResultStatus, Venue
from server.utils.time import format_stamp, local_time, next_midnight, wait_until

log = logging.getLogger("court")
CRITICAL_LEAD, AUTH_LEAD, VID_LEAD, PREPARE_LEAD = 900, 45, 30, 0.2


def create_auto_task(venue: Venue, config: AutoConfig, date: str,
                     api: ReservationAPI, vid: VidPool, scheduler: Scheduler) -> Task:
    target = config.target
    court = venue.court_by_id(target.court_id)
    if court is None:
        raise ValueError(f"{venue.label} 请选择一个目标场地后再启动")
    trigger = local_time(config.trigger_at).timestamp()
    if time.time() >= trigger:
        raise ValueError(f"{venue.label} 已错过触发时刻，本次取消")
    task_id = f"auto:{venue.category}"
    critical = trigger - CRITICAL_LEAD
    plan = AutoPlan(venue.category, venue.name, target, date, config.trigger_at,
                    court.no, court.name, trigger)
    prepared = None
    details = {"phase": "init", "msg": f"等待 {format_stamp(critical)} 进入临界阶段", "plan": plan}

    def advance(at: float, phase: str, msg: str) -> None:
        task.run_at = at
        details.update(phase=phase, msg=msg)

    async def action() -> Result | None:
        nonlocal prepared
        stop = scheduler.stop_event(task_id)
        phase = details["phase"]
        if phase == "init":
            log.info("%s 自动模式进入临界阶段，计划 %s", venue.label, format_stamp(trigger))
            advance(trigger - AUTH_LEAD, "critical", f"临界阶段：等待 {plan.trigger_at} 下单")
        elif phase == "critical" and task.run_at == trigger - AUTH_LEAD:
            started = time.monotonic()
            try:
                changed = await api.auth.refresh()
                outcome = "获取新 Token" if changed else "获取相同 Token"
            except AuthError as exc:
                outcome = f"获取失败（{exc}）"
            log.info("%s 主动刷新 %s，耗时 %.0fms", venue.label, outcome, (time.monotonic() - started) * 1000)
            advance(trigger - VID_LEAD, "critical", f"等待 {plan.trigger_at} 下单")
        elif phase == "critical":
            vid.start(task_id)
            advance(trigger - PREPARE_LEAD, "waiting", f"等待 {plan.trigger_at} 下单")
        elif phase == "waiting":
            prepared = api.prepare_order(target, venue, court, date)
            details["order"] = {"venue": plan.venue, "scope": "auto", "court": plan.court_no,
                                "name": plan.court_name, "date": date, "start": target.start,
                                "end": target.end, "phase": "preparing"}
            advance(trigger, "preparing", f"{court.name} 准备下单")
        else:
            details["order"]["phase"] = "sending"
            details.update(phase="ordering", msg=f"{court.name} 正在下单")
            scheduler.changed()
            result = await api.reserve(target, venue=venue, date=date, stop=stop,
                                       prepared=prepared)
            details.update(phase="done", msg=result.message, applied=result)
            log.log(logging.INFO if result.ok else logging.WARNING, "%s 自动预约 计划 %s 实际 %s：%s",
                    venue.label, format_stamp(trigger),
                    format_stamp(result.sent_at) if result.sent_at else "未发送", result.message)
            return result
        return None

    def finish() -> None:
        vid.stop(task_id)
        details.pop("order", None)
        if details["phase"] not in ("done", "stopped"):
            details.update(phase="stopped" if task.stop.is_set() else "done", msg="")

    task = Task(task_id, f"{venue.label} 全自动", action, critical, CRITICAL_PRIORITY,
                details=details, keep_details=True, priority_at=critical, on_finish=finish)
    return task


async def daily_restart(scheduler: Scheduler, venues: Mapping[str, Venue],
                        get_auto_config: Callable[[str], AutoConfig],
                        start_auto: Callable[[Venue], Result],
                        on_day_change: Callable[[], None]) -> None:
    while True:
        await wait_until(next_midnight())
        on_day_change()
        for key, venue in venues.items():
            if get_auto_config(key).daily_restart and not scheduler.get(f"auto:{key}"):
                result = start_auto(venue)
                log.log(logging.INFO if result.ok else logging.WARNING, "%s 跨天自动启动：%s",
                        venue.label, result.message)
