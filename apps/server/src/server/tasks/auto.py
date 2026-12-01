"""自动预约任务：冻结计划、分阶段短 Operation、临界窗口下单。"""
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


AUTO_PHASE = {
    "init": "初始化", "critical": "临界阶段", "fetching_token": "获取 Token",
    "ordering": "下单中", "waiting": "等待下单", "done": "已结束",
    "stopped": "已停止", "idle": "待启动",
}


class AutoTask(Task):
    """全自动任务：优先级只由时间决定，执行阶段由 run() 按到期顺序推进。

        开放时刻前 CRITICAL_LEAD 秒起进入临界阶段，取得最高优先级并独占调度权：
        期间即使没有可启动的 Operation 也保持最高优先级，其他任务不会获得执行权。
    """

    ORDER_LEAD = 0.2
    CRITICAL_LEAD = 120.0
    CRITICAL_PRIORITY = 110
    NORMAL_PRIORITY = 20

    def __init__(self, runtime, booking, tuning,
                 fetch_token, start_vid_pool, venue: str):
        self.venue = venue
        self.tag = runtime.venue_label(venue)
        super().__init__(f"auto:{venue}", f"{self.tag} 全自动")
        self.runtime = runtime
        self.booking = booking
        self.fetch_token = fetch_token
        self.start_vid_pool = start_vid_pool
        self.state = runtime.jobs.state(venue).auto
        plan = self.state.plan
        assert plan is not None
        self.plan: AutoPlan = plan
        self.trigger_at = plan.trigger_at
        self.trigger_dt = parse_hms(plan.trigger_at)
        self.vid_lead = max(1, int(tuning.vid_pool_lead_sec))
        self.token_lead = max(0, int(tuning.token_refresh_lead_sec))
        self._token_attempted = False
        self._vid_attempted = False

    @property
    def critical_start(self) -> datetime:
        return self.trigger_dt - timedelta(seconds=self.CRITICAL_LEAD)

    def update_priority(self) -> None:
        self.normal_priority = self.NORMAL_PRIORITY
        now = datetime.now()
        if self.completed or self.stop_requested:
            self.priority = 0
        elif now >= self.critical_start:
            self.priority = self.CRITICAL_PRIORITY
            if now < self.trigger_dt:
                self.state.msg = (f"临界阶段：{self.critical_start.strftime('%H:%M:%S')}"
                                  f"–{self.trigger_at} 独占调度")
        else:
            self.priority = self.NORMAL_PRIORITY
            self.state.msg = (f"等待临界阶段（{self.critical_start.strftime('%H:%M:%S')} 起），"
                              f"触发时刻 {self.trigger_at}")

    def run(self) -> None:
        now = datetime.now()
        if now >= self.trigger_dt:
            # 到达触发时刻才获得执行机会：本次取消，不补单。
            self.state.phase = "done"
            self.state.msg = "自动模式: 错过触发时刻，本次取消"
            log.warning("%s %s（迟到 %.0fms）", self.tag, self.state.msg,
                        (now - self.trigger_dt).total_seconds() * 1000)
            self.finish()
            return
        if self._token_due(now):
            if self._start_operation(self._fetch_token(), "自动获取 Token"):
                self._token_attempted = True
        elif self._vid_due(now):
            if self._start_operation(self._start_vid_pool(), "启动 VID 池"):
                self._vid_attempted = True
        elif now >= self.trigger_dt - timedelta(seconds=self.ORDER_LEAD):
            self.state.phase = "waiting"
            self.state.msg = f"等待下单（{self.trigger_dt.strftime('%H:%M:%S.%f')[:-3]}）"
            log.info("%s 自动模式: %s（目标 %s %s-%s）", self.tag, self.state.msg,
                     self.plan.court_name, self.plan.target.start, self.plan.target.end)
            self._start_operation(
                self._order(), f"自动预约 {self.venue} {self.plan.court_name}")
        else:
            # 临界阶段但尚未到任何操作时刻：保持最高优先级，等待下一调度周期。
            self.state.phase = "critical"
            self.state.msg = f"临界阶段：{self.critical_start.strftime('%H:%M:%S')} 起独占调度"

    def _start_operation(self, coroutine, label: str) -> bool:
        """启动阶段 Operation；Operation 仍被占用时本周期跳过，下个周期再试。"""
        try:
            self.runtime.jobs.start_operation(self.id, coroutine, label)
        except RuntimeError as exc:
            log.debug("%s 暂不启动 %s：%s", self.tag, label, exc)
            return False
        return True

    def _token_due(self, now: datetime) -> bool:
        if self._token_attempted or not self.token_lead:
            return False
        due = self.trigger_dt - timedelta(seconds=self.token_lead)
        return now >= due and now < self.trigger_dt - timedelta(seconds=self.ORDER_LEAD)

    def _vid_due(self, now: datetime) -> bool:
        if self._vid_attempted or self.runtime.jobs.vid_running:
            return False
        due = self.trigger_dt - timedelta(seconds=self.vid_lead)
        return now >= due and now < self.trigger_dt - timedelta(seconds=self.ORDER_LEAD)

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

    def describe(self) -> dict:
        return {"description": (
            f"{self.plan.court_name} {self.plan.target.start}-{self.plan.target.end}"
            f" · 触发 {self.trigger_at}"
            f" · 临界 {self.critical_start.strftime('%H:%M:%S')}"
            f" · {AUTO_PHASE.get(self.state.phase, self.state.phase)}")}

    def on_result(self, result: dict) -> None:
        # 下单 Operation 在交接前已经把任务标记为完成；这里只处理异常终止。
        if self.completed or self.stop_requested or result.get("kind") in ("token", "vid"):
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
    task = AutoTask(runtime, booking, tuning, fetch_token, start_vid_pool, venue)
    # 注册即确定优先级：临界阶段内启动的任务直接取得调度权。
    task.update_priority()
    runtime.jobs.register(task)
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
