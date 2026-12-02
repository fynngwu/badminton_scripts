"""WatchTask：按检漏配置周期性查询，一轮是订单核对 + 逐目标日期并发查询选中场地。

    配置在任务启动时冻结：用户修改规则需先停止检漏、保存配置再重新启动。
    scanning 表示本轮查询是否进行中，round 是本轮的实际进度；两者都在 state 上，
    由 Engine 随 jobs 快照发布。
"""
from __future__ import annotations

import logging
import time
from datetime import datetime, timedelta

from server.operations import SKIPPED, Operations
from server.structures.common import ReservationTarget
from server.structures.config import WatchConfig
from server.structures.job import LeakRound
from server.structures.state import Runtime
from server.structures.venue import Court
from server.tasks.task import FINISH_SUCCESS, Task

log = logging.getLogger("court")

QUERY_PRIORITY = 10


class WatchTask(Task):
    """检漏任务：只在检漏模式下注册，每轮到期时参与调度。"""

    def __init__(self, runtime: Runtime, ops: Operations, venue: str,
                 config: WatchConfig):
        super().__init__(f"watch:{venue}", f"{runtime.venue_label(venue)} 检漏模式", ops)
        self.runtime = runtime
        self.venue = venue
        self.config = config
        gym = runtime.venue(venue)
        self.courts: tuple[Court, ...] = tuple(gym.courts[no] for no in config.courts)
        self.state = runtime.state(venue).leak
        self.next_scan_at = time.time()

    def update_priority(self) -> None:
        self.priority = (QUERY_PRIORITY if not self.completed and not self.stop_requested
                         and time.time() >= self.next_scan_at else 0)

    def plan_next_scan(self) -> None:
        self.next_scan_at = time.time() + self.config.interval
        self.state.next_scan_at = self.next_scan_at

    def target_dates(self) -> list[str]:
        """检漏目标日期：最近三天内配置的星期；已有有效预约的日期跳过。

            20 点前看今明两天，20 点后多看一天。
        """
        now = datetime.now()
        booked = self.ops.booked_dates_in(self.venue)
        return [
            date.isoformat()
            for i in range(2 if now.hour >= 20 else 1)
            if (date := now.date() + timedelta(days=i)).weekday() in self.config.weekdays
            and date.isoformat() not in booked
        ]

    def target_slots(self, date: str) -> list[tuple[str, str]]:
        """该日期尚未开始的候选时段；规则与场馆当前 BookingRules 一致。"""
        gym = self.runtime.venue(self.venue)
        now = datetime.now()
        return [(start, end) for start, end in self.config.slots(gym, gym.booking_rules())
                if datetime.fromisoformat(f"{date}T{start}") > now]

    async def _run(self) -> None:
        self.state.round = LeakRound()
        self.state.scanning = True
        try:
            orders = await self.ops.refresh_orders(time.time())
            if orders is SKIPPED or not orders.get("ok"):
                # 查询被去重或失败：本轮没有可用结果，等待下一轮。
                self.state.msg = "订单核对失败：" + (
                    "操作已跳过" if orders is SKIPPED else str(orders.get("msg")))
                self.plan_next_scan()
                return
            for date in self.target_dates():
                slots = self.target_slots(date)
                if not slots:
                    continue
                self.state.round = LeakRound(date=date)
                result = await self.ops.scan_courts(
                    time.time(), self.venue, date, self.courts, slots, self.state.round)
                if result is SKIPPED:
                    self.state.msg = "本轮查询已跳过"
                    self.plan_next_scan()
                    return
                if result["found"] is not None:
                    self.state.scanning = False
                    await self._reserve(result["target"], result["found"])
                    return
            self.state.msg = "本轮未发现可约场地"
            self.plan_next_scan()
        finally:
            self.state.scanning = False

    async def _reserve(self, target: ReservationTarget, found: dict) -> None:
        venue = self.runtime.venue(self.venue)
        self.state.msg = f"发现 {found['date']} {found['name']} {found['start']}-{found['end']}，正在自动预约"
        log.info("%s 检漏发现：%s %s %s-%s", venue.label, found["date"], found["name"],
                 found["start"], found["end"])
        order = await self.ops.reserve(
            time.time(), target, venue=self.venue, date=found["date"], scope="leak")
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
        self.state.msg = f"预约结果（继续检漏）：{order.get('msg', '')}"
        self.plan_next_scan()
