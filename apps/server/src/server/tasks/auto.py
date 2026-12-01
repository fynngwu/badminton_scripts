"""自动预约任务：冻结计划、分阶段短 Operation、临界窗口下单。"""
from __future__ import annotations

import asyncio
import logging
from datetime import datetime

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
    ORDER_WINDOW = 0.2
    ORDER_PRIORITY = 110
    TOKEN_PRIORITY = 90
    VID_PRIORITY = 85

    def __init__(self, runtime, booking, tuning,
                 fetch_token, start_vid_pool, venue: str):
        super().__init__(f"auto:{venue}")
        self.runtime = runtime
        self.booking = booking
        self.fetch_token = fetch_token
        self.start_vid_pool = start_vid_pool
        self.venue = venue
        self.state = runtime.jobs.state(venue).auto
        self.tag = runtime.venue_label(venue)
        plan = self.state.plan
        assert plan is not None
        self.plan: AutoPlan = plan
        self.trigger_dt = parse_hms(plan.trigger_at)
        self.vid_lead = max(1, int(tuning.vid_pool_lead_sec))
        self.token_lead = max(0, int(tuning.token_refresh_lead_sec))
        self._token_attempted = False
        self._vid_attempted = False

    def update_priority(self) -> None:
        remain = (self.trigger_dt - datetime.now()).total_seconds()
        self.priority = 0
        if remain <= 0:
            self.state.phase = "done"
            self.state.msg = "自动模式: 错过触发时刻，本次取消"
            log.warning("%s %s（迟到 %.0fms）", self.tag, self.state.msg, -remain * 1000)
            self.finish()
        elif remain <= self.ORDER_WINDOW:
            self.priority = self.ORDER_PRIORITY
        elif self.token_lead and not self._token_attempted and remain <= self.token_lead:
            self.priority = self.TOKEN_PRIORITY
        elif not self._vid_attempted and not self.runtime.jobs.vid_running \
                and remain <= self.vid_lead:
            self.priority = self.VID_PRIORITY

    def run(self) -> None:
        self.update_priority()
        if self.priority == 0:
            return
        if self.priority == self.TOKEN_PRIORITY:
            self._token_attempted = True
            self.runtime.jobs.start_operation(self.id, self._fetch_token(), "自动获取 Token")
        elif self.priority == self.VID_PRIORITY:
            self._vid_attempted = True
            self.runtime.jobs.start_operation(self.id, self._start_vid_pool(), "启动 VID 池")
        else:
            self.state.phase = "waiting"
            self.state.msg = f"等待下单（{self.trigger_dt.strftime('%H:%M:%S.%f')[:-3]}）"
            log.info("%s 自动模式: %s（目标 %s %s-%s）", self.tag, self.state.msg,
                     self.plan.court_name, self.plan.target.start, self.plan.target.end)
            self.runtime.jobs.start_operation(
                self.id, self._order(), f"自动预约 {self.venue} {self.plan.court_name}")

    async def _fetch_token(self) -> dict:
        if self.stop_requested:
            return self._stopped_result()
        self.state.phase = "fetching_token"
        self.state.msg = "自动获取 Token 中…"
        log.info("%s 自动模式: 开始提前获取 Token（提前量 %ds）", self.tag, self.token_lead)
        result = await self.fetch_token()
        msg = "Token 已捕获" if result.get("ok") else f"Token 刷新失败: {result.get('msg')}"
        log.log(logging.INFO if result.get("ok") else logging.WARNING, "%s %s", self.tag, msg)
        if not self.stop_requested:
            self.state.phase = "waiting"
            self.state.msg = msg
        return {"ok": bool(result.get("ok")), "kind": "token", "msg": msg}

    async def _start_vid_pool(self) -> dict:
        if self.stop_requested:
            return self._stopped_result()
        log.info("%s 自动模式: 提前启动 VID 池（提前量 %ds）", self.tag, self.vid_lead)
        result = await self.start_vid_pool()
        return {"ok": bool(result.get("ok")), "kind": "vid", "msg": result.get("msg", "")}

    @staticmethod
    def _stopped_result() -> dict:
        return {"ok": False, "kind": "cancelled", "msg": "自动模式已停止：未发出预约请求"}

    async def _order(self) -> dict:
        if self.stop_requested:
            return self._stopped_result()
        plan = self.plan
        venue = self.venue
        tag = self.tag
        started_at = datetime.now()
        self.state.phase = "ordering"
        self.state.msg = f"{plan.court_name} 正在下单"
        vid = await self.booking.vids.acquire()
        if self.stop_requested:
            return self._stopped_result()
        vid_ready_at = datetime.now()
        self.state.msg = f"{plan.court_name} VID 已准备"
        await sleep_until(self.trigger_dt)
        if self.stop_requested:
            return self._stopped_result()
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
            plan.date, plan.court_no, plan.court_name, vid=vid,
            should_stop=lambda: self.stop_requested)
        if result.get("kind") == "cancelled":
            return result
        entry.update(
            sent_at=result.get("sent_at") or "",
            returned_at=result.get("returned_at") or "",
            result=result.get("kind", "error"), msg=result.get("msg", ""),
            elapsed_ms=int(result.get("elapsed_ms") or 0),
            link_id=result["link_id"], order_id=result.get("order_id", ""),
            confirmed_at=result.get("settled_at", ""))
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
        self.state.msg = f"结束：{result['msg']}（目标 {plan.court_name}）"
        self.finish()
        return {**result, "entry": entry}

    def on_result(self, result: dict) -> None:
        if self.stop_requested or self.completed or result.get("kind") in ("token", "vid"):
            return
        msg = result.get("msg") or "Operation 异常"
        self.state.phase = "done"
        self.state.msg = f"自动模式: 异常终止（{msg}）"
        log.error("%s %s", self.tag, self.state.msg)
        self.finish()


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


def stop_auto(runtime, venue: str) -> dict:
    task = runtime.jobs.registered.get(f"auto:{venue}")
    if task is None or task.completed:
        return {"ok": True, "msg": "自动模式已停止"}
    runtime.jobs.request_stop(task.id)
    state = runtime.jobs.state(venue).auto
    state.phase = "stopped"
    state.msg = "已手动停止"
    return {"ok": True, "msg": state.msg}
