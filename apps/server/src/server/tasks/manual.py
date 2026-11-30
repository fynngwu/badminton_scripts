"""手动预约任务；最高优先级，共用公共预约入口。"""
from __future__ import annotations

from server.structures.job import ManualPlan, Task
from server.structures.common import ReservationTarget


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

    def update_priority(self) -> None:
        if self.done:
            self.priority = 0

    def run(self) -> None:
        if self.done:
            return
        plan = self.plan
        label = (f"手动预约 {self.runtime.venue_label(plan.venue)} "
                 f"{plan.court_name} {plan.start}-{plan.end}")
        target = ReservationTarget(
            self.runtime.venue(plan.venue).id,
            self.runtime.venue(plan.venue).court(plan.court_no).id,
            plan.start, plan.end)
        coroutine = self.booking.reserve_target(
            "manual", plan.venue, self.runtime.venue(plan.venue).name,
            target, plan.date, plan.start, plan.end,
            plan.court_no, plan.court_name, link_id=self.id)
        self.runtime.jobs.start_operation(self.id, coroutine, label)

    def on_result(self, result: dict) -> None:
        self.done = True
        self.priority = 0
