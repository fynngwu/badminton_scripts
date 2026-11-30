"""任务运行状态：只描述任务当前执行到哪一步及本次参数快照。"""
from __future__ import annotations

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
