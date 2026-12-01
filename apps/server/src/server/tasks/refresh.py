"""注册式场地刷新任务；每次 run 只启动一个 Operation 执行一个工作单元。"""
from __future__ import annotations

import logging
import random
import time
from datetime import datetime

from server.structures.job import RefreshPlan, Task


log = logging.getLogger("court")


class RefreshTask(Task):
    PRIORITY = 70
    DEFAULT_PROBE_BACKOFF = 0.5

    def __init__(self, runtime, booking, plan: RefreshPlan, tuning=None):
        super().__init__(f"refresh:{plan.venue}",
                         f"刷新 {runtime.venue_label(plan.venue)}", self.PRIORITY)
        self.runtime = runtime
        self.booking = booking
        self.plan = plan
        self.tuning = tuning
        self._probed = False
        self._probe_attempts = 0
        self._next_action = 0.0

    def update_priority(self) -> None:
        self.priority = self.PRIORITY if time.monotonic() >= self._next_action else 0
        self.normal_priority = self.priority

    def run(self) -> None:
        label = f"刷新 {self.runtime.venue_label(self.plan.venue)}"
        coroutine = self._refresh() if self._probed else self._probe()
        self.runtime.jobs.start_operation(self.id, coroutine, label)

    def describe(self) -> dict:
        pool = self.runtime.jobs.state(self.plan.venue).refresh.pool
        progress = "已探测" if self._probed else f"探测 {self._probe_attempts} 次"
        return {"description": f"{self.plan.date} · {len(pool)} 块场地 · {progress}"}

    async def _probe(self) -> dict:
        venue, date = self.plan.venue, self.plan.date
        pool = self.runtime.jobs.state(venue).refresh.pool
        max_tries = max(1, int(self.tuning.probe_max_tries)) if self.tuning is not None else 1
        backoff = max(0.0, float(self.tuning.probe_backoff)) \
            if self.tuning is not None else self.DEFAULT_PROBE_BACKOFF
        self._probe_attempts += 1
        result = await self.booking.probe(venue, date, pool[0])
        if result.get("ok"):
            self._probed = True
            if len(pool) == 1:
                return await self._finish({**result, "total": 1, "refreshed": 1})
        else:
            log.warning("%s 探测 %s 失败 (%d/%d): %s",
                        self.runtime.venue_label(venue), date, self._probe_attempts,
                        max_tries, result.get("error") or result.get("msg", "探测失败"))
            if self._probe_attempts >= max_tries:
                return await self._finish({**result, "total": len(pool), "refreshed": 0})
            self._next_action = time.monotonic() + backoff
        return {**result, "attempt": self._probe_attempts}

    async def _refresh(self) -> dict:
        venue, date = self.plan.venue, self.plan.date
        pool = self.runtime.jobs.state(venue).refresh.pool
        result = await self.booking.refresh_courts(venue, date, pool[1:])
        return await self._finish({**result, "total": result["total"] + 1,
                                   "refreshed": result["refreshed"] + 1})

    async def _finish(self, result: dict) -> dict:
        self.finish()
        result = {**result, "attempt": self._probe_attempts}
        await self.runtime.bus.publish("refresh.done", {
            **result, "venue": self.plan.venue, "date": self.plan.date,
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

    async def stop_refresh(self, venue: str) -> dict:
        self.runtime.jobs.request_stop(f"refresh:{venue}")
        return {"ok": True, "msg": "场地刷新已停止"}
