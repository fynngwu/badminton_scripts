"""手动预约任务；共用公共预约入口。"""
from __future__ import annotations

from server.structures.job import ManualPlan, Task


def manual_task_id(plan: ManualPlan) -> str:
    return (f"manual:{plan.venue}:{plan.court_no}:{plan.date}:"
            f"{plan.target.start}-{plan.target.end}")


class ManualTask(Task):
    PRIORITY = 100

    def __init__(self, runtime, booking, plan: ManualPlan):
        super().__init__(manual_task_id(plan), self.PRIORITY)
        self.runtime = runtime
        self.booking = booking
        self.plan = plan

    def run(self) -> None:
        plan = self.plan
        target = plan.target
        label = (f"手动预约 {plan.venue_name} "
                 f"{plan.court_name} {target.start}-{target.end}")
        coroutine = self.booking.reserve_target(
            "manual", plan.venue, plan.venue_name,
            target, plan.date, plan.court_no, plan.court_name,
            should_stop=lambda: self.stop_requested)
        self.runtime.jobs.start_operation(self.id, coroutine, label)

    def on_result(self, result: dict) -> None:
        self.finish()
