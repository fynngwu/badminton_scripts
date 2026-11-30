"""运行期共享状态：任务表、自动/检漏计划、当前订单、场地视图与事件总线。

    本模块只描述运行期事实，不做文件或网络 I/O；配置类型在 structures.layout。
"""
from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from server.structures.court import BookingRules, Court
from server.structures.config import DEFAULT_SLOTS, Config, VenueConfig
from server.utils.timefmt import hm_minutes



from server.utils.timefmt import _positive, hhmm, hm_minutes, norm_hm


class Jobs:
    def __init__(self):
        self.tasks: dict[Any, asyncio.Task] = {}

    def running(self, name) -> bool:
        task = self.tasks.get(name)
        return task is not None and not task.done()

    def start(self, name, coroutine):
        if self.running(name):
            coroutine.close()
            raise RuntimeError(f"Job already running: {name}")
        task = asyncio.create_task(coroutine)
        self.tasks[name] = task

        def finished(t):
            if self.tasks.get(name) is t:
                self.tasks.pop(name, None)
            if not t.cancelled() and (exc := t.exception()) is not None:
                logging.getLogger("court").error(
                    "后台任务 %s 异常: %s", name, exc,
                    exc_info=(type(exc), exc, exc.__traceback__))

        task.add_done_callback(finished)
        return task

    async def stop(self, name):
        task = self.tasks.get(name)
        if task is not None and task is not asyncio.current_task():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def stop_all(self):
        tasks = [t for t in self.tasks.values() if t is not asyncio.current_task()]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


JobKey = tuple[str, str]


def job_key(venue: str | None, name: str) -> JobKey | str:
    return name if venue is None else (venue, name)


@dataclass(frozen=True)
class AutoPlan:
    venue: str
    gym: VenueConfig
    date: str
    court: Court
    config: AutoConfig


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
    rules: BookingRules | None = None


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
    """The small set of state shared by Engine, Booking and Automation."""

    config: Config = field(default_factory=Config)
    token: str = ""
    bus: EventBus = field(default_factory=EventBus)
    jobs: Jobs = field(default_factory=Jobs)
    states: dict[str, VenueState] = field(default_factory=dict)
    schedules: dict[tuple[str, str, str], dict] = field(default_factory=dict)

    def gym(self, venue: str | None = None) -> VenueConfig:
        return self.config.gym(venue or self.config.primary)

    def state(self, venue: str) -> VenueState:
        return self.states.setdefault(venue, VenueState())

    def target_date(self, venue: str | None = None) -> str:
        gym = self.gym(venue)
        return (datetime.now() + timedelta(days=gym.offset_days)).strftime("%Y-%m-%d")

    def venue_label(self, venue: str) -> str:
        gym = self.config.venues.get(venue)
        return gym.label if gym else f"[{venue}]"

    def rules(self, venue: str) -> BookingRules:
        rules = self.state(venue).rules
        if rules is not None:
            return rules
        gym = self.config.venues.get(venue)
        start, end = ((gym.auto.slot_start, gym.auto.slot_end) if gym
                      else DEFAULT_SLOTS.get(venue, ("08:00", "22:00")))
        begin, finish = hm_minutes(start) or 0, hm_minutes(end) or 24 * 60
        return BookingRules(grid=tuple(range(begin, finish + 1, 30)))
