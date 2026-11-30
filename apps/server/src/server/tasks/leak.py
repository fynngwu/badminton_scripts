"""检漏任务：分工作单元查询与预约，单一 Operation 全局串行。"""
from __future__ import annotations

import logging
import time
from datetime import datetime, timedelta

from server.booking import apply_refresh
from server.structures.job import AutoPlan, Task
from server.structures.state import Runtime
from server.tasks.auto import AutoTask
from server.utils.timefmt import format_stamp

log = logging.getLogger("court")


class LeakTask(Task):
    def __init__(self, runtime: Runtime, booking, tuning, fetch_token, venue: str):
        super().__init__(f"leak:{venue}")
        self.runtime = runtime
        self.booking = booking
        self.tuning = tuning
        self.fetch_token = fetch_token
        self.venue = venue
        self.state = runtime.state(venue).leak
        self.gym = runtime.venue(venue)
        self.tag = runtime.venue_label(venue)
        self._next_check = time.monotonic() + max(0.0, float(tuning.leak_interval))
        self._need_orders = True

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

    def _active(self) -> bool:
        result = self.booking.current_order
        if result is not None and result.phase == "unconfirmed" \
                and result.scope == "leak" and result.result == "created":
            self.priority = 0
            self.runtime.jobs.unregister(self.id)
            return False
        found = self.state.found
        if found is not None and found.get("result") == "ok":
            self.priority = 0
            self.runtime.jobs.unregister(self.id)
            return False
        return True

    def update_priority(self) -> None:
        if not self._active():
            self.priority = 0
            return
        now = datetime.now()
        if self._paused(self.tuning, now):
            self.priority = 0
            return
        current = self.booking.current_order
        if current is not None and current.phase == "unconfirmed" \
                and current.scope == "leak":
            self.priority = 10
            return
        if time.monotonic() < self._next_check:
            self.priority = 0
            return
        self.priority = 10

    def run(self) -> None:
        if not self._active():
            self.priority = 0
            return
        now = datetime.now()
        if self._paused(self.tuning, now):
            self.state.msg = (f"每日暂停 {self.tuning.leak_pause_start}–"
                              f"{self.tuning.leak_pause_end}")
            self._wait()
            return
        self.priority = 0
        current = self.booking.current_order
        if current is not None and current.phase == "unconfirmed":
            self._verify(current)
            return
        dates = [d for d in self._leak_dates(now)
                 if datetime.fromisoformat(d + "T20:00") > now]
        if not dates:
            self.state.msg = "等待目标日期"
            self._wait()
            return
        booked = self.booking.booked_dates_in(self.venue)
        dates = [d for d in dates if d not in booked]
        if not dates:
            self.state.msg = "目标日期已有预约，等待订单变化"
            self._wait()
            return
        if self._query_budget(datetime.now()) < 4.0:
            self._wait()
            return
        if self._need_orders:
            self._refresh_orders()
            return
        date = dates[self.state.cursor % len(dates)]
        self.state.cursor += 1
        court_no = self.state.pool[self.state.cursor % len(self.state.pool)] \
            if self.state.pool else None
        if court_no is None:
            self.state.msg = "未配置场地"
            self._wait()
            return
        court = self.gym.court(court_no)
        if court is None:
            self.state.msg = "场地配置已变化，重新检查"
            self._wait()
            return
        if court.availability.get(date) is not None:
            slot = self._leak_slot(date)
            block = self.gym.booking_rules().block
            start, end = next(
                ((s, e) for s, e in slot
                 if court.available(date, s, e, block)), ("", ""))
            if start:
                self._submit(court, date, start, end)
                return
        self._query(court, date)

    def _wait(self) -> None:
        self._next_check = (time.monotonic()
                            + max(0.0, float(self.tuning.leak_interval)))
        self.priority = 0

    def _start(self, coroutine, label: str) -> bool:
        return self.runtime.jobs.start_operation(
            self.id, coroutine, label=f"{self.id} | {label}")

    def _refresh_orders(self) -> None:
        self.state.msg = "正在核对有效订单"

        async def operation():
            result = await self.booking.refresh_orders()
            self._need_orders = not result.get("ok")
            if result.get("ok"):
                self.state.msg = "有效订单已核对"
            return result

        self._start(operation(), "核对有效订单")

    def _verify(self, order) -> None:
        self.state.msg = "正在核对上一笔未确认订单"

        async def operation():
            status = await self.booking.refresh_and_status(order)
            self._need_orders = False
            if status == "unknown":
                self.state.msg = "上一笔订单结果未确认，等待订单查询恢复"
                self._wait()
            elif order.scope == "leak":
                if status == "created":
                    self.runtime.jobs.unregister(self.id)
                    return {"ok": True, "status": status}
                self.state.msg = "上一笔订单已确认未产生，恢复检查"
                log.info("%s 检漏复核：确认未产生订单，恢复检查", self.tag)
            else:
                self.state.msg = "其他模式未确认订单已核对，恢复检查"
                log.info("%s 检漏复核：其他模式订单核对完成（%s）", self.tag, status)
            return {"ok": status != "unknown", "status": status}

        self._start(operation(), "核对未确认订单")

    def _query(self, court, date: str) -> None:
        self.state.msg = f"正在检查 {date} {court.name}"

        async def operation():
            budget = self._query_budget(datetime.now())
            if budget < 4.0:
                self._wait()
                return {"ok": False, "msg": "暂停窗口"}
            result = await self.booking.query_court(
                self.venue, court, date, budget, quiet=True)
            live = apply_refresh(
                self.runtime, self.venue, court.id, court.no, result, date)
            if live is None:
                self.state.msg = "场地配置已变化，查询结果已丢弃"
                self._wait()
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
                return result
            slot = self._leak_slot(date)
            block = self.gym.booking_rules().block
            start, end = next(
                ((s, e) for s, e in slot
                 if live.available(date, s, e, block)), ("", ""))
            if start:
                self._submit(live, date, start, end)
            else:
                self._wait()
            return {"ok": True, "start": start}

        self._start(operation(), f"检漏查询 {court.no} {date}")

    def _submit(self, court, date: str, start: str, end: str) -> None:
        self.state.msg = f"发现 {date} {court.name} {start}-{end}，正在自动预约"
        log.info("%s 检漏发现：%s %s %s-%s", self.tag, date, court.name, start, end)
        record = {
            "found_at": format_stamp(), "court": court.no,
            "name": court.name, "date": date, "start": start, "end": end,
            "sent_at": "", "returned_at": "", "confirmed_at": "",
            "result": "pending", "elapsed_ms": 0,
        }
        found_at = record["found_at"]

        async def operation():
            order = self.booking.begin_order(
                "leak", self.venue, court.no, date, start, end, record)
            if order is None:
                record.update(result="cancelled", msg="已有下单任务，本次不提交")
                self.state.found = record
                await self.runtime.bus.publish("leak.found", record)
                self._wait()
                return {"ok": False, "msg": "已有下单任务"}
            self.state.found = record
            log.info("%s 检漏下单：%s", self.tag, court.name)
            kind, msg, outcome = await self.booking.place_order(order)
            record.update(result=kind, msg=msg)
            await self.booking.publish_order_result(
                self.venue, court.no, court.name, date, kind, msg, outcome)
            await self.runtime.bus.publish("leak.found", record)
            log.info("%s 检漏预约 %s：发现 %s | 下单 %s | 返回 %s | 耗时 %dms：%s",
                     self.tag, "成功" if kind == "ok" else "失败",
                     found_at, record.get("sent_at") or "",
                     record.get("returned_at") or "",
                     record.get("elapsed_ms", 0), msg)
            if kind == "ok":
                self.runtime.jobs.unregister(self.id)
            elif kind == "uncertain":
                self.state.msg = "预约结果不明确，订单核对失败，等待下一轮复核"
                self._wait()
            else:
                self.state.msg = f"预约未成功，继续检漏：{msg}"
                self._wait()
            return {"ok": kind == "ok", "kind": kind, "msg": msg}

        self._start(operation(), f"检漏预约 {court.no} {date}")

    async def retire(self) -> None:
        found = self.state.found
        if found is not None and found.get("result") == "pending":
            found.update(result="cancelled", confirmed_at=format_stamp(),
                         msg="检漏停止，下单任务取消")
        if found is not None:
            await self.runtime.bus.publish("leak.found", found)
        await self.runtime.jobs.retire(self.id)


class TaskManager:
    """engine 的任务装配接口；隐藏 Task 实例与调度细节。"""

    def __init__(self, runtime: Runtime, booking, tuning, fetch_token, start_vid_pool):
        self.runtime = runtime
        self.booking = booking
        self.tuning = tuning
        self.fetch_token = fetch_token
        self.start_vid_pool = start_vid_pool

    def auto_state(self, venue: str) -> dict:
        state = self.runtime.state(venue).auto
        return {
            "running": f"auto:{venue}" in self.runtime.jobs.registered,
            "phase": state.phase, "msg": state.msg, "applied": state.applied,
        }

    async def start_auto(self, venue: str) -> dict:
        gym = self.runtime.venue(venue)
        if not self.runtime.token:
            return {"ok": False, "msg": "未配置 token"}
        if f"auto:{venue}" in self.runtime.jobs.registered:
            return {"ok": False, "msg": f"{gym.label} 自动模式已在运行"}
        auto = self.runtime.config.auto(venue)
        target = auto.target
        court = gym.court_by_id(target.court_id) if target.selected else None
        if court is None:
            return {"ok": False,
                    "msg": f"{gym.label} 请选择一个目标场地（court_no）后再启动"}
        state = self.runtime.state(venue).auto
        state.phase = "init"
        state.msg = "初始化"
        state.applied = []
        state.plan = AutoPlan(
            venue=venue, venue_name=gym.name, target=target,
            date=self.runtime.target_date(venue),
            trigger_at=auto.trigger_at, court_no=court.no, court_name=court.name)
        self.runtime.jobs.register(AutoTask(
            self.runtime, self.booking, self.tuning, self.fetch_token,
            self.start_vid_pool, venue))
        return {"ok": True}

    async def stop_auto(self, venue: str) -> None:
        await self.runtime.jobs.retire(f"auto:{venue}")
        state = self.runtime.state(venue).auto
        state.phase = "stopped"
        state.msg = "已手动停止"

    def leak_state(self, venue: str) -> dict:
        state = self.runtime.state(venue).leak
        return {
            "running": f"leak:{venue}" in self.runtime.jobs.registered,
            "msg": state.msg, "dates": LeakTask._leak_dates(),
            "paused": LeakTask._paused(self.tuning, datetime.now()),
        }

    async def start_leak(self, venue: str) -> dict:
        gym = self.runtime.venue(venue)
        if not gym.supports_leak:
            return {"ok": False, "msg": f"{gym.label} 不支持检漏模式"}
        if f"leak:{venue}" in self.runtime.jobs.registered:
            return {"ok": True}
        if not gym.courts:
            return {"ok": False, "msg": f"请先配置 {gym.name} 的场地"}
        state = self.runtime.state(venue).leak
        state.msg = "等待检查"
        state.pool = [court.no for court in gym.courts.values()][:10]
        state.cursor = 0
        self.runtime.jobs.register(LeakTask(
            self.runtime, self.booking, self.tuning, self.fetch_token, venue))
        log.info("%s 检漏模式已启动", gym.label)
        return {"ok": True}

    async def stop_leak(self, venue: str) -> None:
        task = self.runtime.jobs.registered.get(f"leak:{venue}")
        if isinstance(task, LeakTask):
            await task.retire()
        else:
            await self.runtime.jobs.retire(f"leak:{venue}")
        self.runtime.state(venue).leak.msg = "已停止"
