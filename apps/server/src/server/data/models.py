"""场馆、预约和任务共享的数据类型。"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from typing import Any

from server.utils.time import _positive, hhmm, hm_minutes, norm_hm


WATCH_MIN_INTERVAL = 10.0
FREE_STATUS = "1"


@dataclass(frozen=True)
class ReservationTarget:
    venue_id: str
    court_id: str
    start: str
    end: str

    @property
    def selected(self) -> bool:
        return bool(self.court_id)


@dataclass(frozen=True)
class BookingRules:
    block: int = 30
    max_minutes: int = 120
    grid: tuple[int, ...] = tuple(range(8 * 60, 23 * 60 + 1, 30))
    closed: frozenset[int] = frozenset()

    @classmethod
    def from_query(cls, data: dict) -> BookingRules:
        block = _positive(data.get("blockMinTime"), 30)
        longest = _positive(data.get("maxOrderTime"), 120)
        columns = data.get("blockColumnList")
        grid = []
        for point in columns if isinstance(columns, list) else []:
            minute = hm_minutes(str(point))
            if minute is not None and (not grid or minute > grid[-1]):
                grid.append(minute)
        if len(grid) < 2:
            return cls(block=block, max_minutes=longest)

        closed, open_ = set(), set()
        for config in data.get("configList") or []:
            for item in (config or {}).get("timeBlockList") or []:
                minute = hm_minutes(norm_hm(item.get("time") or ""))
                if minute is not None:
                    (closed if str(item.get("status")) == "3" else open_).add(minute)
        return cls(block, longest, tuple(grid), frozenset(closed - open_))

    def open_minutes(self) -> tuple[int, int]:
        points = [minute for minute in self.grid if minute not in self.closed]
        return (points[0], points[-1]) if len(points) >= 2 else (0, 0)

    def to_dict(self) -> dict:
        start, end = self.open_minutes()
        return {"block": self.block, "max_minutes": self.max_minutes,
                "open": (hhmm(start), hhmm(end))}


@dataclass
class CourtAvailability:
    queried_at: datetime
    slots: dict[str, str]
    blocks: list[dict] = field(default_factory=list)

    def available(self, start: str, end: str, block_minutes: int) -> bool:
        begin, finish = hm_minutes(start), hm_minutes(end)
        if begin is None or finish is None or finish <= begin or (finish - begin) % block_minutes:
            return False
        return all(str(self.slots.get(hhmm(minute))) == FREE_STATUS
                   for minute in range(begin, finish, block_minutes))


@dataclass
class Court:
    id: str
    no: str
    name: str


@dataclass
class Venue:
    category: str
    id: str
    name: str
    icon: str
    courts: dict[str, Court] = field(default_factory=dict)
    rules: BookingRules | None = None

    @property
    def label(self) -> str:
        return f"[{self.name or self.category}]"

    def booking_rules(self) -> BookingRules:
        return self.rules or BookingRules()

    def court(self, no: str) -> Court | None:
        return self.courts.get(str(no))

    def court_by_id(self, court_id: str) -> Court | None:
        return next((court for court in self.courts.values() if court.id == court_id), None)

    def no_by_id(self, court_id: str) -> str:
        court = self.court_by_id(court_id)
        return court.no if court else ""

    def validate_slot(self, start: str, end: str) -> str | None:
        rules = self.booking_rules()
        begin, finish = rules.open_minutes()
        start_min, end_min = hm_minutes(start), hm_minutes(end)
        if start_min is None or end_min is None:
            return "时段格式必须是 HH:MM"
        if not (begin <= start_min < end_min <= finish) or start_min % rules.block or end_min % rules.block:
            return (f"{self.label} 可预约时段为 {hhmm(begin)}–{hhmm(finish)}，"
                    f"按 {rules.block} 分钟为单位")
        if end_min - start_min > rules.max_minutes:
            return f"{self.label} 单笔最长 {rules.max_minutes // 60} 小时"
        return None


@dataclass
class Order:
    id: str
    target: ReservationTarget
    date: str
    venue_name: str = ""
    court_name: str = ""

    def matches(self, target: ReservationTarget, date: str, court_name: str = "") -> bool:
        if self.date != date or self.target.venue_id != target.venue_id:
            return False
        if (self.target.start, self.target.end) != (target.start, target.end):
            return False
        if self.target.court_id and target.court_id:
            return self.target.court_id == target.court_id
        return bool(court_name) and self.court_name == court_name


@dataclass
class PendingOrder:
    target: ReservationTarget
    date: str
    court_name: str
    cancel_id: str = ""
    first_empty_at: float | None = None


@dataclass(frozen=True)
class AutoConfig:
    target: ReservationTarget = ReservationTarget("", "", "", "")
    trigger_at: str = "20:00:04"
    daily_restart: bool = True


@dataclass(frozen=True)
class WatchConfig:
    weekdays: tuple[int, ...]
    courts: tuple[str, ...]
    start: str = "18:00"
    end: str = "20:00"
    duration: int = 120
    interval: float = WATCH_MIN_INTERVAL

    def slots(self, venue: Venue) -> list[tuple[str, str]]:
        begin, finish = hm_minutes(self.start), hm_minutes(self.end)
        slots = [(hhmm(minute), hhmm(minute + self.duration))
                 for minute in range(begin, finish + 1, venue.booking_rules().block)]
        return [slot for slot in slots if venue.validate_slot(*slot) is None]


@dataclass(frozen=True)
class AutoPlan:
    venue: str
    venue_name: str
    target: ReservationTarget
    date: str
    trigger_at: str
    court_no: str
    court_name: str
    trigger_time: float


class ResultStatus(StrEnum):
    SUCCESS = "success"
    AUTH_FAILED = "auth_failed"
    NETWORK_ERROR = "network_error"
    REJECTED = "rejected"
    UNKNOWN = "unknown"


@dataclass
class Result:
    status: ResultStatus
    message: str = ""
    data: Any = None
    sent_at: float | None = None
    returned_at: float | None = None
    order_id: str = ""

    @property
    def ok(self) -> bool:
        return self.status == ResultStatus.SUCCESS

    @property
    def elapsed_ms(self) -> int | None:
        if self.sent_at is None or self.returned_at is None:
            return None
        return int((self.returned_at - self.sent_at) * 1000)
