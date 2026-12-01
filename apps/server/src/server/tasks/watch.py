"""WatchTask：持续检漏，一轮是订单核对 + 逐目标日期并发查询全部场地。"""
from __future__ import annotations

import logging
import time
from datetime import datetime, timedelta

from server.operations import Operations, SKIPPED, leak_slots
from server.structures.common import ReservationTarget
from server.structures.job import LeakRound
from server.structures.state import Runtime
from server.tasks.task import FINISH_SUCCESS, Task

log = logging.getLogger("court")

QUERY_PRIORITY = 10
# 两轮查询之间的最短间隔。
SCAN_INTERVAL = 10.0


def leak_dates(now: datetime | None = None) -> list[str]:
    """检漏目标日期：最近三天内的周二与周四；20 点后多看一天。"""
    now = now or datetime.now()
    days = 2 if now.hour >= 20 else 1
    return [date.isoformat() for i in range(days + 1)
            if (date := now.date() + timedelta(days=i)).weekday() in (1, 3)]


class WatchTask(Task):
    """检漏任务：只在检漏模式下注册，自动任务取得执行权时暂停。"""

    def __init__(self, runtime: Runtime, ops: Operations, venue: str):
        super().__init__(f"watch:{venue}", f"{runtime.venue_label(venue)} 检漏模式", ops)
        self.runtime = runtime
        self.venue = venue
        self.state = runtime.state(venue).leak
        self.next_scan_at = time.time()

    def update_priority(self) -> None:
        if self.completed or self.stop_requested:
            self.priority = 0
        elif self.scan_due():
            self.priority = QUERY_PRIORITY
        else:
            self.priority = 0

    def scan_due(self) -> bool:
        return time.time() >= self.next_scan_at

    def plan_next_scan(self) -> None:
        self.next_scan_at = time.time() + SCAN_INTERVAL
        self.state.msg = f"等待下一轮（{SCAN_INTERVAL:.0f}s）"

    def target_dates(self) -> list[str]:
        """本轮要查询的目标日期：已有有效预约的日期跳过。"""
        gym = self.runtime.venues.get(self.venue)
        if gym is None or not gym.supports_leak:
            return []
        booked = self.ops.booked_dates_in(self.venue)
        now = datetime.now()
        return [date for date in leak_dates(now)
                if date not in booked and leak_slots(date)]

    def already_booked(self) -> bool:
        found = self.state.found
        return found is not None and found.get("result") == "ok"

    async def _run(self) -> None:
        self.state.scanning = True
        try:
            orders = await self.ops.refresh_orders(time.time())
            if self.should_yield():
                return
            if orders is SKIPPED:
                # 同一操作在本次查询中被去重（例如刚执行过）：下一轮再查。
                if not self.stop_requested:
                    self.plan_next_scan()
                return
            if not orders.get("ok"):
                self.state.msg = f"订单核对失败：{orders.get('msg') or '未知错误'}"
                self.plan_next_scan()
                return
            if self.already_booked():
                self.state.msg = "预约已确认，检漏已停止"
                self.finish(reason=FINISH_SUCCESS)
                return
            dates = self.target_dates()
            if not dates:
                self.state.msg = "等待目标日期"
                self.plan_next_scan()
                return
            for date in dates:
                if self.should_yield():
                    return
                self.state.round = LeakRound(date=date)
                result = await self.ops.scan_courts(
                    time.time(), self.venue, date, yield_event=self.yield_event)
                if result is SKIPPED:
                    # 操作已跳过（同一扫描已执行过）：正常进入下一轮等待。
                    if not self.stop_requested:
                        self.plan_next_scan()
                    return
                if result["progress"] is not None:
                    self.state.round = LeakRound(date=date, **result["progress"])
                if self.should_yield():
                    return
                if result["found"] is not None:
                    await self._reserve(result["target"], result["found"])
                    return
            self.plan_next_scan()
        finally:
            self.state.scanning = False

    async def _reserve(self, target: ReservationTarget, found: dict) -> None:
        venue = self.runtime.venue(self.venue)
        self.state.msg = f"发现 {found['date']} {found['name']} {found['start']}-{found['end']}，正在自动预约"
        log.info("%s 检漏发现：%s %s %s-%s", venue.label, found["date"], found["name"],
                 found["start"], found["end"])
        order = await self.ops.reserve(
            time.time(),
            target,
            venue=self.venue,
            date=found["date"],
            scope="leak",
            should_stop=self.should_yield
        )
        if order is SKIPPED:
            # 操作已跳过（同一预约已执行过）：下一轮重新查询。
            if not self.stop_requested:
                self.plan_next_scan()
            return
        if (self.stop_requested or self.paused) and order.get("kind") == "cancelled":
            # 停止或被更高优先级任务抢占：本次未发出请求，恢复后再查询。
            return
        record = {**found, "sent_at": order.get("sent_at", ""),
                  "returned_at": order.get("returned_at", ""),
                  "confirmed_at": order.get("settled_at", ""),
                  "result": order.get("kind", "error"), "msg": order.get("msg", ""),
                  "elapsed_ms": int(order.get("elapsed_ms") or 0),
                  "link_id": order.get("link_id", ""),
                  "order_id": order.get("order_id", "")}
        self.state.found = record
        await self.runtime.bus.publish("leak.found", record.copy())
        if order.get("ok"):
            self.state.msg = f"预约成功：{found['date']} {found['name']} {found['start']}-{found['end']}"
            log.info("%s 检漏预约成功：发现 %s | 下单 %s | 返回 %s | 耗时 %dms",
                     venue.label, record["found_at"], record["sent_at"],
                     record["returned_at"], record["elapsed_ms"])
            self.finish(order, reason=FINISH_SUCCESS)
            return
        if self.stop_requested:
            return
        self.state.msg = f"预约结果（继续检漏）：{order.get('msg', '')}"
        self.plan_next_scan()

    def describe(self) -> str:
        progress = self.state.round
        if progress.total:
            return (f"{progress.date} 并发查询 {progress.done}/{progress.total}"
                    f"（失败 {progress.failed}）")
        return (f"间隔 {SCAN_INTERVAL:.0f}s · 目标日期 {'、'.join(leak_dates()) or '无'}"
                f" · {self.state.msg}")
