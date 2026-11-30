"""用户身份与用户主动设定的任务参数。"""
from __future__ import annotations

from dataclasses import dataclass, field

from server.structures.common import ReservationTarget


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


@dataclass
class Config:
    """用户配置的唯一权威；config.toml 是唯一的持久化来源。"""

    user: User = field(default_factory=User)
    auto_configs: dict[str, AutoConfig] = field(default_factory=dict)
    offset_days: dict[str, int] = field(default_factory=dict)

    def auto(self, key: str) -> AutoConfig:
        try:
            return self.auto_configs[key]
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
