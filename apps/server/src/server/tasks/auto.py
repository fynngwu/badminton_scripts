"""AutoTask：时间驱动的全自动预约，目标为计划快照中唯一指定的场地。"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta

from server.operations import Operations, SKIPPED
from server.structures.job import AutoPlan
from server.structures.state import Runtime
from server.tasks.task import (
    FINISH_FAILED, FINISH_MISSED, FINISH_SKIPPED, FINISH_STOPPED, FINISH_SUCCESS, Task,
)
from server.utils.timefmt import format_stamp

log = logging.getLogger("court")

# 临界阶段：触发时刻前两分钟取得 50 优先级；ActionTask（100）仍可抢占。
CRITICAL_LEAD = 120.0
CRITICAL_PRIORITY = 50
# VID 池在触发时刻前启动的提前量。
VID_LEAD = 30
# 下单准备与发送之间的余量：VID 须在此前就绪；间隔不足时等待后发送。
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
            self.finish(reason=FINISH_MISSED)
            return
        if self.stop_requested:
            self._stop()
            return
        # 每个阶段各调用一次 Operation：Operation 自己判断是否到期、是否已执行过。
        outcome = await self.ops.refresh_token(at_trigger(self.trigger_dt, TOKEN_LEAD))
        if outcome is not SKIPPED and not self._token_stage(outcome):
            return
        # 停止请求可能在任何等待之后到达：先结束，再判断是否只是被抢占。
        if self.stop_requested:
            self._stop()
            return
        if self.should_yield():
            return
        vid = await self.ops.start_vid_pool(at_trigger(self.trigger_dt, VID_LEAD))
        if vid is not SKIPPED:
            log.info("%s 自动模式: 提前启动 VID 池（提前量 %ds）",
                     self.runtime.venue_label(self.venue), VID_LEAD)
        if self.stop_requested:
            self._stop()
            return
        if self.should_yield():
            return
        if datetime.now() < self.trigger_dt - timedelta(seconds=ORDER_LEAD):
            self.state.phase = "critical"
            self.state.msg = (f"临界阶段：{self.critical_text} 起优先调度，"
                              f"等待 {self.plan.trigger_at} 下单")
            return
        # 本次执行的结束状态由 _order() 统一给出，这里不再覆盖。
        await self._order()

    def _stop(self, msg: str = "自动模式已停止", result=None) -> None:
        self.state.phase = "stopped"
        self.state.msg = msg
        self.finish(result, reason=FINISH_STOPPED)

    def _token_stage(self, result: dict) -> bool:
        """Token 阶段的结果：返回任务是否继续。没有可用 Token 时结束任务。"""
        tag = self.runtime.venue_label(self.venue)
        if result.get("ok"):
            self.state.phase = "waiting"
            self.state.msg = "Token 已捕获"
            log.info("%s 自动模式: Token 已捕获", tag)
            return True
        if not self.runtime.token:
            self.state.phase = "done"
            self.state.msg = f"Token 刷新失败：{result.get('msg')}"
            log.warning("%s 自动模式: %s；本次计划结束", tag, self.state.msg)
            self.finish(reason=FINISH_FAILED)
            return False
        # 仍有旧 Token：记录警告并继续计划，到点仍按现有 Token 下单。
        self.state.phase = "waiting"
        self.state.msg = f"Token 刷新失败（沿用现有 Token）：{result.get('msg')}"
        log.warning("%s 自动模式: %s", tag, self.state.msg)
        return True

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
            # 同一操作已执行过：操作已跳过，不补单。
            self.state.phase = "done"
            self.state.msg = "自动模式: 操作已跳过（本次计划已执行）"
            self.finish(reason=FINISH_SKIPPED)
            return
        if result.get("kind") == "cancelled":
            if self.stop_requested:
                self._stop(result.get("msg") or "自动模式已停止", result)
            elif self.paused:
                # 被更高优先级的 ActionTask 抢占：本次没有发出请求，Operation 已恢复
                # 时间戳；恢复后 _run() 重新判断触发时刻，仍可真正执行本次计划。
                return
            else:
                # 限流等待期间被停止：本次没有发出请求，Operation 已恢复时间戳。
                self.state.phase = "done"
                self.state.msg = (f"自动模式: 本次未发出预约请求"
                                  f"（{result.get('msg') or '已取消'}）")
                self.finish(result, reason=FINISH_SKIPPED)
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
        self.finish(result,
                    reason=FINISH_SUCCESS if result.get("ok") else FINISH_FAILED)

    def describe(self) -> str:
        phase = AUTO_PHASE.get(self.state.phase, self.state.phase)
        return (f"{self.plan.date} {self.plan.court_name} "
                f"{self.plan.target.start}-{self.plan.target.end}"
                f" · 触发 {self.plan.trigger_at} · 临界 {self.critical_text} · {phase}")
