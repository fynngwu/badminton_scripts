"""AutoTask：时间驱动的全自动预约，目标为计划快照中唯一指定的场地。"""

from __future__ import annotations

import logging
import time
from datetime import datetime, timedelta

from server.operations import SKIPPED, Operations
from server.structures.job import AutoPlan
from server.structures.state import Runtime
from server.tasks.task import (FINISH_FAILED, FINISH_MISSED, FINISH_STOPPED,
                               FINISH_SUCCESS, Task)
from server.utils.timefmt import format_stamp

log = logging.getLogger("court")

# 临界阶段：触发时刻前十五分钟取得 50 优先级，排在检漏查询之前；
# 窗口较长时检漏充分让渡，45s 探测时旧 Token 通常已过期，触发鉴权恢复。
CRITICAL_LEAD = 900.0
CRITICAL_PRIORITY = 50
# VID 池在触发时刻前启动的提前量。
VID_LEAD = 30
# 下单准备与发送之间的余量；限流不足时等待后发送。
ORDER_LEAD = 0.2
# 下单前只读探测的提前量：用一次场地刷新验证 Token，并预留 VID 池准备时间。
TOKEN_LEAD = 45

AUTO_PHASE = {
    "init": "初始化", "critical": "临界阶段", "waiting": "等待下单",
    "ordering": "下单中", "done": "已结束", "stopped": "已停止", "idle": "待启动",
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
    """全自动任务：优先级只由时间决定，每次执行推进本次计划已到期的阶段。"""

    def __init__(self, runtime: Runtime, ops: Operations, plan: AutoPlan):
        venue = plan.venue
        super().__init__(f"auto:{venue}", f"{runtime.venue_label(venue)} 全自动", ops)
        self.runtime = runtime
        self.venue = venue
        self.plan = plan
        self.state = runtime.job_states[venue].auto
        self.trigger_dt = parse_hms(plan.trigger_at)
        self.trigger_at = at_trigger(self.trigger_dt)
        self._vid_started = False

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
        tag = self.runtime.venue_label(self.venue)
        if self.stop_requested:
            self._stop()
            return
        if datetime.now() >= self.trigger_dt:
            # 到达触发时刻才获得执行机会：本次取消，不补单。
            self.state.phase = "done"
            self.state.msg = "自动模式: 错过触发时刻，本次取消"
            log.warning("%s %s（迟到 %.0fms）", tag, self.state.msg,
                        (datetime.now() - self.trigger_dt).total_seconds() * 1000)
            self.finish(reason=FINISH_MISSED)
            return
        if time.time() >= at_trigger(self.trigger_dt, TOKEN_LEAD):
            # 只读探测先行：鉴权失效在这里恢复，避免在下单时刻才发现。
            probe = await self.ops.refresh_courts(
                at_trigger(self.trigger_dt, TOKEN_LEAD), self.venue, self.plan.date)
            if probe is not SKIPPED and not probe.get("ok"):
                log.warning("%s 自动模式: 下单前探测失败：%s",
                            tag, probe.get("msg"))
        self.state.phase = "waiting"
        vid = await self.ops.start_vid_pool(
            at_trigger(self.trigger_dt, VID_LEAD))
        if vid is not SKIPPED and vid.get("started"):
            self._vid_started = True
            log.info("%s 自动模式: VID 池已启动", tag)
        if time.time() < self.trigger_at - ORDER_LEAD:
            # 尚未到达下单时刻：本次执行到此结束，临界阶段由优先级保证优先调度。
            self.state.phase = "critical"
            self.state.msg = (f"临界阶段：{self.critical_text} 起优先调度，"
                              f"等待 {self.plan.trigger_at} 下单")
            return
        await self._order()

    async def cleanup(self) -> None:
        if self._vid_started:
            await self.ops.stop_vid_pool(time.time())
            self._vid_started = False
            log.info("%s 自动模式结束: VID 池已关闭",
                     self.runtime.venue_label(self.venue))

    def _stop(self, msg: str = "自动模式已停止", result=None) -> None:
        self.state.phase = "stopped"
        self.state.msg = msg
        self.finish(result, reason=FINISH_STOPPED)

    async def _order(self) -> None:
        plan = self.plan
        tag = self.runtime.venue_label(self.venue)
        self.state.phase = "ordering"
        self.state.msg = f"{plan.court_name} 正在下单"
        log.info("%s 自动模式: 等待触发时刻（目标 %s %s-%s）", tag,
                 plan.court_name, plan.target.start, plan.target.end)
        result = await self.ops.reserve(
            self.trigger_at - ORDER_LEAD, plan.target, venue=self.venue,
            date=plan.date, trigger_at=self.trigger_dt, scope="auto")
        self.state.applied.append({
            "court": plan.court_no, "name": plan.court_name, "msg": result.get("msg", ""),
            "result": result.get("kind", "error"),
            "scheduled_at": format_stamp(self.trigger_dt),
            "sent_at": result.get("sent_at") or "",
            "returned_at": result.get("returned_at") or "",
            "elapsed_ms": int(result.get("elapsed_ms") or 0),
            "link_id": result.get("link_id", ""), "order_id": result.get("order_id", ""),
        })
        status = "成功" if result.get("ok") else "失败"
        log.log(logging.INFO if result.get("ok") else logging.WARNING,
                "%s 自动模式: 计划触发 %s | 实际下单 %s | 返回 %s | %s",
                 tag, format_stamp(self.trigger_dt), result.get("sent_at") or "未下单",
                 result.get("returned_at") or "",
                 f"{plan.court_name} 下单"
                 f"{status}: {result.get('msg', '')}")
        self.state.phase = "done"
        self.state.msg = f"结束：{result.get('msg', '')}（目标 {plan.court_name}）"
        self.finish(result, reason=FINISH_SUCCESS if result.get("ok") else
                    FINISH_FAILED)
