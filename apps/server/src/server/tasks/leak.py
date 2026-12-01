"""检漏任务：一轮查询场馆的全部场地，发现空位后在同一 Operation 内下单。"""
from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass
from datetime import datetime, timedelta

from server.booking import apply_refresh
from server.structures.common import ReservationTarget
from server.structures.job import Task
from server.utils.timefmt import format_stamp

log = logging.getLogger("court")


@dataclass
class _Query:
    """一块场地在目标日期的查询结果；live 为落地后的当前场地，配置已变化时为 None。"""

    court_no: str
    result: dict
    live: object


@dataclass
class _Round:
    """整轮的结论：是否下单、是否需要恢复鉴权。"""

    reserved: bool
    auth_fail: dict | None = None


class LeakTask(Task):
    PRIORITY = 10
    QUERY_BUDGET = 4.0

    def __init__(self, runtime, booking, tuning, fetch_token, venue: str):
        super().__init__(f"leak:{venue}")
        self.runtime = runtime
        self.booking = booking
        self.tuning = tuning
        self.fetch_token = fetch_token
        self.venue = venue
        self.state = runtime.jobs.state(venue).leak
        self.tag = runtime.venue_label(venue)
        self._next_check = time.monotonic()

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
            return min(self.QUERY_BUDGET,
                       max(0.0, (pause_start - now).total_seconds() - 0.1))
        return self.QUERY_BUDGET

    def _wait(self) -> None:
        self._next_check = (time.monotonic()
                            + max(0.0, float(self.tuning.leak_interval)))
        self.priority = 0

    def _supported(self) -> bool:
        gym = self.runtime.venues.get(self.venue)
        return gym is not None and gym.supports_leak

    def _dates(self, now: datetime) -> list[str]:
        """本轮要查询的目标日期：已有有效预约的日期跳过。"""
        if not self._supported():
            return []
        booked = self.booking.booked_dates_in(self.venue)
        return [date for date in self._leak_dates(now)
                if date not in booked and self._leak_slot(date, now=now)]

    def update_priority(self) -> None:
        self.priority = 0
        # 场馆被删除或不再支持检漏：结束登记，与停止语义一致。
        if not self._supported():
            self.state.msg = "场馆已不支持检漏，检漏已停止"
            self.finish()
            return
        if self._booked():
            self.state.msg = "预约已确认，检漏已停止"
            self.finish()
            return
        now = datetime.now()
        if self._query_budget(now) < self.QUERY_BUDGET:
            self.state.msg = (f"每日暂停 {self.tuning.leak_pause_start}–"
                              f"{self.tuning.leak_pause_end}")
        elif time.monotonic() >= self._next_check:
            if self._dates(now):
                self.priority = self.PRIORITY
            else:
                self._wait()
                self.state.msg = "等待目标日期"

    def run(self) -> None:
        self.state.scanning = True
        try:
            self.runtime.jobs.start_operation(
                self.id, self._scan_round(), "检漏整轮查询")
        except RuntimeError:
            # 整轮被拒绝启动时 Operation 不可能回收扫描状态，这里直接复位。
            self.state.scanning = False
            raise

    async def _scan_round(self) -> dict:
        """一轮 = 核对订单 + 逐日期并发查询全部场地；发现并完成预约后直接结束本轮。"""
        try:
            self.state.msg = "正在核对有效订单"
            orders = await self.booking.refresh_orders()
            if self.stop_requested:
                return self._stopped()
            if not orders.get("ok"):
                self.state.msg = f"订单核对失败：{orders.get('msg') or '未知错误'}"
                return {"ok": False, "msg": "订单核对失败"}
            for date in self._dates(datetime.now()):
                if self.stop_requested:
                    return self._stopped()
                round_ = await self._scan_date(date)
                if round_.auth_fail is not None:
                    return await self._recover_auth(round_.auth_fail)
                if round_.reserved:
                    # 本轮已经预约（成功则结束任务），不再查询其余日期。
                    return {"ok": True, "kind": "reserved"}
            return {"ok": True, "kind": "idle"}
        finally:
            self._wait()
            self.state.scanning = False

    async def _recover_auth(self, failure: dict) -> dict:
        """整轮只恢复一次鉴权：取得新 Token 后由下一轮重新查询。"""
        self.state.msg = "鉴权失败，正在自动获取 Token"
        token = await self.fetch_token()
        if self.stop_requested:
            return self._stopped()
        if token.get("ok"):
            self.state.msg = "已取得新 Token，下一轮重新查询"
        else:
            self.state.msg = f"Token 恢复失败：{token.get('msg') or '未知错误'}"
        return failure

    async def _scan_date(self, date: str) -> _Round:
        """并发查询目标日期的全部场地，按完成顺序处理，发现空位立即下单。"""
        gym = self.runtime.venues.get(self.venue)
        # 配置热重载可能已经使场馆或场地失效。
        if gym is None or not gym.supports_leak:
            self.state.msg = "场馆已不支持检漏，检漏已停止"
            self.finish()
            return _Round(reserved=False)
        courts = list(gym.courts.values())[:10]
        if not courts:
            self.state.msg = "未配置场地"
            return _Round(reserved=False)
        budget = self._query_budget(datetime.now())
        if budget < self.QUERY_BUDGET:
            return _Round(reserved=False)
        queries = [asyncio.create_task(self._query(court, date, budget))
                   for court in courts]
        self.state.msg = f"正在并发查询 {date} 的 {len(courts)} 块场地"
        try:
            for completed in asyncio.as_completed(queries):
                # 查询异常在 _query 内已转为失败结果；这里只按完成顺序处理。
                query = await completed
                if self.stop_requested:
                    return _Round(reserved=False)
                if not query.result.get("ok"):
                    self.state.msg = (
                        f"查询失败，等待重试：{query.result.get('error', '未知错误')}")
                    log.warning("%s 检漏 %s %s", self.tag, date, self.state.msg)
                    if query.result.get("auth_fail"):
                        return _Round(reserved=False, auth_fail=query.result)
                    continue
                if query.live is None:
                    self.state.msg = "场地配置已变化，查询结果已丢弃"
                    continue
                target = self._target(query.live, date)
                if target is not None:
                    await self._reserve(query.live, date, *target)
                    return _Round(reserved=True)
                self.state.msg = f"已检查 {date} {query.court_no}，正在检查其余场地"
            return _Round(reserved=False)
        finally:
            # Operation 结束前必须取消并回收全部查询子任务。
            for query in queries:
                query.cancel()
            await asyncio.gather(*queries, return_exceptions=True)

    async def _query(self, court, date: str, budget: float) -> _Query:
        result = await self.booking.query_court(
            self.venue, court, date, budget, quiet=True)
        live = apply_refresh(self.runtime, self.venue, court.no, result, date)
        return _Query(court_no=court.no, result=result, live=live)

    def _target(self, live, date: str) -> tuple[str, str] | None:
        block = self.runtime.venue(self.venue).booking_rules().block
        return next(((s, e) for s, e in self._leak_slot(date)
                     if live.available(date, s, e, block)), None)

    def _found(self, live, date: str, start: str, end: str) -> dict:
        found_at = format_stamp()
        self.state.msg = f"发现 {date} {live.name} {start}-{end}，正在自动预约"
        log.info("%s 检漏发现：%s %s %s-%s", self.tag, date, live.name, start, end)
        return {
            "found_at": found_at, "venue": self.venue, "court": live.no,
            "name": live.name, "date": date, "start": start, "end": end,
            "sent_at": "", "returned_at": "", "confirmed_at": "",
            "result": "pending", "elapsed_ms": 0,
        }

    async def _reserve(self, live, date: str, start: str, end: str) -> dict:
        venue = self.runtime.venue(self.venue)
        record = self._found(live, date, start, end)
        target = ReservationTarget(venue.id, live.id, start, end)
        result = await self.booking.reserve_target(
            "leak", self.venue, venue.name, target, date, live.no, live.name,
            should_stop=lambda: self.stop_requested or self._booked())
        if result.get("kind") == "cancelled" or not result.get("sent_at"):
            if not self.stop_requested and not self._booked():
                self.state.msg = result.get("msg", "未发出预约请求")
            return result
        record.update(
            sent_at=result.get("sent_at", ""),
            returned_at=result.get("returned_at", ""),
            result=result.get("kind", "error"), msg=result.get("msg", ""),
            elapsed_ms=int(result.get("elapsed_ms") or 0),
            link_id=result["link_id"], order_id=result.get("order_id", ""),
            confirmed_at=result.get("settled_at", ""))
        self.state.found = record
        await self.runtime.bus.publish("leak.found", record.copy())
        if result.get("ok"):
            self.finish()
            self.state.msg = f"预约成功：{date} {live.name} {start}-{end}，检漏已停止"
            log.info("%s 检漏预约成功：发现 %s | 下单 %s | 返回 %s | 耗时 %dms",
                     self.tag, record["found_at"], record["sent_at"],
                     record["returned_at"], record["elapsed_ms"])
        else:
            suffix = "已停止" if self.stop_requested else "继续检漏"
            self.state.msg = f"预约结果（{suffix}）：{result.get('msg', '')}"
        return {**result, "record": record}

    def _stopped(self) -> dict:
        return {"ok": False, "kind": "cancelled", "msg": "检漏已停止"}

    def _booked(self) -> bool:
        found = self.state.found
        return found is not None and found.get("result") == "ok"

    def on_result(self, result: dict) -> None:
        self.state.scanning = False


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


async def stop_leak(runtime, venue: str) -> dict:
    task = runtime.jobs.registered.get(f"leak:{venue}")
    if task is None or task.completed:
        return {"ok": True, "msg": "检漏已停止"}
    runtime.jobs.request_stop(task.id)
    runtime.jobs.state(venue).leak.msg = "已停止"
    return {"ok": True, "msg": "检漏已停止"}
