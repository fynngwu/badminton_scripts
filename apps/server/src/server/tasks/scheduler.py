"""Scheduler：50ms 周期调度，非抢占式按优先级依次执行任务。

    一次 run() 开始后自然结束，不会因为其他任务注册、优先级变化或停止请求而中断；
    每次调度只负责挑选下一个要执行的任务。
"""
from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable

from server.tasks.task import FINISH_STOPPED, Task

log = logging.getLogger("court")

# 调度周期：20Hz。
TICK = 0.05


class Scheduler:
    def __init__(self) -> None:
        # 普通 dict：插入顺序即注册顺序，同优先级任务先注册先执行。
        self.tasks: dict[str, Task] = {}
        self.current: Task | None = None
        self.history: dict[str, dict] = {}
        self._tick_task: asyncio.Task | None = None
        # 注册、开始执行与注销时通知 Engine 立即发布一次调度快照。
        self.on_change: Callable[[], None] | None = None

    # ── registration ─────────────────────────────────────────
    def register(self, task: Task, *, replace: bool = True) -> None:
        old = self.tasks.get(task.id)
        if old is not None:
            if old is self.current:
                raise RuntimeError(f"任务正在执行，无法替换: {task.id}")
            if not replace:
                raise RuntimeError(f"任务已注册: {task.id}")
            self._unregister(old)
        # 立即算出优先级：快照里新注册的任务不会显示成 0。
        task.update_priority()
        self.tasks[task.id] = task
        log.info("任务注册: %s", task.id)
        self._changed()

    def stop(self, task_id: str) -> bool:
        """提交停止请求：未开始的任务下一轮直接注销，执行中的任务本次结束后注销。"""
        task = self.tasks.get(task_id)
        if task is None or task.completed:
            return False
        task.stop()
        log.info("任务停止请求: %s", task_id)
        self._changed()
        return True

    def stop_all(self) -> None:
        for task in list(self.tasks.values()):
            self.stop(task.id)

    def registered(self, task_id: str) -> bool:
        return task_id in self.tasks

    def get(self, task_id: str) -> Task | None:
        return self.tasks.get(task_id)

    def highest_priority_task(self) -> Task | None:
        """已到期且未停止的最高优先级任务；同优先级取注册顺序中的第一个。"""
        return max((task for task in self.tasks.values()
                    if task.priority > 0 and not task.stop_requested
                    and not task.completed),
                   key=lambda task: task.priority, default=None)

    # ── snapshot ────────────────────────────────────────────
    def snapshot(self) -> dict:
        """当前注册任务、执行中的任务与历史结果；按优先级降序、同级按注册顺序。"""
        tasks = []
        for task in self.tasks.values():
            # 有任务正在执行时调度协程停在 run() 里，其余任务的优先级只在快照时刷新。
            if task is not self.current:
                task.update_priority()
            if task.stop_requested:
                state = "stopping"
            elif task is self.current:
                state = "executing"
            elif task.priority > 0:
                state = "ready"
            else:
                state = "waiting"
            # run_at：定时任务（如自动退订）的计划执行时刻，前端据此显示计划时间。
            tasks.append({"id": task.id, "name": task.name, "priority": task.priority,
                          "state": state, "run_at": getattr(task, "run_at", None)})
        tasks.sort(key=lambda item: -item["priority"])
        current = self.current
        return {
            "tasks": tasks,
            "holder": None if current is None else {"id": current.id, "name": current.name},
            "history": self.history,
        }

    def _changed(self) -> None:
        """注册、开始执行与注销后立即发布快照，短任务也能出现在面板上。"""
        if self.on_change is not None:
            self.on_change()

    def _record(self, task: Task) -> None:
        """注销后保留任务的结束记录，包括没有业务返回值（被去重）的任务。"""
        self.history[task.id] = {"result": task.result, "error": task.error,
                                 "reason": task.reason}
        while len(self.history) > 50:
            self.history.pop(next(iter(self.history)))

    # ── scheduling ──────────────────────────────────────────
    async def schedule(self) -> None:
        while True:
            await self._remove_finished_tasks()
            for task in self.tasks.values():
                task.update_priority()
            self.current = self.highest_priority_task()
            if self.current is not None:
                self._changed()
                # 非抢占：一次执行自然结束，期间优先级变化只影响下一次选择。
                await self.current.run()
                self.current = None
                await self._remove_finished_tasks()
                self._changed()
            await asyncio.sleep(TICK)

    async def _remove_finished_tasks(self) -> None:
        for task in list(self.tasks.values()):
            if task is not self.current and (task.completed or task.stop_requested):
                await task.cleanup()
                self._unregister(task)

    def _unregister(self, task: Task) -> None:
        if self.tasks.get(task.id) is not task:
            return
        if not task.completed:
            # 尚未执行就被停止或替换的任务也必须结束，等待结果的调用方才不会一直挂着。
            task.finish(reason=FINISH_STOPPED)
        del self.tasks[task.id]
        if self.current is task:
            self.current = None
        self._record(task)
        log.info("任务注销: %s（%s）", task.id, task.error or task.reason)
        self._changed()

    async def start(self) -> None:
        if self._tick_task is None or self._tick_task.done():
            self._tick_task = asyncio.create_task(self.schedule(), name="scheduler")

    async def shutdown(self) -> None:
        """服务关闭：回收调度协程与正在执行的业务协程，注销剩余任务。"""
        if self._tick_task is not None:
            self._tick_task.cancel()
            await asyncio.gather(self._tick_task, return_exceptions=True)
            self._tick_task = None
        self.current = None
        for task in list(self.tasks.values()):
            task.stop()
            await task.cleanup()
            self._unregister(task)
