"""任务注册、调度运行态与全局唯一 Operation。"""
from __future__ import annotations

import asyncio
import logging
import time
from collections import OrderedDict
from dataclasses import dataclass, field
from datetime import datetime

from server.structures.common import ReservationTarget


log = logging.getLogger("court")


@dataclass(frozen=True)
class AutoPlan:
    """本次自动任务启动时的完整参数快照。"""

    venue: str
    venue_name: str
    target: ReservationTarget
    date: str
    trigger_at: str
    court_no: str
    court_name: str


@dataclass(frozen=True)
class ManualPlan:
    venue: str
    court_no: str
    court_name: str
    date: str
    start: str
    end: str


@dataclass(frozen=True)
class RefreshPlan:
    venue: str
    date: str


@dataclass
class AutoState:
    phase: str = "idle"
    msg: str = ""
    applied: list = field(default_factory=list)
    plan: AutoPlan | None = None


@dataclass
class RefreshState:
    date: str = ""
    pool: list = field(default_factory=list)


@dataclass
class LeakState:
    msg: str = "未启动"
    scanning: bool = False
    found: dict | None = None
    cursor: int = 0
    pool: list = field(default_factory=list)


@dataclass
class VenueState:
    auto: AutoState = field(default_factory=AutoState)
    refresh: RefreshState = field(default_factory=RefreshState)
    leak: LeakState = field(default_factory=LeakState)


class EventBus:
    def __init__(self):
        import asyncio
        self._subs: set[asyncio.Queue] = set()
        self._seq = 0

    @property
    def seq(self) -> int:
        return self._seq

    async def publish(self, topic: str, data: dict):
        import asyncio
        self._seq += 1
        event = {"_seq": self._seq, "_topic": topic, "data": data}
        for queue in list(self._subs):
            try:
                queue.put_nowait(event)
            except asyncio.QueueFull:
                while not queue.empty():
                    queue.get_nowait()
                queue.put_nowait(None)

    def subscribe(self):
        import asyncio
        queue: asyncio.Queue = asyncio.Queue(maxsize=2000)
        self._subs.add(queue)
        return queue

    def unsubscribe(self, queue) -> None:
        self._subs.discard(queue)


class Task:

    def __init__(self, task_id: str, priority: int = 0):
        self.id = task_id
        self.priority = priority

    def update_priority(self) -> None:
        return None

    def run(self) -> None:
        return None


@dataclass
class Operation:
    """全局唯一的异步业务操作；占用覆盖启动到结果交接完成。"""

    owner: str | None = None
    label: str = ""
    worker: asyncio.Task | None = None

    @property
    def occupied(self) -> bool:
        return self.owner is not None or (self.worker is not None and not self.worker.done())


class Jobs:
    """任务注册、调度元数据与全局 Operation 的唯一权威。"""

    TICK = 0.05
    PRIORITY_LOG_CHANGE = 5

    def __init__(self) -> None:
        self.registered: OrderedDict[str, Task] = OrderedDict()
        self.selected: str | None = None
        self.results: dict[str, dict] = {}
        self.operation = Operation()
        self.vid_running = False
        self._tick_task: asyncio.Task | None = None
        self._last_priority: dict[str, int] = {}

    # ── registration ────────────────────────────────────────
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

    async def retire(self, task_id: str) -> None:
        """停止入口：任务当前优先级置 0，等 Operation 交接后注销。"""
        task = self.registered.get(task_id)
        if task is None:
            return
        task.priority = 0
        if self.operation.owner == task_id:
            await self.operation_complete()
        self.unregister(task_id)

    # ── operation ───────────────────────────────────────────
    def start_operation(self, owner: str, coroutine, label: str = "") -> bool:
        if self.operation.occupied:
            return False
        worker = asyncio.create_task(coroutine)
        self.operation.owner = owner
        self.operation.label = label
        self.operation.worker = worker
        log.info("Operation 开始: %s | %s", owner, label)
        return True

    def handoff(self, task_id: str, result: dict) -> None:
        self.results[task_id] = result

    async def operation_complete(self) -> None:
        operation = self.operation
        if operation.owner is None or operation.worker is None:
            return
        try:
            result = await operation.worker
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log.error("Operation %s 异常: %s", operation.owner, exc,
                      exc_info=(type(exc), exc, exc.__traceback__))
            result = {"ok": False, "msg": str(exc)}
        finally:
            owner = operation.owner
            self.operation.owner = None
            self.operation.label = ""
            self.operation.worker = None
            log.info("Operation 完成: %s", owner)
        self.handoff(owner, result)

    # ── scheduler ───────────────────────────────────────────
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
                try:
                    task.update_priority()
                except Exception as exc:
                    log.error("任务 %s 更新优先级异常: %s", task_id, exc,
                              exc_info=(type(exc), exc, exc.__traceback__))
                    self.unregister(task_id)
                else:
                    if abs(task.priority - self._last_priority.get(task_id, 0)) \
                            >= self.PRIORITY_LOG_CHANGE:
                        log.debug("任务 %s 优先级 %d → %d", task_id,
                                  self._last_priority.get(task_id, 0), task.priority)
                    self._last_priority[task_id] = task.priority

            if self.operation.owner is not None and self.operation.worker is not None:
                if self.operation.worker.done():
                    await self.operation_complete()
            if self.operation.occupied:
                continue

            selected = max(
                (task for task in self.registered.values() if task.priority > 0),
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