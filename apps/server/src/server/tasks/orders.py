"""订单刷新与取消任务；HTTP 调用方通过 manager 等待 Operation 结果。"""
from __future__ import annotations

import asyncio
import itertools

from server.structures.job import Task


class OrdersTask(Task):
    PRIORITY = 70

    def __init__(self, runtime, booking, task_id: str, action: str, kwargs: dict):
        super().__init__(task_id, self.PRIORITY)
        self.runtime = runtime
        self.booking = booking
        self.action = action
        self.kwargs = kwargs
        self.done = False
        self.finished = asyncio.Event()

    def update_priority(self) -> None:
        if self.done and self.id in self.runtime.jobs.registered:
            self.priority = 0
            self.runtime.jobs.unregister(self.id)

    def run(self) -> None:
        if self.done:
            return
        label = "刷新订单" if self.action == "refresh" else "取消订单"
        self.runtime.jobs.start_operation(self.id, self._work(), label)

    async def _work(self) -> dict:
        try:
            if self.action == "refresh":
                result = await self.booking.refresh_orders()
            else:
                result = await self.booking.cancel_order(**self.kwargs)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            result = {"ok": False, "msg": str(exc)}
        self.runtime.jobs.handoff(self.id, result)
        self.done = True
        self.finished.set()
        return result


class OrdersTaskManager:
    """提交订单操作并等待结果，供 engine 装配到 HTTP 路由。"""

    def __init__(self, runtime, booking):
        self.runtime = runtime
        self.booking = booking
        self._seq = itertools.count(1)

    async def submit(self, action: str, **kwargs) -> dict:
        suffix = next(self._seq)
        if action == "refresh":
            task_id = f"orders:refresh:{suffix}"
        else:
            task_id = f"orders:{action}:{kwargs.get('order_id', '')}:{suffix}"
        task = OrdersTask(
            self.runtime, self.booking, task_id, action, kwargs)
        self.runtime.jobs.register(task)
        await task.finished.wait()
        return self.runtime.jobs.results.get(task_id, {"ok": False, "msg": "无结果"})
