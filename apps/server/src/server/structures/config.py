"""用户身份与用户主动设定的任务参数。"""
from __future__ import annotations

from dataclasses import dataclass, field

from server.structures.common import ReservationTarget
from server.structures.venue import BookingRules, Venue
from server.utils.timefmt import hhmm, hm_minutes

# 查询接口共用 14 次 / 8.7 秒的预算：检漏每轮最少需要这么久，再快也会被限流排队。
WATCH_MIN_INTERVAL = 10.0


@dataclass
class User:
    id: str = ""
    customer_id: str = ""
    name: str = ""
    tel: str = ""


@dataclass(frozen=True)
class AutoConfig:
    """用户希望预约什么、何时触发；只通过 venue key 关联场馆。"""

    target: ReservationTarget = field(
        default_factory=lambda: ReservationTarget("", "", "", ""))
    trigger_at: str = "20:00:04"
    daily_restart: bool = True


@dataclass(frozen=True)
class WatchConfig:
    """检漏规则：目标星期、场地、时段范围与每轮间隔；任务启动后冻结。"""

    weekdays: tuple[int, ...]
    courts: tuple[str, ...]
    start: str = "18:00"
    end: str = "20:00"
    duration: int = 120
    interval: float = WATCH_MIN_INTERVAL

    def slots(self, gym: Venue, rules: BookingRules) -> list[tuple[str, str]]:
        """在 [start, end] 内可开始的候选时段；每个时段都满足场馆预约规则。"""
        begin, finish = hm_minutes(self.start), hm_minutes(self.end)
        out = []
        for minute in range(begin, finish + 1, rules.block):
            slot = (hhmm(minute), hhmm(minute + self.duration))
            if gym.validate_slot(*slot) is None:
                out.append(slot)
        return out


@dataclass
class Config:
    """用户配置的唯一权威；config.toml 是唯一的持久化来源。"""

    user: User = field(default_factory=User)
    auto_configs: dict[str, AutoConfig] = field(default_factory=dict)
    watch_configs: dict[str, WatchConfig] = field(default_factory=dict)
    offset_days: dict[str, int] = field(default_factory=dict)
    # 订单 ID → 计划退订的绝对 Unix 时间戳；只用于重启恢复，运行状态由 Scheduler 派生。
    auto_cancel: dict[str, float] = field(default_factory=dict)

    def auto(self, key: str) -> AutoConfig:
        try:
            return self.auto_configs[key]
        except KeyError:
            raise KeyError(f"未知场馆 {key!r}") from None

    def watch(self, key: str) -> WatchConfig:
        try:
            return self.watch_configs[key]
        except KeyError:
            raise KeyError(f"未知场馆 {key!r}") from None

    def offset(self, key: str) -> int:
        return self.offset_days.get(key, 1)

    @property
    def primary(self) -> str:
        for key in ("badminton", "tennis"):
            if key in self.offset_days:
                return key
        return next(iter(self.offset_days), "")
