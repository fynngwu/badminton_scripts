"""订单刷新与取消任务；HTTP 调用方等待调度器完成 Operation 后的结果。"""
from __future__ import annotations

import asyncio
import itertools

from server.structures.job import Task


class OrdersTask(Task):
    PRIORITY = 70

    def __init__(self, runtime, booking, task_id: str, action: str, kwargs: dict):
        name = "刷新订单" if action == "refresh" else "取消订单"
        super().__init__(task_id, name, self.PRIORITY)
        self.runtime = runtime
        self.booking = booking
        self.action = action
        self.kwargs = kwargs
        self.result = asyncio.get_running_loop().create_future()

    def run(self) -> None:
        self.runtime.jobs.start_operation(self.id, self._work(), self.name)

    def describe(self) -> dict:
        if self.action == "refresh":
            return {"description": "查询服务端订单列表"}
        return {"description": f"取消订单 {self.kwargs.get('order_id', '')}"}

    async def _work(self) -> dict:
        if self.action == "refresh":
            return await self.booking.refresh_orders()
        return await self.booking.cancel_order(**self.kwargs)

    def on_result(self, result: dict) -> None:
        self.finish()
        if not self.result.done():
            self.result.set_result(result)

    def on_stop(self) -> None:
        self.on_result({"ok": False, "kind": "cancelled", "msg": "订单任务已停止"})


class OrdersTaskManager:
    def __init__(self, runtime, booking):
        self.runtime = runtime
        self.booking = booking
        self._seq = itertools.count(1)

    async def submit(self, action: str, **kwargs) -> dict:
        if not self.runtime.venues:
            return {"ok": False, "msg": "尚未生成配置：请先自动获取 Token", "kind": "setup",
                    "orders": []}
        suffix = next(self._seq)
        if action == "refresh":
            task_id = f"orders:refresh:{suffix}"
        else:
            task_id = f"orders:{action}:{kwargs.get('order_id', '')}:{suffix}"
        task = OrdersTask(self.runtime, self.booking, task_id, action, kwargs)
        self.runtime.jobs.register(task)
        return await task.result
