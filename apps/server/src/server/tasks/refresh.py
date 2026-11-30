"""注册式场地刷新任务；每次 run 只启动一个 Operation 执行一个工作单元。"""
from __future__ import annotations

import asyncio
import random
import time
from datetime import datetime

from server.structures.job import RefreshPlan, Task


class RefreshTask(Task):
    PRIORITY = 70
    DEFAULT_PROBE_BACKOFF = 0.5

    def __init__(self, runtime, booking, plan: RefreshPlan, tuning=None):
        super().__init__(f"refresh:{plan.venue}", self.PRIORITY)
        self.runtime = runtime
        self.booking = booking
        self.plan = plan
        self.tuning = tuning
        self.done = False
        self.result: dict = {}
        self._probed = False
        self._next_action = 0.0

    def update_priority(self) -> None:
        if self.done:
            self.priority = 0
        elif time.monotonic() < self._next_action:
            self.priority = 0
        else:
            self.priority = self.PRIORITY

    def run(self) -> None:
        if self.done or time.monotonic() < self._next_action:
            return
        plan = self.plan
        label = f"刷新 {self.runtime.venue_label(plan.venue)}"
        coroutine = self._probe() if not self._probed else self._refresh()
        if not self.runtime.jobs.start_operation(self.id, coroutine, label):
            return

    async def _probe(self) -> dict:
        try:
            result = await self.booking.probe(
                self.plan.venue, self.plan.date, "")
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            result = {"ok": False, "msg": str(exc)}
        if result.get("ok"):
            self._probed = True
        else:
            backoff = self.DEFAULT_PROBE_BACKOFF
            if self.tuning is not None:
                backoff = max(0.0, float(self.tuning.probe_backoff))
            self._next_action = time.monotonic() + backoff
        self.result = result
        return result

    async def _refresh(self) -> dict:
        try:
            pool = list(self.runtime.jobs.state(self.plan.venue).refresh.pool)
            rest = pool[1:] if pool else []
            result = await self.booking.refresh_courts(
                self.plan.venue, self.plan.date, rest)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            result = {"ok": False, "msg": str(exc)}
        self.result = result
        self.done = True
        await self.runtime.bus.publish("refresh.done", {
            "venue": self.plan.venue, "date": self.plan.date,
            "ts": datetime.now().strftime("%H:%M:%S")})
        return result


class RefreshTaskManager:
    """刷新任务的注册与停止接口；由 engine 装配到 app 路由。"""

    def __init__(self, runtime, booking, tuning=None):
        self.runtime = runtime
        self.booking = booking
        self.tuning = tuning

    def refresh_state(self, venue: str) -> dict:
        task_id = f"refresh:{venue}"
        return {"running": task_id in self.runtime.jobs.registered,
                "date": self.runtime.jobs.state(venue).refresh.date}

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
        state = self.runtime.jobs.state(venue).refresh
        state.date = date
        state.pool = [court.no for court in pool]
        self.runtime.jobs.register(
            RefreshTask(self.runtime, self.booking,
                        RefreshPlan(venue, date), self.tuning))
        return {"ok": True, "total": len(pool)}

    async def stop_refresh(self, venue: str) -> None:
        self.runtime.jobs.request_stop(f"refresh:{venue}")
