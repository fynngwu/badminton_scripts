"""Domain types and runtime state shared by the booking workflows.

    Config is the typed view of config.toml. Each venue owns a VenueConfig and a
    VenueState; the login token, current order, schedules and task table are
    shared. This module performs no file or network I/O.
"""
from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any


DEFAULT_SLOTS = {"badminton": ("19:30", "21:30"), "tennis": ("13:00", "14:30")}


@dataclass(frozen=True)
class Court:
    """A court in one venue. The number is a string; the display name is stored."""

    no: str
    id: str
    name: str


@dataclass(frozen=True)
class BookingRules:
    """Rules returned by the venue API: grid, minimum unit, maximum duration."""

    block: int = 30
    max_minutes: int = 120
    grid: tuple[int, ...] = tuple(range(8 * 60, 23 * 60 + 1, 30))
    closed: frozenset[int] = frozenset()

    @classmethod
    def from_query(cls, data) -> "BookingRules":
        data = data if isinstance(data, dict) else {}
        block = _positive(data.get("blockMinTime"), 30)
        longest = _positive(data.get("maxOrderTime"), 120)
        columns = data.get("blockColumnList")
        grid: list[int] = []
        for col in columns if isinstance(columns, list) else []:
            minute = hm_minutes(str(col))
            if minute is not None and (not grid or minute > grid[-1]):
                grid.append(minute)
        if len(grid) < 2:
            return cls(block=block, max_minutes=longest)

        seen: dict[str, set] = {}
        for cfg in data.get("configList") or []:
            for blk in (cfg or {}).get("timeBlockList") or []:
                start = hm_minutes(norm_hm(blk.get("time", "")))
                if start is not None:
                    seen.setdefault(str(blk.get("status")), set()).add(start)
        closed = {t for t in seen.get("3", set())
                  if not any(t in v for k, v in seen.items() if k != "3")}
        return cls(block=block, max_minutes=longest,
                   grid=tuple(grid), closed=frozenset(closed))

    def to_dict(self) -> dict:
        return {"block": self.block, "max_minutes": self.max_minutes,
                "open": self.open_hhmm()}

    def open_minutes(self) -> tuple[int, int]:
        points = [t for t in self.grid if t not in self.closed]
        return (points[0], points[-1]) if len(points) >= 2 else (0, 0)

    def open_hhmm(self) -> tuple[str, str]:
        return tuple(hhmm(m) for m in self.open_minutes())


def _positive(value, default: int) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError):
        return default
    return number if number > 0 else default


def norm_hm(text: str) -> str:
    if not text or ":" not in text:
        return text
    hour, minute = text.split(":", 1)
    return f"{hour.zfill(2)}:{minute}" if hour.isdigit() else text


def hm_minutes(text: str) -> int | None:
    text = norm_hm(text.strip()) if text else ""
    if ":" not in text:
        return None
    hour, _, minute = text.partition(":")
    if not (hour.isdigit() and minute.isdigit()):
        return None
    return int(hour) * 60 + int(minute)


def hhmm(minutes: int) -> str:
    return f"{minutes // 60:02d}:{minutes % 60:02d}"


def format_stamp(dt: datetime | None = None) -> str:
    return (dt or datetime.now()).strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]


@dataclass(frozen=True)
class AutoConfig:
    slot_start: str = "19:30"
    slot_end: str = "21:30"
    save_order_at: str = "20:00:04"
    court_no: str = ""
    daily_restart: bool = True


@dataclass(frozen=True)
class VenueConfig:
    category: str = ""
    id: str = ""
    name: str = ""
    icon: str = ""
    offset_days: int = 1
    courts: tuple[Court, ...] = ()
    auto: AutoConfig = field(default_factory=AutoConfig)

    @property
    def label(self) -> str:
        return f"[{self.name}]" if self.name else f"[{self.category}]"

    def court(self, no: str) -> Court | None:
        no = str(no)
        return next((c for c in self.courts if c.no == no), None)

    @property
    def supports_leak(self) -> bool:
        return self.category == "badminton"


@dataclass(frozen=True)
class Config:
    user_id: str = ""
    customer_id: str = ""
    customer_name: str = ""
    customer_tel: str = ""
    venues: dict[str, VenueConfig] = field(default_factory=dict)

    def gym(self, key: str) -> VenueConfig:
        key = str(key or "")
        try:
            return self.venues[key]
        except KeyError:
            raise KeyError(f"未知场馆 {key!r}") from None

    @property
    def primary(self) -> str:
        for key in ("badminton", "tennis"):
            if key in self.venues:
                return key
        return next(iter(self.venues), "")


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
