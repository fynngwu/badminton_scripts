"""运行态数据结构：自动预约计划快照、任务状态与事件总线。"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass, field

from server.structures.common import ReservationTarget


@dataclass(frozen=True)
class AutoPlan:
    """本次自动任务的启动参数快照；任务运行期间不读热重载后的配置。"""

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
class LeakRound:
    """一轮检漏查询的进度：一个日期的全部场地同时查询。

        total 为本次查询的场地总数；done 为已返回结果的场地数。
    """

    date: str = ""
    total: int = 0
    done: int = 0
    ok: int = 0
    failed: int = 0


@dataclass
class LeakState:
    msg: str = "未启动"
    scanning: bool = False
    # 下一轮查询的计划时刻（epoch 秒），0 表示立即到期或未计划。
    next_scan_at: float = 0.0
    found: dict | None = None
    round: LeakRound = field(default_factory=LeakRound)


@dataclass
class VenueState:
    auto: AutoState = field(default_factory=AutoState)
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
