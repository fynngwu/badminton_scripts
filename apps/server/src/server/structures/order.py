"""服务端订单与本次任务的订单快照。"""
from __future__ import annotations

from dataclasses import dataclass

from server.structures.common import ReservationTarget


@dataclass
class Order:
    """服务端已存在的订单；由订单列表刷新产生，不引用任务。"""

    id: str
    target: ReservationTarget
    date: str
    venue_name: str = ""
    court_name: str = ""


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
    vid: str = ""
    link_id: str = ""
    sent_at: str = ""
    returned_at: str = ""
    result: str = ""
