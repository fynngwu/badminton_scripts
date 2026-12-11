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
MANUAL_PRIORITY = 100
CRITICAL_PRIORITY = 50
WATCH_PRIORITY = 10


@dataclass
class Task:
    id: str
    name: str
    action: Callable[[], Awaitable[Result | None]]
    run_at: float
    priority: int = 0
    interval: float | None = None
    details: dict[str, Any] = field(default_factory=dict)
    keep_details: bool = False
    priority_at: float | None = None
    on_finish: Callable[[], None] | None = None

    stop: asyncio.Event = field(default_factory=asyncio.Event, init=False)
    done: asyncio.Future[Result] = field(init=False)


class Scheduler:
    def __init__(self):
        self.tasks: dict[str, Task] = {}
        self.current: Task | None = None
        self.history: dict[str, Result] = {}
        self.on_change: Callable[[], None] | None = None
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
        task.done = asyncio.get_running_loop().create_future()
        self.tasks[task.id] = task
        log.info("任务注册: %s", task.id)
        self.history.pop(task.id, None)
        self._last_details.pop(task.id, None)
        self.changed()

    def stop(self, task_id: str) -> bool:
        task = self.get(task_id)
        if task is None:
            return False
        task.stop.set()
        if task is not self.current:
            self._finish(task, Result(ResultStatus.REJECTED, "任务已停止"))
        self.changed()
        return True

    def get(self, task_id: str) -> Task | None:
        return self.tasks.get(task_id)

    def stop_event(self, task_id: str) -> asyncio.Event:
        return self.tasks[task_id].stop

    def details(self, task_id: str) -> dict:
        task = self.get(task_id)
        return task.details if task is not None else self._last_details.get(task_id, {})

    async def wait(self, task_id: str) -> Result:
        task = self.get(task_id)
        return await asyncio.shield(task.done) if task else self.history[task_id]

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
        floor = self._priority_floor(now)
        rows = []
        for task in self.tasks.values():
            if task.stop.is_set():
                state, priority = "stopping", 0
            elif task is self.current:
                state, priority = "executing", task.priority
            elif task.run_at <= now and task.priority >= floor:
                state, priority = "ready", task.priority
            else:
                state = "waiting"
                priority = task.priority if task.priority_at is not None and task.priority_at <= now else 0
            rows.append({"id": task.id, "name": task.name, "priority": priority,
                         "state": state, "run_at": task.run_at})
        rows.sort(key=lambda row: -row["priority"])
        current = self.current
        return {"tasks": rows, "holder": {"id": current.id, "name": current.name}
                if current else None}

    def _priority_floor(self, now: float) -> int:
        return CRITICAL_PRIORITY if any(
            task.priority_at is not None and task.priority_at <= now for task in self.tasks.values()
        ) else 0

    async def _run(self) -> None:
        while not self._closing:
            self._wake.clear()
            now = time.time()
            floor = self._priority_floor(now)
            eligible = [task for task in self.tasks.values() if task.priority >= floor]
            task = max((task for task in eligible if task.run_at <= now),
                       key=lambda task: task.priority, default=None)
            if task is None:
                deadline = min((task.run_at for task in eligible), default=None)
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
            if task.stop.is_set():
                self._finish(task, result or Result(ResultStatus.REJECTED, "任务已停止"))
            elif result is not None:
                if task.interval is None:
                    self._finish(task, result)
                else:
                    self._record(task.id, result)
                    task.run_at = time.time() + task.interval
            self.changed()

    def _finish(self, task: Task, result: Result) -> None:
        del self.tasks[task.id]
        reason = "任务已停止" if task.stop.is_set() else result.message or result.status.value
        log.info("任务注销: %s（%s）", task.id, reason)
        if task.on_finish is not None:
            task.on_finish()
        if task.keep_details:
            self._last_details[task.id] = task.details
        self._record(task.id, result)
        task.done.set_result(result)

    def _record(self, task_id: str, result: Result) -> None:
        self.history.pop(task_id, None)
        self.history[task_id] = result
        if len(self.history) > 50:
            self.history.pop(next(iter(self.history)))
