"""共享的场地、订单与任务结果。"""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field

from server.data.models import CourtAvailability, Order, Venue


@dataclass
class Store:
    venues: dict[str, Venue] = field(default_factory=dict)
    availability: dict[str, dict[str, dict[str, CourtAvailability]]] = field(default_factory=dict)
    orders: list[Order] = field(default_factory=list)
    orders_known: bool = False
    orders_error: str = "尚未查询"
    last_reservation_at: float = float("-inf")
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
