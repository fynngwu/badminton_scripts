"""50ms 固定周期调度器：任务注册、优先级选择、全局 Operation 唯一回收者。"""
from __future__ import annotations

import asyncio
import logging
from collections import OrderedDict
from dataclasses import dataclass, field

from server.structures.job import Operation, Task, VenueState


log = logging.getLogger("court")


class Jobs:
    TICK = 0.05
    PRIORITY_LOG_CHANGE = 5

    def __init__(self) -> None:
        self.registered: OrderedDict[str, Task] = OrderedDict()
        self.selected: str | None = None
        self.results: dict[str, dict] = {}
        self.links: dict[str, dict] = {}
        self.operation = Operation()
        self.vid_running = False
        self._states: dict[str, VenueState] = {}
        self._last_priority: dict[str, int] = {}
        self._tick_task: asyncio.Task | None = None

    # ── venue task state ─────────────────────────────────────
    def state(self, venue: str) -> VenueState:
        return self._states.setdefault(venue, VenueState())

    def venue_states(self) -> dict[str, VenueState]:
        return self._states

    # ── registration ─────────────────────────────────────────
    def register(self, task: Task, *, replace: bool = True) -> None:
        old = self.registered.get(task.id)
        if old is not None:
            if not replace:
                raise RuntimeError(f"任务已注册: {task.id}")
            if self.operation.owner == task.id:
                raise RuntimeError(f"Operation 仍属于该任务: {task.id}")
            self.unregister(task.id)
        self.registered[task.id] = task
        self._last_priority[task.id] = task.priority
        log.info("任务注册: %s", task.id)

    def unregister(self, task_id: str) -> None:
        if task_id not in self.registered:
            return
        del self.registered[task_id]
        self._last_priority.pop(task_id, None)
        if self.selected == task_id:
            self.selected = None
        log.info("任务注销: %s", task_id)

    def request_stop(self, task_id: str) -> None:
        """提交停止请求；停止中的任务优先级置 0，不再获得执行机会。"""
        task = self.registered.get(task_id)
        if task is None:
            return
        task.stop_requested = True
        task.priority = 0
        log.info("任务停止请求: %s", task_id)

    def start_operation(self, owner: str, coroutine, label: str = "") -> bool:
        if self.operation.occupied:
            return False
        worker = asyncio.create_task(coroutine)
        self.operation.owner = owner
        self.operation.label = label
        self.operation.worker = worker
        log.info("Operation 开始: %s | %s", owner, label)
        return True

    async def _collect_operation(self) -> None:
        """调度器独占的 Operation 回收点：收集结果 → 交接 → 清理 → 注销。"""
        operation = self.operation
        if operation.owner is None or operation.worker is None:
            return
        if not operation.worker.done():
            return
        owner = operation.owner
        try:
            result = operation.worker.result()
        except asyncio.CancelledError:
            result = {"ok": False, "msg": "Operation 已取消"}
        except Exception as exc:
            log.error("Operation %s 异常: %s", owner, exc,
                      exc_info=(type(exc), exc, exc.__traceback__))
            result = {"ok": False, "msg": str(exc)}
        # 交接完成前保持占用（owner 仍属于原任务）
        self.results[owner] = result
        link_id = result.get("link_id") if isinstance(result, dict) else None
        if link_id:
            self.links[link_id] = result
        task = self.registered.get(owner)
        if task is not None:
            try:
                task.on_result(result)
            except Exception as exc:
                log.error("任务 %s 交接结果异常: %s", owner, exc,
                          exc_info=(type(exc), exc, exc.__traceback__))
        operation.owner = None
        operation.label = ""
        operation.worker = None
        log.info("Operation 完成: %s", owner)
        if task is not None and task.stop_requested:
            self.unregister(owner)
        if self.selected == owner:
            self.selected = None

    async def schedule(self) -> None:
        loop = asyncio.get_running_loop()
        next_tick = loop.time()
        while True:
            next_tick += self.TICK
            now = loop.time()
            if now > next_tick:
                skipped = int((now - next_tick) / self.TICK) + 1
                next_tick += skipped * self.TICK
                log.debug("调度周期跳过 %d 次", skipped)
            await asyncio.sleep(next_tick - now)

            for task_id, task in list(self.registered.items()):
                if task.stop_requested:
                    task.priority = 0
                    continue
                try:
                    task.update_priority()
                except Exception as exc:
                    log.error("任务 %s 更新优先级异常: %s", task_id, exc,
                              exc_info=(type(exc), exc, exc.__traceback__))
                    task.stop_requested = True
                    task.priority = 0
                else:
                    if abs(task.priority - self._last_priority.get(task_id, 0)) \
                            >= self.PRIORITY_LOG_CHANGE:
                        log.debug("任务 %s 优先级 %d → %d", task_id,
                                  self._last_priority.get(task_id, 0), task.priority)
                    self._last_priority[task_id] = task.priority

            await self._collect_operation()
            for task_id, task in list(self.registered.items()):
                if task.stop_requested and not (
                        self.operation.owner == task_id
                        and self.operation.worker is not None):
                    self.unregister(task_id)
            if self.operation.occupied:
                continue

            selected = max(
                (task for task in self.registered.values()
                 if task.priority > 0 and not task.stop_requested),
                key=lambda task: task.priority, default=None)
            if selected is None:
                if self.selected is not None:
                    self.selected = None
                continue
            if self.selected != selected.id:
                log.info("执行权切换: %s → %s", self.selected, selected.id)
                self.selected = selected.id
            try:
                selected.run()
            except Exception as exc:
                log.error("任务 %s run 异常: %s", selected.id, exc,
                          exc_info=(type(exc), exc, exc.__traceback__))
                self.unregister(selected.id)

    async def start(self) -> None:
        if self._tick_task is None or self._tick_task.done():
            self._tick_task = asyncio.create_task(self.schedule(), name="scheduler")

    async def stop(self) -> None:
        if self._tick_task is not None:
            self._tick_task.cancel()
            await asyncio.gather(self._tick_task, return_exceptions=True)
            self._tick_task = None
