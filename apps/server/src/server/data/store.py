"""共享的场地、订单与任务结果。"""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field

from server.data.models import CourtAvailability, Order, PendingOrder, Result, Venue


@dataclass
class Store:
    venues: dict[str, Venue] = field(default_factory=dict)
    availability: dict[str, dict[str, dict[str, CourtAvailability]]] = field(default_factory=dict)
    orders: dict[str, Order] = field(default_factory=dict)
    results: dict[str, Result] = field(default_factory=dict)
    orders_error: str = "尚未查询"
    pending_orders: dict[str, PendingOrder] = field(default_factory=dict)
    # 平台确认成功但响应未给出订单 ID。订单列表同步后按实际 ID 合并。
    unidentified_orders: dict[str, Order] = field(default_factory=dict)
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
        orders = self.orders.values() if not self.orders_error else ()
        return {order.date for group in (orders, self.unidentified_orders.values())
                for order in group if order.target.venue_id == venue_id}
