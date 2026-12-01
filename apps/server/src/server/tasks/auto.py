"""AutoTask：时间驱动的全自动预约，目标为计划快照中唯一指定的场地。"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta

from server.operations import Operations, SKIPPED
from server.structures.job import AutoPlan
from server.structures.state import Runtime
from server.tasks.task import Task
from server.utils.timefmt import format_stamp

log = logging.getLogger("court")

# 临界阶段：触发时刻前两分钟取得 50 优先级；ActionTask（100）仍可抢占。
CRITICAL_LEAD = 120.0
CRITICAL_PRIORITY = 50
# VID 池在触发时刻前启动的提前量。
VID_LEAD = 30
# 下单准备与发送之间的余量：VID 须在此前就绪，限流不足时放弃本次下单。
ORDER_LEAD = 0.2
# Token 获取在触发时刻前的提前量。
TOKEN_LEAD = 120

AUTO_PHASE = {
    "init": "初始化", "critical": "临界阶段", "fetching_token": "获取 Token",
    "ordering": "下单中", "waiting": "等待下单", "done": "已结束",
    "stopped": "已停止", "idle": "待启动",
}


def parse_hms(text: str) -> datetime:
    parsed = datetime.strptime(
        text, "%H:%M:%S.%f" if "." in text else "%H:%M:%S")
    return datetime.now().replace(
        hour=parsed.hour, minute=parsed.minute,
        second=parsed.second, microsecond=parsed.microsecond)


def at_trigger(trigger: datetime, seconds: float = 0) -> float:
    """把触发时刻前 seconds 秒换算成 Unix 时间戳。"""
    return (trigger - timedelta(seconds=seconds)).timestamp()


class AutoTask(Task):
    """全自动任务：优先级只由时间决定，每次执行推进本次计划的到期阶段。"""

    def __init__(self, runtime: Runtime, ops: Operations, plan: AutoPlan):
        venue = plan.venue
        super().__init__(f"auto:{venue}", f"{runtime.venue_label(venue)} 全自动", ops)
        self.runtime = runtime
        self.venue = venue
        self.plan = plan
        self.state = runtime.job_states[venue].auto
        self.trigger_dt = parse_hms(plan.trigger_at)
        self.trigger_at = at_trigger(self.trigger_dt)

    @property
    def critical_start(self) -> datetime:
        return self.trigger_dt - timedelta(seconds=CRITICAL_LEAD)

    @property
    def critical_text(self) -> str:
        return self.critical_start.strftime("%H:%M:%S")

    def update_priority(self) -> None:
        if self.completed or self.stop_requested:
            self.priority = 0
        elif datetime.now() >= self.critical_start:
            self.priority = CRITICAL_PRIORITY
        else:
            self.priority = 0

    async def _run(self) -> None:
        now = datetime.now()
        if now >= self.trigger_dt:
            # 到达触发时刻才获得执行机会：本次取消，不补单。
            self.state.phase = "done"
            self.state.msg = "自动模式: 错过触发时刻，本次取消"
            log.warning("%s %s（迟到 %.0fms）", self.runtime.venue_label(self.venue),
                        self.state.msg, (now - self.trigger_dt).total_seconds() * 1000)
            self.finish()
            return
        # 每个阶段各调用一次 Operation：Operation 自己判断是否到期、是否已执行过。
        token_at = at_trigger(self.trigger_dt, TOKEN_LEAD)
        result = await self.ops.refresh_token(token_at)
        if result is SKIPPED:
            vid_at = at_trigger(self.trigger_dt, VID_LEAD)
            result = await self.ops.start_vid_pool(vid_at)
            if result is not SKIPPED:
                self._vid_stage(result)
            if self.should_yield():
                return
        else:
            if self.stop_requested:
                # 停止请求可能在获取 Token 期间到达：保留停止状态。
                self.state.phase = "stopped"
                self.state.msg = "自动模式已停止"
            else:
                self._token_stage(result)
            return
        if now < self.trigger_dt - timedelta(seconds=ORDER_LEAD):
            self.state.phase = "critical"
            self.state.msg = (f"临界阶段：{self.critical_text} 起优先调度，"
                              f"等待 {self.plan.trigger_at} 下单")
            return
        # 本次执行的结束状态由 _order() 统一给出，这里不再覆盖。
        await self._order()

    def _token_stage(self, result: dict) -> None:
        self.state.phase = "waiting" if result.get("ok") else "done"
        self.state.msg = ("Token 已捕获" if result.get("ok")
                          else f"Token 刷新失败: {result.get('msg')}")
        log.log(logging.INFO if result.get("ok") else logging.WARNING,
                "%s 自动模式: %s", self.runtime.venue_label(self.venue), self.state.msg)

    def _vid_stage(self, result: dict) -> None:
        log.info("%s 自动模式: 提前启动 VID 池（提前量 %ds）",
                 self.runtime.venue_label(self.venue), VID_LEAD)

    async def _order(self) -> None:
        plan = self.plan
        tag = self.runtime.venue_label(self.venue)
        self.state.phase = "ordering"
        self.state.msg = f"{plan.court_name} 正在下单"
        log.info("%s 自动模式: 等待触发时刻（目标 %s %s-%s）", tag,
                 plan.court_name, plan.target.start, plan.target.end)
        result = await self.ops.reserve(
            self.trigger_at - ORDER_LEAD, plan.target, venue=self.venue,
            date=plan.date, trigger_at=self.trigger_dt, scope="auto",
            should_stop=self.should_yield)
        if result is SKIPPED:
            # 本次计划已被执行或全局去重：正常结束，不补单。
            self.state.phase = "done"
            self.state.msg = "自动模式: 本次计划已执行"
            self.finish()
            return
        if result.get("kind") == "cancelled":
            if self.stop_requested:
                self.state.phase = "stopped"
                self.state.msg = result.get("msg") or "自动模式已停止"
                self.finish(result)
            elif self.paused:
                # 被更高优先级的 ActionTask 抢占：保留任务，待其结束后恢复；
                # 恢复时由 _run() 的触发时刻判断决定是否错过本次计划。
                return
            else:
                # 限流放弃或等待期间已无法发送：本次没有发出请求。
                self.state.phase = "done"
                self.state.msg = (f"自动模式: 本次未发出预约请求"
                                  f"（{result.get('msg') or '已取消'}）")
                self.finish(result)
            return
        self.state.applied.append({
            "court": plan.court_no, "name": plan.court_name, "msg": result.get("msg", ""),
            "result": result.get("kind", "error"),
            "scheduled_at": format_stamp(self.trigger_dt),
            "sent_at": result.get("sent_at") or "",
            "returned_at": result.get("returned_at") or "",
            "elapsed_ms": int(result.get("elapsed_ms") or 0),
            "link_id": result.get("link_id", ""), "order_id": result.get("order_id", ""),
            "confirmed_at": result.get("settled_at", ""),
        })
        log.info("%s 自动模式: 计划触发 %s | 实际下单 %s | 返回 %s | %s",
                 tag, format_stamp(self.trigger_dt), result.get("sent_at") or "未下单",
                 result.get("returned_at") or "",
                 f"{plan.court_name} 下单"
                 f"{'成功' if result.get('ok') else '失败'}: {result.get('msg', '')}")
        self.state.phase = "done"
        self.state.msg = f"结束：{result.get('msg', '')}（目标 {plan.court_name}）"
        self.finish(result)

    def describe(self) -> str:
        phase = AUTO_PHASE.get(self.state.phase, self.state.phase)
        return (f"{self.plan.date} {self.plan.court_name} "
                f"{self.plan.target.start}-{self.plan.target.end}"
                f" · 触发 {self.plan.trigger_at} · 临界 {self.critical_text} · {phase}")
