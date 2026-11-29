"""Runtime state and task ownership, independent of the external service.

    Config 是 config.toml 的类型化视图；每个场馆各有一份 VenueConfig 与 VenueState，
    登录会话（Session）、订单（CurrentOrder）与场地缓存由所有场馆共享。
"""
from __future__ import annotations
import asyncio
import logging
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from utils import Court, BookingRules


# 旧版单场馆配置在服务端进入迁移窗口后无法再扩展（[courts] 已存在于旧文件里，
# 直接追加 [venues.*] 会被解析为旧表的子表）。
LEGACY_MIGRATION_ERROR = (
    "config.toml 仍是旧版单场馆结构，新版不再自动迁移"
    "（服务端已进入预约系统迁移窗口，改错配置的代价过高）。"
    "请先按 README 的「配置迁移」手工改成多场馆结构，或从 config.example.toml 重新开始。")


@dataclass(frozen=True)
class AutoConfig:
    slot_start: str = "19:30"
    slot_end: str = "21:30"
    save_order_at: str = "20:00:04"
    court_no: str = ""            # "" 表示未选择目标场地
    daily_restart: bool = True    # 跨天后是否自动启动自动模式


@dataclass(frozen=True)
class VenueConfig:
    """单个场馆在配置里的全部内容。"""

    category: str = ""            # "badminton" | "tennis"
    id: str = ""
    name: str = ""
    icon: str = ""
    offset_days: int = 1
    courts: tuple[Court, ...] = ()
    auto: AutoConfig = field(default_factory=AutoConfig)

    @property
    def label(self) -> str:
        return f"[{self.name}]" if self.name else f"[{self.category}]"

    def court(self, no: str) -> Court | None:
        no = str(no)
        return next((c for c in self.courts if c.no == no), None)

    @property
    def supports_leak(self) -> bool:
        return self.category == "badminton"


@dataclass(frozen=True)
class Config:
    user_id: str = ""
    customer_id: str = ""
    customer_name: str = ""
    customer_tel: str = ""
    venues: dict[str, VenueConfig] = field(default_factory=dict)

    def gym(self, key: str) -> VenueConfig:
        key = str(key or "")
        try:
            return self.venues[key]
        except KeyError:
            raise KeyError(f"未知场馆 {key!r}") from None

    def name(self, key: str) -> str:
        try:
            return self.venues[str(key or "")].name
        except KeyError:
            return str(key)

    @property
    def primary(self) -> str:
        """界面默认场馆：没有客户端选择时使用。"""
        for key in ("badminton", "tennis"):
            if key in self.venues:
                return key
        return next(iter(self.venues), "")


@dataclass(frozen=True)
class Session:
    token: str = ""


class Jobs:
    def __init__(self):
        self.tasks: dict[Any, asyncio.Task] = {}

    def running(self, name):
        task = self.tasks.get(name)
        return task is not None and not task.done()

    def start(self, name, coroutine):
        if self.running(name):
            coroutine.close()
            raise RuntimeError(f"Job already running: {name}")
        task = asyncio.create_task(coroutine)
        self.tasks[name] = task
        def finished(t):
            if self.tasks.get(name) is t:
                self.tasks.pop(name, None)
            if not t.cancelled() and (exc := t.exception()) is not None:
                logging.getLogger("court").error("后台任务 %s 异常: %s", name, exc,
                                                exc_info=(type(exc), exc, exc.__traceback__))
        task.add_done_callback(finished)
        return task

    async def stop(self, name):
        task = self.tasks.get(name)
        if task is not None and task is not asyncio.current_task():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def stop_all(self):
        tasks = [t for t in self.tasks.values() if t is not asyncio.current_task()]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


# 任务名 = (场馆类别, 任务)。登录会话刷新（token）与 mitm 属于全局，用字符串任务名。
JobKey = tuple[str, str]


def job_key(venue: str | None, name: str) -> JobKey | str:
    return name if venue is None else (venue, name)


@dataclass(frozen=True)
class AutoPlan:
    """启动自动模式时冻结的预约计划：场馆、场地、日期、时段、触发时刻。"""

    venue: str
    gym: VenueConfig
    date: str
    court: Court
    config: AutoConfig


@dataclass
class AutoState:
    phase: str = "idle"
    msg: str = ""
    applied: list = field(default_factory=list)
    started_at: str = ""
    finished_at: str = ""
    plan: AutoPlan | None = None


@dataclass
class CurrentOrder:
    """全局订单协调：同一时刻最多一笔订单处于准备或未确认状态。"""

    scope: str                    # "manual" | "auto" | "leak"
    venue: str                    # 场馆类别；订单归属由它确定
    date: str
    court: Court
    start: str
    end: str
    phase: str = "preparing"      # preparing → sending → unconfirmed | (released)
    attempt_at: datetime = field(default_factory=datetime.now)
    record: dict | None = None
    sent_at: str = ""
    returned_at: str = ""
    first_empty_at: datetime | None = None
    result: str = ""


@dataclass
class VenueState:
    """场馆独立的运行状态；页面切换与另一个场馆的修改都不影响它。"""

    auto: AutoState = field(default_factory=AutoState)
    refresh_date: str = ""
    refresh_started_at: str = ""

    # ── 检漏（仅羽毛球）──
    leak_msg: str = "未启动"
    leak_scanning: bool = False
    leak_found: dict | None = None
    leak_cursor: int = 0

    # ── 场地查询规则（来自服务端结果）──
    rules: BookingRules | None = None

    def target_date(self, offset_days: int, now: datetime | None = None) -> str:
        return ((now or datetime.now()) + timedelta(days=offset_days)).strftime("%Y-%m-%d")


# ══════════════════════════════════════════════════════
# 事件总线
# ══════════════════════════════════════════════════════
class EventBus:
    def __init__(self):
        self._subs: set[asyncio.Queue] = set()
        self._seq = 0

    @property
    def seq(self) -> int:
        return self._seq

    async def publish(self, topic: str, data: dict):
        self._seq += 1
        evt = {"_seq": self._seq, "_topic": topic, "data": data}
        for q in list(self._subs):
            try:
                q.put_nowait(evt)
            except asyncio.QueueFull:
                # A slow subscriber must recover from a fresh snapshot.
                while not q.empty():
                    q.get_nowait()
                q.put_nowait(None)

    def subscribe(self) -> asyncio.Queue:
        q: asyncio.Queue = asyncio.Queue(maxsize=2000)
        self._subs.add(q)
        return q

    def unsubscribe(self, q):
        self._subs.discard(q)
