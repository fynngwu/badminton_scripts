"""跨分支复用的预约目标。"""
from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class ReservationTarget:
    """一次预约的目标：场馆、场地与时段。

    gymId 与 groundId 必须同时保留：两个场馆都有 1–7 号场，groundId 只在
    场馆上下文内唯一，查询与下单接口都同时接收这两个 ID。
    """

    venue_id: str
    court_id: str
    start: str
    end: str

    @property
    def selected(self) -> bool:
        return bool(self.court_id)
