"""自动预约任务：冻结计划、临界窗口提权、唯一 Operation 下单。"""
from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta

from server.structures.job import AutoPlan, Task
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
    def __init__(self, runtime, booking, tuning,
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
        self.state = runtime.jobs.state(venue).auto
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
        if self._expired or datetime.now() >= self.trigger_dt:
            if not self.stop_requested:
                self.state.phase = "done"
                self.state.msg = "自动模式: 错过触发时刻，本次取消"
                log.warning("%s %s", self.tag, self.state.msg)
                self._done = True
                self.runtime.jobs.request_stop(self.id)
            self.priority = 0
            return
        remain = (self.trigger_dt - datetime.now()).total_seconds()
        if remain > self.auto_critical_window:
            self.priority = 0
            return
        self.priority = 90
        if not self._token_warned:
            self._token_warned = True
            log.info("%s 自动模式: Token 主动获取与按需鉴权恢复原则冲突，"
                     "保留既有性能行为（触发前主动获取 Token）", self.tag)

    def run(self) -> None:
        remain = (self.trigger_dt - datetime.now()).total_seconds()
        if remain < 0:
            msg = "自动模式: 错过触发时刻，本次取消"
            self.state.phase = "done"
            self.state.msg = msg
            log.warning("%s %s（迟到 %.0fms）", self.tag, msg, -remain * 1000)
            self._done = True
            self.priority = 0
            self.runtime.jobs.request_stop(self.id)
            return
        if self._expired or self._ordering or self._done or remain > 0.2:
            return
        self._ordering = True
        self.state.phase = "waiting"
        self.state.msg = f"等待下单（{self.trigger_dt.strftime('%H:%M:%S.%f')[:-3]}）"
        log.info("%s 自动模式: 等待下单 %s（目标 %s %s-%s）", self.tag,
                 self.trigger_dt.strftime("%H:%M:%S.%f")[:-3],
                 self.plan.court_name, self.plan.target.start, self.plan.target.end)
        self.state.phase = "ordering"
        self.state.msg = f"{self.plan.court_name} 正在下单"
        plan = self.plan
        venue = self.venue
        tag = self.tag
        started_at = datetime.now()

        async def operation():
            if not self.runtime.jobs.vid_running and datetime.now() >= self.vid_deadline:
                self.state.msg = "启动 VID 池"
                log.info("%s 自动模式: 启动 VID 池（提前 %ds）", self.tag,
                         max(1, int(self.tuning.vid_pool_lead_sec)))
                await self.start_vid_pool()
                self._vid_started = True
            if datetime.now() >= self.token_deadline and not self._token_captured:
                self._token_captured = True
                self.state.phase = "fetching_token"
                self.state.msg = "自动获取 Token 中…"
                lead = max(0, int(self.tuning.token_refresh_lead_sec))
                log.info("%s 自动模式: 触发前 %ds，开始自动获取 Token", self.tag, lead)
                token_result = await self.fetch_token()
                if token_result.get("ok"):
                    log.info("%s 自动模式: ✅ Token 已捕获 (%s)", self.tag,
                             token_result.get("token_preview", ""))
                    self.state.msg = (
                        f"Token 已捕获（{token_result.get('token_preview', '')}）")
                else:
                    log.warning("%s 自动模式: ⚠ Token 刷新失败: %s", self.tag,
                                token_result.get("msg"))
                    self.state.msg = f"Token 刷新失败: {token_result.get('msg')}"
            vid = await self.booking.vids.acquire()
            vid_ready_at = datetime.now()
            self.state.msg = f"{plan.court_name} VID 已准备"
            await sleep_until(self.trigger_dt)
            entry = {
                "court": plan.court_no, "name": plan.court_name, "msg": "",
                "result": "pending", "scheduled_at": format_stamp(self.trigger_dt),
                "sent_at": "", "returned_at": "", "confirmed_at": "",
                "elapsed_ms": 0,
            }
            log.info("%s 自动模式: 已到触发时刻，向 %s 提交唯一一次预约",
                     tag, plan.court_name)
            result = await self.booking.reserve_target(
                "auto", venue, plan.venue_name, plan.target,
                plan.date, plan.target.start, plan.target.end,
                plan.court_no, plan.court_name, plan=plan, vid=vid,
                link_id=f"{self.id}:{started_at.isoformat(timespec='milliseconds')}")
            entry.update(
                sent_at=result.get("sent_at") or "",
                returned_at=result.get("returned_at") or "",
                result=result.get("kind", "error"), msg=result.get("msg", ""),
                elapsed_ms=int(result.get("elapsed_ms") or 0))
            self.state.applied.append(entry)
            sent_at = entry["sent_at"]
            drift_ms = ""
            if sent_at:
                try:
                    drift_ms = (datetime.strptime(sent_at, "%Y-%m-%d %H:%M:%S.%f")
                                - self.trigger_dt).total_seconds() * 1000
                except ValueError:
                    pass
            log.info("%s 自动模式: 计划触发 %s | Operation 占用 %s | "
                     "VID 准备完成 %s | 实际下单 %s | 返回 %s | 触发偏差 %sms | %s",
                     tag, format_stamp(self.trigger_dt), format_stamp(started_at),
                     format_stamp(vid_ready_at), sent_at or "未下单",
                     entry["returned_at"] or "",
                     f"{drift_ms:.0f}" if drift_ms != "" else "N/A",
                     f"{plan.court_name} 下单"
                     f"{'成功' if result.get('ok') else '失败'}: {result.get('msg', '')}")
            self.state.phase = "done"
            self.state.msg = (
                f"结束：{'✅ 成功' if result.get('ok') else '❌ 未成功'}"
                f"（目标 {plan.court_name}）")
            self._ordering = False
            self._done = True
            self.priority = 0
            self.runtime.jobs.request_stop(self.id)
            return {"ok": bool(result.get("ok")), "kind": result.get("kind"),
                    "msg": result.get("msg"), "entry": entry}

        if not self.runtime.jobs.start_operation(
                self.id, operation(), label=f"自动预约 {venue} {plan.court_name}"):
            self._ordering = False

    def on_result(self, result: dict) -> None:
        if self._done or self.stop_requested:
            return
        msg = result.get("msg") or "Operation 异常"
        self.state.phase = "done"
        self.state.msg = f"自动模式: 下单异常终止（{msg}）"
        log.error("%s %s", self.tag, self.state.msg)
        self._done = True
        self.priority = 0
        self.runtime.jobs.request_stop(self.id)


def start_auto(runtime, booking, tuning, fetch_token, start_vid_pool, venue: str) -> dict:
    gym = runtime.venue(venue)
    if not runtime.token:
        return {"ok": False, "msg": "未配置 token"}
    task_id = f"auto:{venue}"
    if task_id in runtime.jobs.registered:
        return {"ok": False, "msg": f"{gym.label} 自动模式已在运行"}
    auto = runtime.config.auto(venue)
    target = auto.target
    court = gym.court_by_id(target.court_id) if target.selected else None
    if court is None:
        return {"ok": False,
                "msg": f"{gym.label} 请选择一个目标场地（court_no）后再启动"}
    state = runtime.jobs.state(venue).auto
    state.phase = "init"
    state.msg = "初始化"
    state.applied = []
    state.plan = AutoPlan(
        venue=venue, venue_name=gym.name, target=target,
        date=runtime.target_date(venue),
        trigger_at=auto.trigger_at, court_no=court.no, court_name=court.name)
    runtime.jobs.register(AutoTask(
        runtime, booking, tuning, fetch_token, start_vid_pool, venue))
    return {"ok": True}


def auto_state(runtime, venue: str) -> dict:
    state = runtime.jobs.state(venue).auto
    return {
        "running": f"auto:{venue}" in runtime.jobs.registered,
        "phase": state.phase, "msg": state.msg, "applied": state.applied,
    }


def stop_auto(runtime, venue: str) -> None:
    runtime.jobs.request_stop(f"auto:{venue}")
    state = runtime.jobs.state(venue).auto
    state.phase = "stopped"
    state.msg = "已手动停止"
