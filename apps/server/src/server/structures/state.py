"""运行期装配根：配置、场地数据、凭证与任务调度器的持有者。"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta

from server.structures.config import Config
from server.structures.job import EventBus, VenueState
from server.structures.venue import Venue
from server.tasks.scheduler import Scheduler


@dataclass
class Runtime:
    """只持有全局分支的根节点；具体数据归属在各自的分支内。"""

    config: Config = field(default_factory=Config)
    venues: dict[str, Venue] = field(default_factory=dict)
    token: str = ""
    bus: EventBus = field(default_factory=EventBus)
    scheduler: Scheduler = field(default_factory=Scheduler)
    # 验证码池：独立于任务调度，可与任意操作并行；由 Engine 装配。
    vids: object = None
    job_states: dict[str, VenueState] = field(default_factory=dict)

    def venue(self, key: str | None = None) -> Venue:
        key = key or self.config.primary
        try:
            return self.venues[key]
        except KeyError:
            raise KeyError(f"未知场馆 {key!r}") from None

    def state(self, venue: str) -> VenueState:
        return self.job_states.setdefault(venue, VenueState())

    def target_date(self, key: str | None = None) -> str:
        key = key or self.config.primary
        if key not in self.venues:
            raise KeyError(f"未知场馆 {key!r}")
        return (datetime.now() + timedelta(days=self.config.offset(key))
                ).strftime("%Y-%m-%d")

    def venue_label(self, venue: str) -> str:
        gym = self.venues.get(venue)
        return gym.label if gym else f"[{venue}]"
