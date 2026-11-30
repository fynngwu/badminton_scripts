"""任务相关数据结构：计划快照、任务状态、Task 与 Operation。"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass, field

from server.structures.common import ReservationTarget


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
        self._subs: set[asyncio.Queue] = set()
        self._seq = 0

    @property
    def seq(self) -> int:
        return self._seq

    async def publish(self, topic: str, data: dict):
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
        queue: asyncio.Queue = asyncio.Queue(maxsize=2000)
        self._subs.add(queue)
        return queue

    def unsubscribe(self, queue) -> None:
        self._subs.discard(queue)


class Task:
    def __init__(self, task_id: str, priority: int = 0):
        self.id = task_id
        self.priority = priority
        self.stop_requested = False

    def update_priority(self) -> None:
        return None

    def run(self) -> None:
        return None

    def on_result(self, result: dict) -> None:
        """调度器完成 Operation 交接后调用；任务自己决定终止状态。"""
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
