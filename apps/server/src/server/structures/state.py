"""运行期状态：任务运行状态、当前订单、事件总线与共享运行对象。"""
from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from datetime import datetime

from server.structures.config import Config
from server.structures.court import Court
from server.structures.venue import AutoConfig, Venue
from server.tasks.scheduler import Jobs


@dataclass(frozen=True)
class AutoPlan:
    venue: str
    venue_obj: Venue
    date: str
    court: Court
    auto: AutoConfig


@dataclass
class AutoState:
    phase: str = "idle"
    msg: str = ""
    applied: list = field(default_factory=list)
    plan: AutoPlan | None = None


@dataclass
class CurrentOrder:
    scope: str
    venue: str
    date: str
    court: Court
    start: str
    end: str
    phase: str = "preparing"
    attempt_at: datetime = field(default_factory=datetime.now)
    record: dict | None = None
    sent_at: str = ""
    returned_at: str = ""
    first_empty_at: datetime | None = None
    result: str = ""


@dataclass
class VenueState:
    auto: AutoState = field(default_factory=AutoState)
    refresh_date: str = ""
    leak_msg: str = "未启动"
    leak_scanning: bool = False
    leak_found: dict | None = None
    leak_cursor: int = 0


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

    def subscribe(self) -> asyncio.Queue:
        queue: asyncio.Queue = asyncio.Queue(maxsize=2000)
        self._subs.add(queue)
        return queue

    def unsubscribe(self, queue):
        self._subs.discard(queue)


@dataclass
class Runtime:
    """Engine、Booking 与 Automation 共享的运行态。"""

    config: Config = field(default_factory=Config)
    token: str = ""
    bus: EventBus = field(default_factory=EventBus)
    jobs: Jobs = field(default_factory=Jobs)
    states: dict[str, VenueState] = field(default_factory=dict)

    def gym(self, venue: str | None = None) -> Venue:
        return self.config.gym(venue or self.config.primary)

    def state(self, venue: str) -> VenueState:
        return self.states.setdefault(venue, VenueState())

    def target_date(self, venue: str | None = None) -> str:
        return self.gym(venue).target_date()

    def venue_label(self, venue: str) -> str:
        gym = self.config.venues.get(venue)
        return gym.label if gym else f"[{venue}]"
