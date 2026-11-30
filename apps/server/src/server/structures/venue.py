"""场馆、全自动配置及其场地。

    Venue 由配置决定，courts 以场地编号为键；场地自身的查询数据在 Court 里。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta

from server.structures.court import BookingRules, Court
from server.structures.order import ReservationTarget
from server.utils.timefmt import hhmm, hm_minutes


@dataclass(frozen=True)
class AutoConfig:
    target: ReservationTarget
    trigger_at: str = "20:00:04"
    daily_restart: bool = True


@dataclass
class Venue:
    category: str
    id: str
    name: str
    icon: str
    offset_days: int
    courts: dict[str, Court] = field(default_factory=dict)
    rules: BookingRules | None = None
    auto: AutoConfig | None = None

    @property
    def label(self) -> str:
        return f"[{self.name}]" if self.name else f"[{self.category}]"

    @property
    def supports_leak(self) -> bool:
        return self.category == "badminton"

    def court(self, no: str) -> Court | None:
        return self.courts.get(str(no))

    def target_date(self) -> str:
        return (datetime.now() + timedelta(days=self.offset_days)).strftime("%Y-%m-%d")

    def booking_rules(self) -> BookingRules:
        """服务端查询到规则前，用预约时段占位。"""
        if self.rules is not None:
            return self.rules
        start = hm_minutes(self.auto.target.start) if self.auto else None
        end = hm_minutes(self.auto.target.end) if self.auto else None
        begin, finish = start or 0, end or 24 * 60
        return BookingRules(grid=tuple(range(begin, finish + 1, 30)))

    def available_courts(self, date: str, start: str, end: str) -> list[Court]:
        rules = self.booking_rules()
        return [court for court in self.courts.values()
                if court.available(date, start, end, rules.block)]

    def validate_slot(self, start: str, end: str) -> str | None:
        """按场馆规则校验起止时间，返回不合法的原因；合法时返回 None。"""
        rules = self.booking_rules()
        begin, finish = rules.open_minutes()
        start_min, end_min = hm_minutes(start), hm_minutes(end)
        if start_min is None or end_min is None:
            return "时段格式必须是 HH:MM"
        if not (begin <= start_min < end_min <= finish) or start_min % rules.block or end_min % rules.block:
            return (f"{self.label} 可预约时段为 {hhmm(begin)}–{hhmm(finish)}，"
                    f"按 {rules.block} 分钟为单位")
        if end_min - start_min > rules.max_minutes:
            return f"{self.label} 单笔最长 {rules.max_minutes // 60} 小时"
        return None

    def clear_availability(self, date: str) -> None:
        for court in self.courts.values():
            court.clear_availability(date)
