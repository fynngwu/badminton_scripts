"""服务端订单与本次任务的订单快照。"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime

from server.structures.common import ReservationTarget


@dataclass
class Order:
    """服务端已存在的订单；由订单列表刷新产生，不引用任务。"""

    id: str
    target: ReservationTarget
    date: str
    venue_name: str = ""
    court_name: str = ""

    def matches(self, target: ReservationTarget, date: str,
                court_name: str = "") -> bool:
        """同场馆、同日期、同时段才算同一订单。

        双方都有场地 ID 时严格比较 ID；只要有一方缺少 ID，就回退到名称。
        服务端可能不返回 groundId，此时必须允许按名称核对，否则未确认订单
        永远无法确认。
        """
        if self.date != date or self.target.venue_id != target.venue_id:
            return False
        if (self.target.start, self.target.end) != (target.start, target.end):
            return False
        if self.target.court_id and target.court_id:
            return self.target.court_id == target.court_id
        return bool(court_name) and self.court_name == court_name


@dataclass
class OrderAttempt:
    """一次下单任务的独立参数快照与执行结果。

    任务启动后只从此快照读取参数，配置热重载不会改变正在执行的任务。
    """

    scope: str
    venue: str
    venue_name: str
    target: ReservationTarget
    date: str
    court_no: str
    court_name: str
    phase: str = "preparing"
    attempt_at: datetime = field(default_factory=datetime.now)
    vid: str = ""
    link_id: str = ""
    sent_at: str = ""
    returned_at: str = ""
    settled_at: str = ""
    first_empty_at: datetime | None = None
    result: str = ""
