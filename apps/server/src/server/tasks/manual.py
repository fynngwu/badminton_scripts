"""手动预约任务；最高优先级，每个任务只提交一次订单。"""
from __future__ import annotations

import asyncio

from server.structures.job import ManualPlan, Task


def manual_task_id(plan: ManualPlan) -> str:
    return (f"manual:{plan.venue}:{plan.court_no}:{plan.date}:"
            f"{plan.start}-{plan.end}")


class ManualTask(Task):
    PRIORITY = 100

    def __init__(self, runtime, booking, plan: ManualPlan):
        super().__init__(manual_task_id(plan), self.PRIORITY)
        self.runtime = runtime
        self.booking = booking
        self.plan = plan
        self.done = False
        self.order = None

    def update_priority(self) -> None:
        if self.done:
            self.priority = 0
            self.runtime.jobs.unregister(self.id)

    def run(self) -> None:
        if self.done:
            return
        if self.order is None:
            plan = self.plan
            order = self.booking.begin_order(
                "manual", plan.venue, plan.court_no, plan.date,
                plan.start, plan.end)
            if order is None:
                result = {"accepted": False, "kind": "warn",
                          "label": "⏳ 已有下单任务",
                          "msg": "已有下单任务正在提交或订单结果未确认，请稍后"}
                self.runtime.jobs.handoff(self.id, result)
                self.done = True
                return
            self.order = order
        label = (f"手动预约 {self.runtime.venue_label(self.plan.venue)} "
                 f"{self.plan.court_name} {self.plan.start}-{self.plan.end}")
        self.runtime.jobs.start_operation(self.id, self._execute(self.order), label)

    async def _execute(self, order) -> dict:
        plan = self.plan
        try:
            kind, msg, outcome = await self.booking.try_order(order)
            self.booking.record_outcome(order, kind, msg, outcome)
            await self.booking.publish_order_result(
                order.venue, order.court_no, order.court_name,
                order.date, kind, msg, outcome)
            result = {"accepted": True, "kind": kind, "msg": msg,
                      "result": outcome}
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            msg = str(exc)
            await self.booking.publish_order_result(
                order.venue, order.court_no, order.court_name,
                order.date, "error", msg)
            result = {"accepted": False, "kind": "error", "msg": msg}
        self.done = True
        return result


