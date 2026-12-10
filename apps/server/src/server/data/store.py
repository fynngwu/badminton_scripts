"""共享的场地、订单与任务结果。"""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field

from server.data.models import CourtAvailability, Order, ReservationTarget, Venue


@dataclass
class Store:
    venues: dict[str, Venue] = field(default_factory=dict)
    availability: dict[str, dict[str, dict[str, CourtAvailability]]] = field(default_factory=dict)
    orders: list[Order] = field(default_factory=list)
    orders_known: bool = False
    orders_error: str = "尚未查询"
    last_reservation_at: float = float("-inf")
    # 结果未知的预约：平台可能已受理，再次提交同一目标会产生第二笔订单。
    pending: set[tuple[str, str, str, str]] = field(default_factory=set)
    on_change: Callable[[], None] | None = None

    def changed(self) -> None:
        if self.on_change is not None:
            self.on_change()

    def clear_availability(self, venue_id: str, date: str) -> None:
        dates = self.availability.get(venue_id, {})
        if date in dates:
            del dates[date]
            self.changed()

    def booked_dates(self, venue_id: str) -> set[str]:
        return {order.date for order in self.orders if order.target.venue_id == venue_id}

    @staticmethod
    def pending_key(target: ReservationTarget, date: str) -> tuple[str, str, str, str]:
        return target.venue_id, target.court_id, date, f"{target.start}-{target.end}"

    def is_pending(self, target: ReservationTarget, date: str) -> bool:
        return self.pending_key(target, date) in self.pending

    def mark_pending(self, target: ReservationTarget, date: str) -> None:
        self.pending.add(self.pending_key(target, date))
        self.changed()

    def clear_pending(self, target: ReservationTarget, date: str) -> None:
        key = self.pending_key(target, date)
        if key in self.pending:
            self.pending.discard(key)
            self.changed()
