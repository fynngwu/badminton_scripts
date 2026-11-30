"""注册式场地刷新任务；每次运行占用一个 Operation 完成整轮刷新。"""
from __future__ import annotations

import asyncio
import random
from datetime import datetime

from server.structures.job import RefreshPlan, Task


class RefreshTask(Task):
    PRIORITY = 70

    def __init__(self, runtime, booking, plan: RefreshPlan):
        super().__init__(f"refresh:{plan.venue}", self.PRIORITY)
        self.runtime = runtime
        self.booking = booking
        self.plan = plan
        self.done = False
        self.result: dict = {}

    def update_priority(self) -> None:
        if self.done:
            self.priority = 0
            self.runtime.jobs.unregister(self.id)

    def run(self) -> None:
        if self.done:
            return
        plan = self.plan
        label = f"刷新 {self.runtime.venue_label(plan.venue)}"
        if not self.runtime.jobs.start_operation(self.id, self._work(), label):
            return

    async def _work(self) -> dict:
        try:
            await self.booking.probe_then_refresh(self.plan.venue, self.plan.date)
            result = {"ok": True}
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            result = {"ok": False, "msg": str(exc)}
        finally:
            await self.runtime.bus.publish("refresh.done", {
                "venue": self.plan.venue, "date": self.plan.date,
                "ts": datetime.now().strftime("%H:%M:%S")})
            self.done = True
        return result


class RefreshTaskManager:
    """刷新任务的注册与停止接口；由 engine 装配到 app 路由。"""

    def __init__(self, runtime, booking):
        self.runtime = runtime
        self.booking = booking

    def refresh_state(self, venue: str) -> dict:
        task_id = f"refresh:{venue}"
        return {"running": task_id in self.runtime.jobs.registered,
                "date": self.runtime.state(venue).refresh.date}

    async def start_refresh(self, venue: str, date: str | None = None) -> dict:
        gym = self.runtime.venue(venue)
        date = date or self.runtime.target_date(venue)
        if not self.runtime.token:
            return {"ok": False, "msg": "未配置 token"}
        task_id = f"refresh:{venue}"
        if task_id in self.runtime.jobs.registered:
            return {"ok": True}
        pool = list(gym.courts.values())
        random.shuffle(pool)
        if not pool:
            return {"ok": False, "msg": f"config.toml 未配置 {gym.name} 的场地"}
        gym.clear_availability(date)
        await self.runtime.bus.publish("refresh.reset", {"venue": venue, "date": date})
        state = self.runtime.state(venue).refresh
        state.date = date
        state.pool = [court.no for court in pool]
        self.runtime.jobs.register(
            RefreshTask(self.runtime, self.booking, RefreshPlan(venue, date)))
        return {"ok": True, "total": len(pool)}

    async def stop_refresh(self, venue: str) -> None:
        await self.runtime.jobs.retire(f"refresh:{venue}")
