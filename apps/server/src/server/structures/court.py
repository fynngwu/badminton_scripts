"""场次身份与预约规则。

    Court 由配置决定；BookingRules 优先取服务端查询结果，查询前用场馆默认时段。
"""
from __future__ import annotations

from dataclasses import dataclass

from server.utils.timefmt import _positive, hhmm, hm_minutes, norm_hm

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
