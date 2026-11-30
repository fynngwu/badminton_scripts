"""自动预约任务：冻结计划、临界窗口提权、唯一 Operation 下单。"""
from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta

from server.structures.job import AutoPlan, Task
from server.structures.state import Runtime
from server.utils.timefmt import format_stamp

log = logging.getLogger("court")


def parse_hms(text: str) -> datetime:
    parsed = datetime.strptime(
        text, "%H:%M:%S.%f" if "." in text else "%H:%M:%S")
    return datetime.now().replace(
        hour=parsed.hour, minute=parsed.minute,
        second=parsed.second, microsecond=parsed.microsecond)


async def sleep_until(target: datetime) -> None:
    while True:
        remain = (target - datetime.now()).total_seconds()
        if remain <= 0:
            return
        await asyncio.sleep(min(remain, 0.5))


class AutoTask(Task):
    def __init__(self, runtime: Runtime, booking, tuning,
                 fetch_token, start_vid_pool, venue: str,
                 auto_critical_window: float = 300.0):
        super().__init__(f"auto:{venue}")
        self.runtime = runtime
        self.booking = booking
        self.tuning = tuning
        self.fetch_token = fetch_token
        self.start_vid_pool = start_vid_pool
        self.venue = venue
        self.auto_critical_window = auto_critical_window
        self.state = runtime.state(venue).auto
        self.tag = runtime.venue_label(venue)
        plan = self.state.plan
        assert plan is not None
        self.plan: AutoPlan = plan
        self.trigger_dt = parse_hms(plan.trigger_at)
        self.vid_deadline = self.trigger_dt - timedelta(
            seconds=max(1, int(self.tuning.vid_pool_lead_sec)))
        self.token_deadline = self.trigger_dt - timedelta(
            seconds=max(0, int(self.tuning.token_refresh_lead_sec)))
        self._token_warned = False
        self._token_captured = False
        self._vid_started = False
        self._ordering = False
        self._done = False
        self._expired = datetime.now() >= self.trigger_dt

    def update_priority(self) -> None:
        if self._ordering or self._done:
            self.priority = 0
            return
        now = datetime.now()
        # 触发后保留短暂宽限期，让被 Operation 阻塞的任务仍可启动并记录迟到
        late_grace = 1.0
        if now >= self.trigger_dt + timedelta(seconds=late_grace):
            self.priority = 0
            return
        remain = (self.trigger_dt - now).total_seconds()
        if remain > self.auto_critical_window:
            self.priority = 0
            return
        self.priority = 90
        if not self._token_warned:
            self._token_warned = True
            log.info("%s 自动模式: Token 主动获取与按需鉴权恢复原则冲突，"
                     "保留既有性能行为（触发前主动获取 Token）", self.tag)
        if not self._vid_started and now >= self.vid_deadline:
            self._vid_started = True
            self.state.msg = "启动 VID 池"
            log.info("%s 自动模式: 启动 VID 池（提前 %ds）", self.tag,
                     max(1, int(self.tuning.vid_pool_lead_sec)))
            if not self.runtime.jobs.start_operation(
                    self.id, self.start_vid_pool(), label=f"启动 VID 池 {self.venue}"):
                log.info("%s 自动模式: Operation 占用，跳过 VID 池启动", self.tag)
                self._vid_started = False
        if now >= self.token_deadline and not self._token_captured:
            self._capture_token()

    def _capture_token(self) -> None:
        self._token_captured = True
        self.state.phase = "fetching_token"
        self.state.msg = "自动获取 Token 中…"
        lead = max(0, int(self.tuning.token_refresh_lead_sec))
        log.info("%s 自动模式: 触发前 %ds，开始自动获取 Token", self.tag, lead)

        async def operation():
            result = await self.fetch_token()
            if result.get("ok"):
                log.info("%s 自动模式: ✅ Token 已捕获 (%s)", self.tag,
                         result.get("token_preview", ""))
                self.state.msg = f"Token 已捕获（{result.get('token_preview', '')}）"
            else:
                log.warning("%s 自动模式: ⚠ Token 刷新失败: %s", self.tag,
                            result.get("msg"))
                self.state.msg = f"Token 刷新失败: {result.get('msg')}"
            return result

        if not self.runtime.jobs.start_operation(
                self.id, operation(), label=f"自动获取 Token {self.venue}"):
            self._token_captured = False

    def run(self) -> None:
        remain = (self.trigger_dt - datetime.now()).total_seconds()
        if self._expired or self._ordering or self._done or remain > 0.2:
            return
        self._ordering = True
        late = remain < 0
        self.state.phase = "waiting"
        self.state.msg = f"等待下单（{self.trigger_dt.strftime('%H:%M:%S.%f')[:-3]}）"
        log.info("%s 自动模式: 等待下单 %s（目标 %s %s-%s）", self.tag,
                 self.trigger_dt.strftime("%H:%M:%S.%f")[:-3],
                 self.plan.court_name, self.plan.target.start, self.plan.target.end)
        if late:
            log.warning("%s 自动模式: 迟到 %.0fms 触发下单（Operation 占用错过时刻，"
                        "沿用现有语义继续下单）", self.tag, -remain * 1000)
        self.state.phase = "ordering"
        self.state.msg = f"{self.plan.court_name} 正在下单"
        plan = self.plan
        venue = self.venue
        tag = self.tag
        started_at = datetime.now()

        async def operation():
            await sleep_until(self.trigger_dt)
            entry = {
                "court": plan.court_no, "name": plan.court_name, "msg": "",
                "result": "pending", "scheduled_at": format_stamp(self.trigger_dt),
                "sent_at": "", "returned_at": "", "confirmed_at": "",
                "elapsed_ms": 0,
            }
            log.info("%s 自动模式: 已到触发时刻，向 %s 提交唯一一次预约",
                     tag, plan.court_name)
            order = self.booking.begin_order(
                "auto", venue, plan.court_no, plan.date,
                plan.target.start, plan.target.end, entry, plan=plan)
            self.state.applied.append(entry)
            if order is None:
                current = self.booking.current_order
                if current is not None and current.phase == "unconfirmed":
                    status = await self.booking.refresh_and_status(current)
                    kind = "error"
                    msg = (f"{self.runtime.venue_label(current.venue)} "
                           f"上一笔订单未确认，已核对：{status}；本次未执行")
                else:
                    kind = "error"
                    msg = "已有下单任务在提交，本次未执行"
                entry.update(result=kind, msg=msg)
                await self.booking.publish_order_result(
                    venue, plan.court_no, plan.court_name, plan.date, kind, msg)
            else:
                kind, msg, outcome = await self.booking.place_order(order)
                entry.update(result=kind, msg=msg)
                await self.booking.publish_order_result(
                    venue, plan.court_no, plan.court_name,
                    plan.date, kind, msg, outcome)
            sent_at = entry.get("sent_at") or ""
            drift_ms = ""
            if sent_at:
                try:
                    drift_ms = (datetime.strptime(sent_at, "%Y-%m-%d %H:%M:%S.%f")
                                - self.trigger_dt).total_seconds() * 1000
                except ValueError:
                    pass
            log.info("%s 自动模式: 计划触发 %s | Operation 占用 %s | "
                     "实际下单 %s | 返回 %s | 触发偏差 %sms | %s",
                     tag, format_stamp(self.trigger_dt), format_stamp(started_at),
                     sent_at or "未下单", entry.get("returned_at") or "",
                     f"{drift_ms:.0f}" if drift_ms != "" else "N/A",
                     f"{plan.court_name} 下单{'成功' if kind == 'ok' else '失败'}: {msg}")
            self.state.phase = "done"
            self.state.msg = (
                f"结束：{'✅ 成功' if kind == 'ok' else '❌ 未成功'}"
                f"（目标 {plan.court_name}）")
            self._ordering = False
            self._done = True
            self.priority = 0
            self.runtime.jobs.unregister(self.id)
            return {"ok": kind == "ok", "kind": kind, "msg": msg,
                    "entry": entry}

        if not self.runtime.jobs.start_operation(
                self.id, operation(), label=f"自动预约 {venue} {plan.court_name}"):
            self._ordering = False
