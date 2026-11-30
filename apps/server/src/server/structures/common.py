"""跨分支复用的预约目标。"""
from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class ReservationTarget:
    """一次预约的目标：场馆、场地与时段。

    gymId 与 groundId 同时保留：查询与下单接口都要求这两个 ID。
    场地编号相同不代表场地 ID 相同；groundId 是否全局唯一尚未由接口确认，
    因此在确认前不做「仅凭 court_id 即可定位场地」的假设。
    """

    venue_id: str
    court_id: str
    start: str
    end: str

    @property
    def selected(self) -> bool:
        return bool(self.court_id)
