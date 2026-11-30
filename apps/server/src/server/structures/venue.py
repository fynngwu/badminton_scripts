"""客观场地数据：场馆、场地与预约规则。"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime

from server.utils.timefmt import _positive, hhmm, hm_minutes, norm_hm

FREE_STATUS = "1"


@dataclass(frozen=True)
class BookingRules:
    """场馆固有的预约限制，来自服务端查询结果。"""

    block: int = 30
    max_minutes: int = 120
    grid: tuple[int, ...] = tuple(range(8 * 60, 23 * 60 + 1, 30))
    closed: frozenset[int] = frozenset()

    @classmethod
    def from_query(cls, data) -> BookingRules:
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


@dataclass
class CourtAvailability:
    """某一场地在某一预约日期的查询快照。"""

    queried_at: datetime
    slots: dict[str, str]
    blocks: list[dict] = field(default_factory=list)

    def available_slots(self) -> list[str]:
        return sorted(slot for slot, status in self.slots.items()
                      if str(status) == FREE_STATUS)

    def available(self, start: str, end: str, block_minutes: int) -> bool:
        begin, finish = hm_minutes(start), hm_minutes(end)
        if begin is None or finish is None:
            return False
        if finish <= begin or block_minutes <= 0 or (finish - begin) % block_minutes:
            return False
        return all(str(self.slots.get(hhmm(t))) == FREE_STATUS
                   for t in range(begin, finish, block_minutes))


@dataclass
class Court:
    """一块场地及其按预约日期组织的查询数据。"""

    id: str
    no: str
    name: str
    availability: dict[str, CourtAvailability] = field(default_factory=dict)

    def update(self, date: str, slots: dict, blocks: list[dict],
               queried_at: datetime | None = None) -> None:
        self.availability[date] = CourtAvailability(
            queried_at=queried_at or datetime.now(),
            slots=dict(slots or {}), blocks=list(blocks or []))

    def clear(self, date: str) -> None:
        self.availability.pop(date, None)

    def available_slots(self, date: str) -> list[str]:
        entry = self.availability.get(date)
        return entry.available_slots() if entry else []

    def available(self, date: str, start: str, end: str,
                  block_minutes: int = 30) -> bool:
        entry = self.availability.get(date)
        return bool(entry and entry.available(start, end, block_minutes))

    def to_event(self, venue: str, venue_name: str, date: str) -> dict:
        entry = self.availability[date]
        return {
            "venue": venue, "gym": venue_name, "date": date,
            "court": self.no, "name": self.name,
            "ok": True, "ts": entry.queried_at.strftime("%H:%M:%S"),
            "avail": entry.slots, "blocks": entry.blocks,
        }


@dataclass
class Venue:
    """一个场馆的客观信息与场地集合；不含用户意图。"""

    category: str
    id: str
    name: str
    icon: str
    courts: dict[str, Court] = field(default_factory=dict)
    rules: BookingRules | None = None

    @property
    def label(self) -> str:
        return f"[{self.name}]" if self.name else f"[{self.category}]"

    @property
    def supports_leak(self) -> bool:
        return self.category == "badminton"

    def booking_rules(self) -> BookingRules:
        """查询规则到达前用默认格；不读取用户配置的时段。"""
        return self.rules or BookingRules()

    def court(self, no: str) -> Court | None:
        return self.courts.get(str(no))

    def court_by_id(self, court_id: str) -> Court | None:
        return next((c for c in self.courts.values() if c.id == court_id), None)

    def no_by_id(self, court_id: str) -> str:
        court = self.court_by_id(court_id)
        return court.no if court else ""

    def available_courts(self, date: str, start: str, end: str) -> list[Court]:
        rules = self.booking_rules()
        return [court for court in self.courts.values()
                if court.available(date, start, end, rules.block)]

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

    def clear_availability(self, date: str) -> None:
        for court in self.courts.values():
            court.clear(date)
