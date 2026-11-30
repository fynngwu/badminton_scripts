"""检漏任务：查询与发现后的预约在同一 Operation 内完成。"""
from __future__ import annotations

import logging
import time
from datetime import datetime, timedelta

from server.booking import apply_refresh
from server.structures.common import ReservationTarget
from server.structures.job import Task
from server.utils.timefmt import format_stamp

log = logging.getLogger("court")


class LeakTask(Task):
    def __init__(self, runtime, booking, tuning, fetch_token, venue: str):
        super().__init__(f"leak:{venue}")
        self.runtime = runtime
        self.booking = booking
        self.tuning = tuning
        self.fetch_token = fetch_token
        self.venue = venue
        self.state = runtime.jobs.state(venue).leak
        self.gym = runtime.venue(venue)
        self.tag = runtime.venue_label(venue)
        self.state.found = None
        self.state.scanning = False
        self.state.cursor = 0
        self._next_order_check = time.monotonic()
        self._next_check = time.monotonic()
        self._probe_index = 0

    @staticmethod
    def _leak_dates(now: datetime | None = None) -> list[str]:
        now = now or datetime.now()
        days = 2 if now.hour >= 20 else 1
        return [d.isoformat() for i in range(days + 1)
                if (d := now.date() + timedelta(days=i)).weekday() in (1, 3)]

    @staticmethod
    def _leak_slot(date: str, *, now: datetime | None = None) -> list[tuple[str, str]]:
        now = now or datetime.now()
        slots: list[tuple[str, str]] = []
        for minute in range(18 * 60, 20 * 60 + 1, 30):
            start = f"{minute // 60:02d}:{minute % 60:02d}"
            dt = datetime.fromisoformat(f"{date}T{start}")
            if dt <= now:
                continue
            end = (dt + timedelta(hours=2)).strftime("%H:%M")
            slots.append((start, end))
        return slots

    @staticmethod
    def _paused(tuning, now: datetime) -> bool:
        current = now.strftime("%H:%M")
        return tuning.leak_pause_start <= current < tuning.leak_pause_end

    def _query_budget(self, now: datetime) -> float:
        if self._paused(self.tuning, now):
            return 0.0
        pause_start = datetime.fromisoformat(
            f"{now.date()}T{self.tuning.leak_pause_start}")
        if now < pause_start:
            return min(4.0, max(0.0, (pause_start - now).total_seconds() - 0.1))
        return 4.0

    def _wait(self) -> None:
        self._next_check = (time.monotonic()
                            + max(0.0, float(self.tuning.leak_interval)))
        self.priority = 0

    def update_priority(self) -> None:
        now = datetime.now()
        if self._paused(self.tuning, now) or time.monotonic() < self._next_check:
            self.priority = 0
            return
        self.priority = 10

    def run(self) -> None:
        self.priority = 0
        now = datetime.now()
        if self._paused(self.tuning, now):
            self.state.msg = (f"每日暂停 {self.tuning.leak_pause_start}–"
                              f"{self.tuning.leak_pause_end}")
            self._wait()
            return
        dates = [d for d in self._leak_dates(now)
                 if datetime.fromisoformat(d + "T20:00") > now]
        dates = [d for d in dates if d not in self.booking.booked_dates_in(self.venue)]
        if not dates:
            self.state.msg = "等待目标日期"
            self._wait()
            return
        pool = self.state.pool
        if not pool:
            self.state.msg = "未配置场地"
            self._wait()
            return
        combinations = [(date, court_no) for date in dates for court_no in pool]
        if not combinations:
            self.state.msg = "等待目标日期"
            self._wait()
            return
        date, court_no = combinations[self._probe_index % len(combinations)]
        self._probe_index += 1
        court = self.gym.court(court_no)
        if court is None:
            self.state.msg = "场地配置已变化，重新检查"
            self.state.cursor = self._probe_index
            self._wait()
            return
        self.state.cursor = self._probe_index
        self.state.scanning = True
        self.state.msg = f"正在检查 {date} {court.name}"
        self._start(self._probe(court, date), f"检漏查询 {court.no} {date}")

    def _start(self, coroutine, label: str) -> bool:
        return self.runtime.jobs.start_operation(
            self.id, coroutine, label=f"{self.id} | {label}")

    async def _probe(self, court, date: str) -> dict:
        check_orders = time.monotonic() >= self._next_order_check
        if check_orders:
            self._next_order_check = (time.monotonic()
                                      + max(0.0, float(self.tuning.leak_interval)))
            self.state.msg = "正在核对有效订单"
            orders = await self.booking.refresh_orders()
            if not orders.get("ok"):
                self.state.msg = f"订单核对失败：{orders.get('msg') or '未知错误'}"
                self._wait()
                self.state.scanning = False
                return {"ok": False, "msg": "订单核对失败"}
        budget = self._query_budget(datetime.now())
        if budget < 4.0:
            self._wait()
            self.state.scanning = False
            return {"ok": False, "msg": "暂停窗口"}
        result = await self.booking.query_court(
            self.venue, court, date, budget, quiet=True)
        live = apply_refresh(
            self.runtime, self.venue, court.id, court.no, result, date)
        if live is None:
            self.state.msg = "场地配置已变化，查询结果已丢弃"
            self._wait()
            self.state.scanning = False
            return {"ok": False, "msg": "场地配置已变化"}
        if not result.get("ok"):
            self.state.msg = (
                f"查询失败，等待重试：{result.get('error', '未知错误')}")
            log.warning("%s 检漏 %s %s", self.tag, date, self.state.msg)
            if result.get("auth_fail"):
                self.state.msg = "鉴权失败，正在自动获取 Token"
                token_result = await self.fetch_token()
                self.state.msg = (
                    "已取得 Token，下一轮重新鉴权" if token_result.get("ok")
                    else f"Token 恢复失败：{token_result['msg']}")
            self._wait()
            self.state.scanning = False
            return result
        slot = self._leak_slot(date)
        block = self.gym.booking_rules().block
        start, end = next(
            ((s, e) for s, e in slot
             if live.available(date, s, e, block)), ("", ""))
        self.state.scanning = False
        if not start:
            self._wait()
            return {"ok": True, "start": ""}
        found_at = format_stamp()
        self.state.msg = f"发现 {date} {live.name} {start}-{end}，正在自动预约"
        log.info("%s 检漏发现：%s %s %s-%s", self.tag, date, live.name, start, end)
        record = {
            "found_at": found_at, "court": live.no,
            "name": live.name, "date": date, "start": start, "end": end,
            "sent_at": "", "returned_at": "", "confirmed_at": "",
            "result": "pending", "elapsed_ms": 0,
        }
        target = ReservationTarget(self.gym.id, live.id, start, end)
        result = await self.booking.reserve_target(
            "leak", self.venue, self.gym.name, target, date, start, end,
            live.no, live.name, plan=None,
            link_id=f"{self.id}:{found_at}")
        if self.stop_requested:
            return {"ok": False, "kind": "cancelled", "msg": "检漏已停止"}
        record.update(
            sent_at=result.get("sent_at", ""),
            returned_at=result.get("returned_at", ""),
            result=result.get("kind", "error"), msg=result.get("msg", ""),
            elapsed_ms=int(result.get("elapsed_ms") or 0))
        self.state.found = record
        await self.runtime.bus.publish("leak.found", record)
        if result.get("ok"):
            self._finish()
            self.state.msg = (f"预约成功：{date} {live.name} {start}-{end}，检漏已停止")
            log.info("%s 检漏预约成功：发现 %s | 下单 %s | 返回 %s | 耗时 %dms",
                     self.tag, found_at, record["sent_at"], record["returned_at"],
                     record["elapsed_ms"])
        else:
            self.state.msg = f"预约未成功，继续检漏：{result.get('msg', '')}"
            self._wait()
        return {"ok": bool(result.get("ok")), "kind": result.get("kind"),
                "msg": result.get("msg"), "record": record}

    def _finish(self) -> None:
        self._wait()
        self.runtime.jobs.request_stop(self.id)

    def on_result(self, result: dict) -> None:
        if result.get("ok") and self.state.found \
                and self.state.found.get("result") == "ok":
            self._finish()


def start_leak(runtime, booking, tuning, fetch_token, venue: str) -> dict:
    gym = runtime.venue(venue)
    if not gym.supports_leak:
        return {"ok": False, "msg": f"{gym.label} 不支持检漏模式"}
    task_id = f"leak:{venue}"
    if task_id in runtime.jobs.registered:
        return {"ok": True}
    if not gym.courts:
        return {"ok": False, "msg": f"请先配置 {gym.name} 的场地"}
    state = runtime.jobs.state(venue).leak
    state.msg = "等待检查"
    state.pool = [court.no for court in gym.courts.values()][:10]
    state.found = None
    state.scanning = False
    state.cursor = 0
    runtime.jobs.register(LeakTask(runtime, booking, tuning, fetch_token, venue))
    log.info("%s 检漏模式已启动", gym.label)
    return {"ok": True}


def leak_state(jobs, tuning, venue: str) -> dict:
    state = jobs.state(venue).leak
    return {
        "running": f"leak:{venue}" in jobs.registered,
        "msg": state.msg, "dates": LeakTask._leak_dates(),
        "paused": LeakTask._paused(tuning, datetime.now()),
    }


async def stop_leak(runtime, venue: str) -> None:
    found = runtime.jobs.state(venue).leak.found
    if found is not None and found.get("result") == "pending":
        found.update(result="cancelled", confirmed_at=format_stamp(),
                     msg="检漏停止，下单任务取消")
    if found is not None:
        await runtime.bus.publish("leak.found", found)
    runtime.jobs.request_stop(f"leak:{venue}")
    runtime.jobs.state(venue).leak.msg = "已停止"
