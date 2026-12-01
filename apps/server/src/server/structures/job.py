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
    venue_name: str
    target: ReservationTarget
    court_no: str
    court_name: str
    date: str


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
class LeakRound:
    """一轮检漏查询的实时进度：逐日期并发查询全部配置场地。

        total 为本次查询的场地总数；done 为已返回（成功或失败）的数量；
        running 为 done + 已在途的查询数，因此 running - done 即查询中的场地数。
    """

    date: str = ""
    total: int = 0
    done: int = 0
    running: int = 0
    ok: int = 0
    failed: int = 0


@dataclass
class LeakState:
    msg: str = "未启动"
    scanning: bool = False
    found: dict | None = None
    round: LeakRound = field(default_factory=LeakRound)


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
    def __init__(self, task_id: str, name: str, priority: int = 0):
        self.id = task_id
        self.name = name
        self.priority = priority
        # 非临界阶段的优先级；与 priority 不同即表示任务处于临界阶段。
        self.normal_priority = priority
        self.stop_requested = False
        self.completed = False

    def finish(self) -> None:
        """标记本任务已正常完成；调度器负责注销。"""
        self.completed = True
        self.priority = 0

    def update_priority(self) -> None:
        """每个调度周期计算一次优先级；normal_priority 由实现自行更新。"""
        return None

    def run(self) -> None:
        return None

    def on_result(self, result: dict) -> None:
        """调度器完成 Operation 交接后调用；任务只更新自身状态。"""
        return None

    def on_stop(self) -> None:
        """注销前清理未启动 Operation 或已完成交接的停止任务。"""
        return None

    def describe(self) -> dict:
        """调度面板需要的实时状态；派生信息由任务自己给出。"""
        return {"description": ""}


@dataclass
class Operation:
    """全局唯一的异步业务操作；占用覆盖启动到结果交接完成。"""

    owner: str | None = None
    label: str = ""
    worker: asyncio.Task | None = None

    @property
    def occupied(self) -> bool:
        return self.owner is not None or (self.worker is not None and not self.worker.done())
