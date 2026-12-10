"""事件驱动的非抢占式任务调度。"""
from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

from server.data.models import Result, ResultStatus

log = logging.getLogger("court")


@dataclass
class Task:
    id: str
    name: str
    action: Callable[[], Awaitable[Result]]
    run_at: float
    priority: int = 10
    interval: float | None = None
    details: dict[str, Any] = field(default_factory=dict)
    keep_details: bool = False


@dataclass
class _Execution:
    stop: asyncio.Event
    done: asyncio.Future[Result]


class Scheduler:
    def __init__(self, results: dict[str, Result] | None = None):
        self.tasks: dict[str, Task] = {}
        self.current: Task | None = None
        self.history = results if results is not None else {}
        self.on_change: Callable[[], None] | None = None
        self._executions: dict[str, _Execution] = {}
        self._last_details: dict[str, dict] = {}
        self._wake = asyncio.Event()
        self._worker: asyncio.Task[None] | None = None
        self._due_notice: asyncio.TimerHandle | None = None
        self._closing = False

    async def start(self) -> None:
        if self._worker is None:
            self._closing = False
            self._worker = asyncio.create_task(self._run(), name="scheduler")

    async def shutdown(self) -> None:
        self._closing = True
        for task_id in list(self.tasks):
            self.stop(task_id)
        self.changed()
        if self._worker is not None:
            await self._worker
            self._worker = None

    def add(self, task: Task) -> None:
        if self._closing:
            raise ValueError("调度器正在关闭")
        if task.id in self.tasks:
            raise ValueError(f"任务已注册: {task.id}")
        self._executions[task.id] = _Execution(
            asyncio.Event(), asyncio.get_running_loop().create_future())
        self.tasks[task.id] = task
        self.history.pop(task.id, None)
        self._last_details.pop(task.id, None)
        self.changed()

    def remove(self, task_id: str) -> bool:
        return self.stop(task_id)

    def stop(self, task_id: str, *, result: Result | None = None) -> bool:
        task = self.get(task_id)
        if task is None:
            return False
        self.stop_event(task_id).set()
        if task is not self.current:
            self._finish(task, result or Result(ResultStatus.REJECTED, "任务已停止"))
        self.changed()
        return True

    def get(self, task_id: str) -> Task | None:
        return self.tasks.get(task_id)

    def stop_event(self, task_id: str) -> asyncio.Event:
        return self._executions[task_id].stop

    def details(self, task_id: str) -> dict:
        task = self.get(task_id)
        return task.details if task is not None else self._last_details.get(task_id, {})

    async def wait(self, task_id: str) -> Result:
        execution = self._executions.get(task_id)
        if execution is not None:
            return await asyncio.shield(execution.done)
        return self.history[task_id]

    def changed(self) -> None:
        self._wake.set()
        if self._due_notice is not None:
            self._due_notice.cancel()
            self._due_notice = None
        if self.on_change is not None:
            self.on_change()
            if self.current is not None:
                now = time.time()
                deadline = min((task.run_at for task in self.tasks.values()
                                if task is not self.current and task.run_at > now), default=None)
                if deadline is not None:
                    self._due_notice = asyncio.get_running_loop().call_later(
                        deadline - now, self.changed)

    def snapshot(self) -> dict:
        now = time.time()
        rows = []
        for task in self.tasks.values():
            if self.stop_event(task.id).is_set():
                state, priority = "stopping", 0
            elif task is self.current:
                state, priority = "executing", task.priority
            elif task.run_at <= now:
                state, priority = "ready", task.priority
            else:
                state, priority = "waiting", 0
            rows.append({"id": task.id, "name": task.name, "priority": priority,
                         "state": state, "run_at": task.run_at})
        rows.sort(key=lambda row: -row["priority"])
        current = self.current
        return {"tasks": rows, "holder": {"id": current.id, "name": current.name}
                if current else None, "history": self.history.copy()}

    async def _run(self) -> None:
        while not self._closing:
            self._wake.clear()
            now = time.time()
            task = max((task for task in self.tasks.values() if task.run_at <= now),
                       key=lambda task: task.priority, default=None)
            if task is None:
                deadline = min((task.run_at for task in self.tasks.values()), default=None)
                try:
                    async with asyncio.timeout(None if deadline is None else deadline - now):
                        await self._wake.wait()
                except TimeoutError:
                    pass
                continue

            self.current = task
            self.changed()
            try:
                result = await task.action()
            except Exception:
                log.exception("任务 %s 执行失败", task.name)
                result = Result(ResultStatus.REJECTED, "任务执行失败，请查看服务日志")
            self.current = None
            if task.interval is None or self.stop_event(task.id).is_set():
                self._finish(task, result)
            else:
                self._record(task.id, result)
                task.run_at = time.time() + task.interval
            self.changed()

    def _finish(self, task: Task, result: Result) -> None:
        if self.tasks.get(task.id) is not task:
            return
        del self.tasks[task.id]
        if task.keep_details:
            self._last_details[task.id] = task.details
        self._record(task.id, result)
        self._executions.pop(task.id).done.set_result(result)

    def _record(self, task_id: str, result: Result) -> None:
        self.history.pop(task_id, None)
        self.history[task_id] = result
        if len(self.history) > 50:
            self.history.pop(next(iter(self.history)))
