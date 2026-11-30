"""预约目标与真实订单。

    ReservationTarget 描述一次预约需求，手动、自动、检漏共用；
    Order 描述服务端实际存在的订单。
"""
from __future__ import annotations

from dataclasses import dataclass

from server.utils.timefmt import hm_minutes


@dataclass(frozen=True)
class ReservationTarget:
    venue_id: str
    court_id: str
    start: str
    end: str

    @property
    def duration(self) -> int:
        start, end = hm_minutes(self.start), hm_minutes(self.end)
        if start is None or end is None:
            return 0
        return end - start

    @property
    def selected(self) -> bool:
        return bool(self.court_id)


@dataclass
class Order:
    id: str
    target: ReservationTarget
    date: str
    venue_name: str
    court_name: str

    def matches(self, target: ReservationTarget, date: str,
                court_name: str = "") -> bool:
        """服务端可能不返回 groundId，此时按场地名称回退。"""
        if self.date != date or self.target.venue_id != target.venue_id:
            return False
        if self.target.start != target.start or self.target.end != target.end:
            return False
        if self.target.court_id and self.target.court_id == target.court_id:
            return True
        return bool(court_name) and self.court_name == court_name
