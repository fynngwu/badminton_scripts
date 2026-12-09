"""WatchTask：按检漏配置周期性查询，一轮是逐目标日期并发查询选中场地。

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
        self.state = runtime.state(venue).leak
        self.next_scan_at = time.time()
        self._failed_rounds = 0

    def update_priority(self) -> None:
        self.priority = (QUERY_PRIORITY if not self.completed and not self.stop_requested
                         and time.time() >= self.next_scan_at else 0)

    def plan_next_scan(self) -> None:
        self.next_scan_at = time.time() + self.config.interval
        self.state.next_scan_at = self.next_scan_at

    def target_dates(self) -> list[str]:
        now = datetime.now()
        booked = self.ops.booked_dates_in(self.venue)
        offsets = (1, 2) if now.hour >= 20 else (0, 1)
        return [
            date.isoformat()
            for i in offsets
            if (date := now.date() + timedelta(days=i)).weekday() in self.config.weekdays
            and date.isoformat() not in booked
        ]

    def target_slots(self, date: str) -> list[tuple[str, str]]:
        """该日期尚未开始的候选时段；规则与场馆当前 BookingRules 一致。"""
        gym = self.runtime.venue(self.venue)
        now = datetime.now()
        return [(start, end) for start, end in self.config.slots(gym)
                if datetime.fromisoformat(f"{date}T{start}") > now]

    def _record_round(self, error: str = "") -> None:
        if error:
            self._failed_rounds += 1
            if self._failed_rounds == 3:
                log.warning("%s 检漏连续3轮异常：%s", self.runtime.venue_label(self.venue), error)
        else:
            if self._failed_rounds >= 3:
                log.info("%s 检漏已恢复正常", self.runtime.venue_label(self.venue))
            self._failed_rounds = 0

    async def _run(self) -> None:
        self.state.round = LeakRound()
        self.state.scanning = True
        try:
            if self.ops.orders_error:
                # 订单列表未知时先查一次：当天已有预约就不必检漏当天。
                orders = await self.ops.refresh_orders(time.time(), quiet=True)
                if orders is SKIPPED or not orders.get("ok"):
                    self.state.msg = "订单查询失败，本轮跳过" + (
                        "" if orders is SKIPPED else f"：{orders.get('msg')}")
                    if orders is not SKIPPED:
                        self._record_round(self.state.msg)
                    return
            failed = 0
            gym = self.runtime.venue(self.venue)
            courts = tuple(gym.courts[no] for no in self.config.courts if no in gym.courts)
            for date in self.target_dates():
                slots = self.target_slots(date)
                if not slots:
                    continue
                self.state.round = LeakRound(date=date)
                result = await self.ops.scan_courts(
                    time.time(), self.venue, date, courts, slots, self.state.round)
                if result is SKIPPED:
                    self.state.msg = "本轮查询已跳过"
                    return
                failed += self.state.round.failed
                if result["found"] is not None:
                    self._record_round()
                    self.state.scanning = False
                    await self._reserve(result["target"], result["found"])
                    return
            self.state.msg = (f"本轮有 {failed} 个场地查询失败" if failed
                              else "本轮未发现可约场地")
            self._record_round(self.state.msg if failed else "")
        except Exception as exc:
            # 单轮异常只结束本轮：下一轮继续检漏，不因一次网络故障退出任务。
            self.state.msg = f"本轮异常：{exc}"
            self._record_round(self.state.msg)
            log.warning("%s 检漏本轮异常：%s",
                        self.runtime.venue_label(self.venue), exc)
        finally:
            self.state.scanning = False
            if not self.completed:
                self.plan_next_scan()

    async def _reserve(self, target: ReservationTarget, found: dict) -> None:
        venue = self.runtime.venue(self.venue)
        self.state.msg = f"发现 {found['date']} {found['name']} {found['start']}-{found['end']}，正在自动预约"
        log.info("%s 检漏发现：%s %s %s-%s", venue.label, found["date"], found["name"],
                 found["start"], found["end"])
        order = await self.ops.reserve(
            time.time(), target, venue=self.venue, date=found["date"], scope="leak")
        record = {**found, "sent_at": order.get("sent_at", ""),
                  "returned_at": order.get("returned_at", ""),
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
