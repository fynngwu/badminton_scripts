"""Scheduler：50ms 周期调度，全局同一时刻只有一个任务持有执行权。"""
from __future__ import annotations

import asyncio
import logging
import time
from collections import OrderedDict

from server.tasks.task import Task

log = logging.getLogger("court")

# 调度周期：20Hz。
TICK = 0.05


class Scheduler:
    def __init__(self) -> None:
        self.tasks: OrderedDict[str, Task] = OrderedDict()
        # 高优先级任务让出执行权时补充说明，供任务面板展示。
        self.hints: dict[str, str] = {}
        self.current: Task | None = None
        self.worker: asyncio.Task | None = None
        self.history: OrderedDict[str, dict] = OrderedDict()
        self.last_tick_at = 0.0
        self.next_tick_at = 0.0
        self._tick_task: asyncio.Task | None = None

    # ── registration ─────────────────────────────────────────
    def register(self, task: Task, *, replace: bool = True) -> None:
        old = self.tasks.get(task.id)
        if old is not None:
            if not replace:
                raise RuntimeError(f"任务已注册: {task.id}")
            if old is self.current:
                raise RuntimeError(f"任务正在执行，无法替换: {task.id}")
            self.tasks.pop(task.id)
            old.finish()
            log.info("任务注销: %s", task.id)
        self.tasks[task.id] = task
        self._refresh_hint()
        log.info("任务注册: %s", task.id)

    def stop(self, task_id: str) -> bool:
        """提交停止请求；被停止的任务在 worker 安全结束后注销。"""
        task = self.tasks.get(task_id)
        if task is None or task.completed:
            return False
        task.stop()
        self._refresh_hint()
        log.info("任务停止请求: %s", task_id)
        return True

    def stop_all(self) -> None:
        for task in list(self.tasks.values()):
            self.stop(task.id)

    def registered(self, task_id: str) -> bool:
        return task_id in self.tasks

    def get(self, task_id: str) -> Task | None:
        return self.tasks.get(task_id)

    async def wait_idle(self, timeout: float) -> bool:
        """等待所有任务注销；返回是否在期限内全部结束。"""
        deadline = time.monotonic() + timeout
        while self.tasks and time.monotonic() < deadline:
            await asyncio.sleep(0.05)
        return not self.tasks

    # ── snapshot ────────────────────────────────────────────
    def snapshot(self) -> dict:
        """当前注册任务、执行权持有者与历史结果；按优先级降序排列。"""
        tasks = []
        for task in self.tasks.values():
            if self.current is task:
                state = "handoff" if task.should_yield() else "executing"
            elif task.stop_requested:
                state = "stopping"
            elif task.paused:
                state = "paused"
            elif task.priority > 0:
                state = "ready"
            else:
                state = "waiting"
            hint = "" if state in ("executing", "handoff") else self.hints.get(task.id, "")
            tasks.append({"id": task.id, "name": task.name, "priority": task.priority,
                          "state": state, "hint": hint, "description": task.describe()})
        tasks.sort(key=lambda item: (-item["priority"], item["id"]))
        return {
            "tasks": tasks,
            "holder": None if self.current is None else {
                "id": self.current.id, "name": self.current.name},
            "history": self.history,
        }

    def _refresh_hint(self) -> None:
        """登记为更高优先级任务让出执行权而暂停的任务；无竞争时清空。"""
        waiting = self._highest_priority_task()
        if waiting is None:
            self.hints.clear()
            return
        for task in self.tasks.values():
            if task.priority == 0 and not task.paused and not task.stop_requested:
                self.hints.setdefault(task.id, f"等待 {waiting.name} 结束")

    def _record(self, task: Task) -> None:
        """注销后保留任务的最新结果，供任务面板与调度代码之外核对。"""
        if task.result is None and task.error is None:
            return
        self.history[task.id] = {"result": task.result, "error": task.error}
        self.history.move_to_end(task.id)
        while len(self.history) > 50:
            self.history.popitem(last=False)

    # ── scheduling ──────────────────────────────────────────
    async def schedule(self) -> None:
        loop = asyncio.get_running_loop()
        next_tick = loop.time()
        while True:
            next_tick += TICK
            now = loop.time()
            if now > next_tick:
                skipped = int((now - next_tick) / TICK) + 1
                next_tick += skipped * TICK
                log.debug("调度周期跳过 %d 次", skipped)
            await asyncio.sleep(next_tick - now)
            self.last_tick_at = time.time()
            self.next_tick_at = now + TICK
            self._collect_finished_worker()
            for task in list(self.tasks.values()):
                task.update_priority()
            self._remove_finished_tasks()
            target = self._highest_priority_task()
            if target is not self.current:
                # 旧任务先退出；它的 worker 安全结束前新任务不能进入。
                if self.current is not None:
                    self.current.exit()
                if self.worker is not None and not self.worker.done():
                    continue
                self.current = target
                if target is not None:
                    target.enter()
                    log.info("执行权切换 → %s（优先级 %d）", target.id, target.priority)
            if self.worker is not None and not self.worker.done():
                continue
            if self.current is not None:
                self.worker = asyncio.create_task(
                    self.current.run(), name=f"task-{self.current.id}")

    def _collect_finished_worker(self) -> None:
        if self.worker is not None and self.worker.done():
            if not self.worker.cancelled() and self.worker.exception() is not None:
                task = self.current
                exc = self.worker.exception()
                log.error("任务 %s 执行异常: %s", task.id if task else "?",
                          exc, exc_info=(type(exc), exc, exc.__traceback__))
            self.worker = None

    def _highest_priority_task(self) -> Task | None:
        # 相同优先级时保留注册顺序中的第一个。
        candidate = None
        for task in self.tasks.values():
            if task.priority > 0 and (candidate is None or task.priority > candidate.priority):
                candidate = task
        return candidate

    def _remove_finished_tasks(self) -> None:
        for task in list(self.tasks.values()):
            if task.completed or (task.stop_requested and self.worker is None):
                self._unregister(task)

    def _unregister(self, task: Task) -> None:
        if self.tasks.get(task.id) is not task:
            return
        del self.tasks[task.id]
        if self.current is task:
            self.current = None
        self._refresh_hint()
        self._record(task)
        log.info("任务注销: %s（%s）", task.id,
                 task.error or ("完成" if task.completed else "已停止"))

    async def start(self) -> None:
        if self._tick_task is None or self._tick_task.done():
            self._tick_task = asyncio.create_task(self.schedule(), name="scheduler")

    async def stop(self) -> None:
        self.stop_all()
        if self._tick_task is not None:
            self._tick_task.cancel()
            await asyncio.gather(self._tick_task, return_exceptions=True)
            self._tick_task = None
        if self.worker is not None and not self.worker.done():
            self.worker.cancel()
            await asyncio.gather(self.worker, return_exceptions=True)
        self.worker = None
