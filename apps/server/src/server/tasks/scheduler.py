"""Scheduler：50ms 周期调度，全局同一时刻只有一个任务持有执行权。"""
from __future__ import annotations

import asyncio
import logging
import time
from collections import OrderedDict
from collections.abc import Callable

from server.tasks.task import FINISH_STOPPED, Task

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
        # worker 实际执行的任务；交接期间可能与 current 不同。
        self.worker_owner: Task | None = None
        self.history: OrderedDict[str, dict] = OrderedDict()
        self.last_tick_at = 0.0
        self.next_tick_at = 0.0
        self._tick_task: asyncio.Task | None = None
        # 注册、执行权切换与注销时通知 Engine 立即发布最新快照。
        self.on_change: Callable[[], None] | None = None

    # ── registration ─────────────────────────────────────────
    def register(self, task: Task, *, replace: bool = True) -> None:
        old = self.tasks.get(task.id)
        if old is not None:
            if not replace:
                raise RuntimeError(f"任务已注册: {task.id}")
            if old is self.current:
                raise RuntimeError(f"任务正在执行，无法替换: {task.id}")
            self._unregister(old)
        self.tasks[task.id] = task
        self._refresh_hint()
        log.info("任务注册: %s", task.id)
        self._changed()

    def stop(self, task_id: str) -> bool:
        """提交停止请求；被停止的任务在 worker 安全结束后注销。"""
        task = self.tasks.get(task_id)
        if task is None or task.completed:
            return False
        task.stop()
        self._refresh_hint()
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

    async def wait_idle(self, timeout: float) -> bool:
        """等待所有任务注销；返回是否在期限内全部结束。"""
        deadline = time.monotonic() + timeout
        while self.tasks and time.monotonic() < deadline:
            await asyncio.sleep(0.05)
        return not self.tasks

    # ── snapshot ────────────────────────────────────────────
    def snapshot(self) -> dict:
        """当前注册任务、执行权持有者与历史结果；按优先级降序、同级按注册顺序。"""
        tasks = []
        highest = self._highest_priority_task()
        for task in self.tasks.values():
            if task.stop_requested:
                # 已提交停止请求：无论是否仍持有执行权都显示停止中。
                state = "stopping"
            elif self.current is task:
                state = "handoff" if task.paused else "executing"
            elif task.priority > 0:
                # 为更高优先级任务让出执行权的任务才是暂停；从未进入过的任务属于排队。
                paused = (task.paused and task.entered and highest is not None
                          and highest.priority > task.priority)
                state = "paused" if paused else "ready"
            else:
                state = "waiting"
            hint = "" if state in ("executing", "handoff") else self.hints.get(task.id, "")
            tasks.append({"id": task.id, "name": task.name, "priority": task.priority,
                          "state": state, "hint": hint, "description": task.describe()})
        # OrderedDict 的插入顺序即注册顺序；稳定排序保留同优先级任务的排队顺序。
        tasks.sort(key=lambda item: -item["priority"])
        return {
            "tasks": tasks,
            "holder": None if self.current is None else {
                "id": self.current.id, "name": self.current.name},
            "history": self.history,
        }

    def _changed(self) -> None:
        """任务注册、执行权切换与注销后立即发布快照，短任务也能出现在面板上。"""
        if self.on_change is not None:
            self.on_change()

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
        """注销后保留任务的结束记录，包括没有业务返回值（被去重）的任务。"""
        self.history[task.id] = {"result": task.result, "error": task.error,
                                 "reason": task.reason}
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
                if self.current is not None and not self.current.paused:
                    self.current.exit()
                    self._changed()
                if self.worker is not None and not self.worker.done():
                    continue
                self.current = target
                if target is not None:
                    target.enter()
                    log.info("执行权切换 → %s（优先级 %d）", target.id, target.priority)
                self._changed()
            elif target is not None and target.paused and not target.stop_requested:
                # 交接未完成时执行权又回到已退出的任务：重新进入，避免永久暂停。
                target.enter()
                self._changed()
            if self.worker is not None and not self.worker.done():
                continue
            if self.current is not None:
                self.worker = asyncio.create_task(
                    self.current.run(), name=f"task-{self.current.id}")
                self.worker_owner = self.current

    def _collect_finished_worker(self) -> None:
        if self.worker is not None and self.worker.done():
            if not self.worker.cancelled() and self.worker.exception() is not None:
                task = self.worker_owner
                exc = self.worker.exception()
                log.error("任务 %s 执行异常: %s", task.id if task else "?",
                          exc, exc_info=(type(exc), exc, exc.__traceback__))
            self.worker = None
            self.worker_owner = None

    def _highest_priority_task(self) -> Task | None:
        # 相同优先级时保留注册顺序中的第一个。
        candidate = None
        for task in self.tasks.values():
            if task.priority > 0 and (candidate is None or task.priority > candidate.priority):
                candidate = task
        return candidate

    def _remove_finished_tasks(self) -> None:
        for task in list(self.tasks.values()):
            finished = task.completed or task.stop_requested
            if finished and not self._worker_running(task):
                self._unregister(task)

    def _worker_running(self, task: Task) -> bool:
        """worker 是否仍在执行该任务；交接期间 worker 可能属于旧任务。"""
        return (self.worker is not None and not self.worker.done()
                and self.worker_owner is task)

    def _unregister(self, task: Task) -> None:
        if self.tasks.get(task.id) is not task:
            return
        if not task.completed:
            # 未执行或执行中被停止、被替换、服务关闭的任务也必须结束，
            # 等待结果的调用方才不会一直挂着。
            task.finish(reason=FINISH_STOPPED)
        del self.tasks[task.id]
        if self.current is task:
            self.current = None
        self._refresh_hint()
        self._record(task)
        log.info("任务注销: %s（%s）", task.id, task.error or task.reason)
        self._changed()

    async def start(self) -> None:
        if self._tick_task is None or self._tick_task.done():
            self._tick_task = asyncio.create_task(self.schedule(), name="scheduler")

    async def shutdown(self) -> None:
        self.stop_all()
        if self._tick_task is not None:
            self._tick_task.cancel()
            await asyncio.gather(self._tick_task, return_exceptions=True)
            self._tick_task = None
        if self.worker is not None and not self.worker.done():
            self.worker.cancel()
            await asyncio.gather(self.worker, return_exceptions=True)
        self.worker = None
        self.worker_owner = None
        # 关闭后不再有调度周期：注销剩余任务，保证等待结果的调用方能结束。
        for task in list(self.tasks.values()):
            self._unregister(task)
