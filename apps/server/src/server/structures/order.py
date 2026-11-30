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
        """同场馆同日期同场地同时段才算同一订单。

        只在目标场地 ID 缺失时回退到名称；两侧 ID 都存在且不同时必定不匹配。
        """
        if self.date != date or self.target.venue_id != target.venue_id:
            return False
        if (self.target.start, self.target.end) != (target.start, target.end):
            return False
        if self.target.court_id and target.court_id:
            return self.target.court_id == target.court_id
        if self.target.court_id or target.court_id:
            return False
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
    record: dict | None = None
    sent_at: str = ""
    returned_at: str = ""
    first_empty_at: datetime | None = None
    result: str = ""
