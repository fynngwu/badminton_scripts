"""场地与预约规则。

    Court 自身持有各预约日期的查询结果；BookingRules 优先取服务端查询结果，
    查询前使用场馆默认时段。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime

from server.utils.timefmt import _positive, hhmm, hm_minutes, norm_hm


FREE_STATUS = "1"


@dataclass(frozen=True)
class BookingRules:
    """服务端返回的预约规则：时间格、最小单位、单笔最长时长、停用时刻。"""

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


@dataclass
class Court:
    """某场馆的一块场地，持有按预约日期组织的可用情况。"""

    id: str
    no: str
    name: str
    availability: dict = field(default_factory=dict)

    def update_availability(self, date: str, slots: dict,
                            blocks: list[dict]) -> None:
        self.availability[date] = {
            "queried_at": datetime.now(),
            "slots": dict(slots or {}),
            "blocks": list(blocks or []),
        }

    def clear_availability(self, date: str) -> None:
        self.availability.pop(date, None)

    def queried_at(self, date: str) -> datetime | None:
        entry = self.availability.get(date)
        return entry["queried_at"] if entry else None

    def available_slots(self, date: str) -> list[str]:
        entry = self.availability.get(date)
        if entry is None:
            return []
        return sorted(slot for slot, status in entry["slots"].items()
                      if str(status) == FREE_STATUS)

    def available(self, date: str, start: str, end: str,
                  block_minutes: int = 30) -> bool:
        entry = self.availability.get(date)
        begin, finish = hm_minutes(start), hm_minutes(end)
        if entry is None or begin is None or finish is None:
            return False
        if finish <= begin or block_minutes <= 0 or (finish - begin) % block_minutes:
            return False
        slots = entry["slots"]
        for minute in range(begin, finish, block_minutes):
            if str(slots.get(hhmm(minute))) != FREE_STATUS:
                return False
        return True

    def to_event(self, venue: str, venue_name: str, date: str) -> dict:
        """把某日期的查询结果序列化为前端 refresh.result 事件。"""
        entry = self.availability[date]
        return {
            "venue": venue, "gym": venue_name, "date": date,
            "court": self.no, "name": self.name,
            "ok": True, "ts": entry["queried_at"].strftime("%H:%M:%S"),
            "avail": entry["slots"], "blocks": entry["blocks"],
        }
