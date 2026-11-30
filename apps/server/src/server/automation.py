"""Automatic booking and leak-mode workflows."""
from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta

from server.booking import apply_refresh
from server.structures.job import AutoPlan
from server.structures.state import Runtime
from server.tasks.scheduler import TaskName, job_key
from server.utils.timefmt import format_stamp


log = logging.getLogger("court")


class Automation:
    def __init__(self, runtime: Runtime, booking, tuning,
                 fetch_token, start_vid_pool, stop_vid_pool):
        self.runtime = runtime
        self.booking = booking
        self.tuning = tuning
        self.fetch_token = fetch_token
        self.start_vid_pool = start_vid_pool
        self.stop_vid_pool = stop_vid_pool

    # ── automatic mode ─────────────────────────────────────
    def auto_state(self, venue: str) -> dict:
        state = self.runtime.state(venue).auto
        return {
            "running": self.runtime.jobs.running(job_key(venue, TaskName.AUTO)),
            "phase": state.phase, "msg": state.msg, "applied": state.applied,
        }

    async def start_auto(self, venue: str) -> dict:
        gym = self.runtime.venue(venue)
        if not self.runtime.token:
            return {"ok": False, "msg": "未配置 token"}
        if self.runtime.jobs.running(job_key(venue, TaskName.AUTO)):
            return {"ok": False, "msg": f"{gym.label} 自动模式已在运行"}
        auto = self.runtime.config.auto(venue)
        target = auto.target
        court = gym.court_by_id(target.court_id) if target.selected else None
        if court is None:
            return {"ok": False,
                    "msg": f"{gym.label} 请选择一个目标场地（court_no）后再启动"}
        state = self.runtime.state(venue).auto
        state.phase = "init"
        state.msg = "初始化"
        state.applied = []
        state.plan = AutoPlan(
            venue=venue, venue_name=gym.name, target=target,
            date=self.runtime.target_date(venue),
            trigger_at=auto.trigger_at, court_no=court.no, court_name=court.name)
        self.runtime.jobs.start(job_key(venue, TaskName.AUTO), self._auto_loop(venue))
        return {"ok": True}

    async def stop_auto(self, venue: str):
        if not self.runtime.jobs.running(job_key(venue, TaskName.AUTO)):
            return
        await self.runtime.jobs.stop(job_key(venue, TaskName.AUTO))
        state = self.runtime.state(venue).auto
        state.phase = "stopped"
        state.msg = "已手动停止"

    async def _auto_loop(self, venue: str):
        state = self.runtime.state(venue).auto
        plan = state.plan
        assert plan is not None
        tag = self.runtime.venue_label(venue)

        def record(entry: dict) -> None:
            state.applied.append(entry)

        try:
            slot_start, slot_end = plan.target.start, plan.target.end
            save_dt = self._parse_hms(plan.trigger_at)

            if datetime.now() < save_dt:
                lead = max(0, int(self.tuning.token_refresh_lead_sec))
                refresh_dt = save_dt - timedelta(seconds=lead)
                if datetime.now() < refresh_dt:
                    state.phase = "waiting_token"
                    state.msg = f"等待自动刷新 Token（{refresh_dt.strftime('%H:%M:%S')}）"
                    log.info("%s 自动模式: Token 将在 %s 自动刷新",
                             tag, refresh_dt.strftime('%H:%M:%S'))
                    await self._sleep_until(refresh_dt)
                state.phase = "fetching_token"
                state.msg = "自动获取 Token 中…"
                log.info("%s 自动模式: 触发前 %ds，开始自动获取 Token", tag, lead)
                result = await self.fetch_token()
                if result.get("ok"):
                    log.info("%s 自动模式: ✅ Token 已捕获 (%s)", tag,
                             result.get("token_preview", ""))
                    state.msg = f"Token 已捕获（{result.get('token_preview', '')}）"
                else:
                    log.warning("%s 自动模式: ⚠ Token 刷新失败: %s",
                                tag, result.get("msg"))
                    state.msg = f"Token 刷新失败: {result.get('msg')}"
            else:
                log.info("%s 自动模式: 已过触发时间，跳过自动刷新 Token", tag)

            if not self.vid_running:
                lead = max(1, int(self.tuning.vid_pool_lead_sec))
                vid_dt = save_dt - timedelta(seconds=lead)
                if datetime.now() < vid_dt:
                    state.msg = f"等待启动 VID（{vid_dt.strftime('%H:%M:%S')}）"
                    log.info("%s 自动模式: 等待 %s 启动 VID（提前 %ds）",
                             tag, vid_dt.strftime('%H:%M:%S'), lead)
                    await self._sleep_until(vid_dt)
                log.info("%s 自动模式: 启动 VID 池（提前 %ds）", tag, lead)
                await self.start_vid_pool()
            else:
                log.info("%s 自动模式: VID 池已在运行，跳过启动", tag)

            state.phase = "waiting"
            state.msg = f"等待下单（{save_dt.strftime('%H:%M:%S.%f')[:-3]}）"
            log.info("%s 自动模式: 等待下单 %s（目标 %s %s-%s）",
                     tag, save_dt.strftime("%H:%M:%S.%f")[:-3],
                     plan.court_name, slot_start, slot_end)
            await self._sleep_until(save_dt)

            state.phase = "ordering"
            state.msg = f"{plan.court_name} 正在下单"
            log.info("%s 自动模式: 已到触发时刻，向 %s 提交唯一一次预约",
                     tag, plan.court_name)
            entry = {
                "court": plan.court_no, "name": plan.court_name, "msg": "",
                "result": "pending", "scheduled_at": format_stamp(save_dt),
                "sent_at": "", "returned_at": "", "confirmed_at": "",
                "elapsed_ms": 0,
            }
            order = self.booking.begin_order(
                "auto", venue, plan.court_no, plan.date,
                slot_start, slot_end, entry, plan=plan)
            record(entry)
            if order is None:
                kind = "error"
                current = self.booking.current_order
                if current.phase == "unconfirmed":
                    self.booking.start_verify(current)
                msg = f"{self.runtime.venue_label(current.venue)} 已有下单任务在提交，本次未执行"
                entry.update(result=kind, msg=msg)
                await self.booking.publish_order_result(
                    venue, plan.court_no, plan.court_name,
                    plan.date, kind, msg)
            else:
                kind, msg, outcome = await self.booking.place_order(order)
                entry.update(result=kind, msg=msg)
                await self.booking.publish_order_result(
                    venue, plan.court_no, plan.court_name,
                    plan.date, kind, msg, outcome)
            log.info("%s 自动模式: %s 下单%s: %s", tag, plan.court_name,
                     "成功" if kind == "ok" else "失败", msg)

        except asyncio.CancelledError:
            log.info("%s 自动模式: 被取消", tag)
            raise
        except Exception as exc:
            log.exception("%s 自动模式异常: %s", tag, exc)
        finally:
            if self.vid_running and not any(
                    self.runtime.jobs.running(job_key(v, TaskName.AUTO)) and v != venue
                    for v in self.runtime.venues):
                log.info("%s 自动模式: 结束，停止 VID 池", tag)
                await self.stop_vid_pool()
            state.phase = "done"
            state.msg = (
                f"结束：{'✅ 成功' if state.applied and state.applied[0]['result'] == 'ok' else '❌ 未成功'}"
                f"（目标 {plan.court_name}）")

    @property
    def vid_running(self) -> bool:
        return self.runtime.jobs.running(TaskName.VID)

    # ── leak mode ──────────────────────────────────────────
    @staticmethod
    def _leak_dates(now: datetime | None = None) -> list[str]:
        now = now or datetime.now()
        days = 2 if now.hour >= 20 else 1
        return [d.isoformat() for i in range(days + 1)
                if (d := now.date() + timedelta(days=i)).weekday() in (1, 3)]

    @staticmethod
    def _leak_slot(date: str, *, now: datetime | None = None) -> list[tuple[str, str]]:
        """从日期与当前时刻推导候选时段；是否可用由本次查询结果判断。"""
        now = now or datetime.now()
        slots: list[tuple[str, str]] = []
        for minute in range(18 * 60, 20 * 60 + 1, 30):
            start = f"{minute // 60:02d}:{minute % 60:02d}"
            dt = datetime.fromisoformat(f"{date}T{start}")
            if dt <= now:
                continue
            end = (dt + timedelta(hours=2)).strftime("%H:%M")
            slots.append((start, end))
        return slots

    def _leak_paused(self, now: datetime | None = None) -> bool:
        current = (now or datetime.now()).strftime("%H:%M")
        return self.tuning.leak_pause_start <= current < self.tuning.leak_pause_end

    def _leak_query_budget(self, now: datetime) -> float:
        if self._leak_paused(now):
            return 0.0
        pause_start = datetime.fromisoformat(
            f"{now.date()}T{self.tuning.leak_pause_start}")
        if now < pause_start:
            return min(4.0, max(0.0, (pause_start - now).total_seconds() - 0.1))
        return 4.0

    def leak_state(self, venue: str) -> dict:
        state = self.runtime.state(venue)
        return {"running": self.runtime.jobs.running(job_key(venue, TaskName.LEAK)),
                "msg": state.leak.msg, "dates": self._leak_dates(),
                "paused": self._leak_paused()}

    async def start_leak(self, venue: str) -> dict:
        gym = self.runtime.venue(venue)
        if not gym.supports_leak:
            return {"ok": False, "msg": f"{gym.label} 不支持检漏模式"}
        if self.runtime.jobs.running(job_key(venue, TaskName.LEAK)):
            return {"ok": True}
        if not gym.courts:
            return {"ok": False, "msg": f"请先配置 {gym.name} 的场地"}
        state = self.runtime.state(venue).leak
        state.msg = "等待检查"
        state.pool = [court.no for court in gym.courts.values()][:10]
        log.info("%s 检漏模式已启动", gym.label)
        self.runtime.jobs.start(job_key(venue, TaskName.LEAK), self._leak_loop(venue))
        return {"ok": True}

    async def stop_leak(self, venue: str):
        await self.runtime.jobs.stop(job_key(venue, TaskName.LEAK))
        state = self.runtime.state(venue).leak
        state.msg = "已停止"
        if state.found and state.found.get("result") == "pending":
            state.found.update(
                result="cancelled", confirmed_at=format_stamp(),
                msg="检漏停止，下单任务取消")
        if state.found:
            await self.runtime.bus.publish("leak.found", state.found)

    async def _leak_loop(self, venue: str):
        state = self.runtime.state(venue).leak
        paused = False
        try:
            while True:
                if state.found and state.found.get("result") == "ok":
                    return
                now = datetime.now()
                if self._leak_paused(now):
                    state.msg = (f"每日暂停 {self.tuning.leak_pause_start}–"
                                  f"{self.tuning.leak_pause_end}")
                    if not paused:
                        log.info("%s 检漏: %s", self.runtime.venue_label(venue),
                                 state.msg)
                    paused = True
                    await asyncio.sleep(self.tuning.leak_interval)
                    continue
                if paused:
                    log.info("%s 检漏: 每日暂停结束，恢复检查",
                             self.runtime.venue_label(venue))
                    paused = False
                orders = None
                current = self.booking.current_order
                if current is not None and current.phase == "unconfirmed":
                    state.msg = "正在核对上一笔未确认订单"
                    status = await self.booking.refresh_and_status(current)
                    if status == "unknown":
                        state.msg = "上一笔订单结果未确认，等待订单查询恢复"
                        await asyncio.sleep(30)
                        continue
                    orders = self.booking.orders_state()
                    if current.scope == "leak":
                        if status == "created":
                            return
                        state.msg = "上一笔订单已确认未产生，恢复检查"
                        log.info("%s 检漏复核：确认未产生订单，恢复检查",
                                 self.runtime.venue_label(venue))
                    else:
                        state.msg = "其他模式未确认订单已核对，恢复检查"
                        log.info("%s 检漏复核：其他模式订单核对完成（%s）",
                                 self.runtime.venue_label(venue), status)

                dates = [d for d in self._leak_dates(now)
                         if datetime.fromisoformat(d + "T20:00") > now]
                if (not dates or self.booking.reserve_inflight
                        or self.booking.refresh_state(venue)["running"]):
                    state.msg = "等待目标日期或其他任务结束"
                    await asyncio.sleep(self.tuning.leak_interval)
                    continue
                if self._leak_query_budget(datetime.now()) < 4.0:
                    await asyncio.sleep(self.tuning.leak_interval)
                    continue
                if orders is None:
                    state.msg = "正在核对有效订单"
                    orders = await self.booking.refresh_orders()
                if self._leak_paused():
                    continue
                if not orders.get("ok"):
                    state.msg = f"订单查询失败，等待恢复：{orders.get('msg')}"
                    await asyncio.sleep(30)
                    continue
                booked = self.booking.booked_dates_in(venue)
                dates = [d for d in dates if d not in booked]
                if not dates:
                    state.msg = "目标日期已有预约，等待订单变化"
                    await asyncio.sleep(self.tuning.leak_interval)
                    continue
                date = dates[state.cursor % len(dates)]
                state.cursor += 1
                state.msg = f"正在检查 {date}"
                state.scanning = True
                delay = self.tuning.leak_interval
                try:
                    gym = self.runtime.venue(venue)
                    for no in state.pool:
                        if self.booking.reserve_inflight:
                            break
                        budget = self._leak_query_budget(datetime.now())
                        if budget < 4.0:
                            break
                        court = gym.court(no)
                        if court is None:
                            continue
                        result = await self.booking.query_court(
                            venue, court, date, budget, quiet=True)
                        live = apply_refresh(
                            self.runtime, venue, court.id, court.no, result, date)
                        if live is None:
                            state.msg = "场地配置已变化，查询结果已丢弃"
                            break
                        court = live
                        if self._leak_paused():
                            break
                        if not result.get("ok"):
                            state.msg = (
                                f"查询失败，等待重试：{result.get('error', '未知错误')}")
                            log.warning("%s 检漏 %s %s",
                                        self.runtime.venue_label(venue), date,
                                        state.msg)
                            if result.get("auth_fail") or "鉴权失败" in str(result.get("error", "")):
                                state.msg = "鉴权失败，正在自动获取 Token"
                                token_result = await self.fetch_token()
                                state.msg = (
                                    "已取得 Token，下一轮重新鉴权" if token_result.get("ok")
                                    else f"Token 恢复失败：{token_result['msg']}")
                            delay = 30
                            break
                        slot = self._leak_slot(date)
                        block = gym.booking_rules().block
                        start, end = next(
                            ((s, e) for s, e in slot
                             if court.available(date, s, e, block)),
                            ("", ""))
                        if not start:
                            continue
                        if self.booking.reserve_inflight:
                            state.msg = (
                                f"发现 {date} {court.name} {start}-{end}，"
                                f"但已有下单任务，本轮不重复提交")
                            log.info("%s 检漏: %s", self.runtime.venue_label(venue),
                                     state.msg)
                            break
                        record = {
                            "found_at": format_stamp(), "court": court.no,
                            "name": court.name, "date": date, "start": start,
                            "end": end, "sent_at": "", "returned_at": "",
                            "confirmed_at": "", "result": "pending",
                            "elapsed_ms": 0,
                        }
                        state.msg = (
                            f"发现 {date} {court.name} {start}-{end}，正在自动预约")
                        log.info("%s 检漏发现：%s %s %s-%s",
                                 self.runtime.venue_label(venue), date,
                                 court.name, start, end)
                        order = self.booking.begin_order(
                            "leak", venue, court.no, date, start, end, record)
                        if order is None:
                            record.update(result="cancelled",
                                          msg="已有下单任务，本次不提交")
                            state.found = record
                            await self.runtime.bus.publish("leak.found", record)
                            break
                        state.found = record
                        log.info("%s 检漏下单：%s",
                                 self.runtime.venue_label(venue), court.name)
                        kind, msg, outcome = await self.booking.place_order(order)
                        record.update(result=kind, msg=msg)
                        await self.booking.publish_order_result(
                            venue, court.no, court.name, date, kind, msg, outcome)
                        await self.runtime.bus.publish("leak.found", record)
                        if kind == "ok":
                            return
                        if kind == "uncertain":
                            state.msg = (
                                "预约结果不明确，订单核对失败，等待下一轮复核")
                            delay = 30
                        else:
                            state.msg = f"预约未成功，继续检漏：{msg}"
                        log.warning("%s 检漏预约失败：%s，耗时%dms：%s",
                                    self.runtime.venue_label(venue), court.name,
                                    record.get("elapsed_ms", 0), msg)
                        break
                    else:
                        state.msg = f"{date} 本轮检查结束"
                finally:
                    state.scanning = False
                    if (state.found
                            and state.found.get("result") == "pending"):
                        state.found.update(
                            result="cancelled", confirmed_at=format_stamp(),
                            msg="检漏停止，下单任务取消")
                await asyncio.sleep(delay)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            state.msg = f"检漏异常：{exc}"
            log.exception("%s 检漏异常", self.runtime.venue_label(venue))

    @staticmethod
    def _parse_hms(text: str) -> datetime:
        parsed = datetime.strptime(
            text, "%H:%M:%S.%f" if "." in text else "%H:%M:%S")
        return datetime.now().replace(
            hour=parsed.hour, minute=parsed.minute,
            second=parsed.second, microsecond=parsed.microsecond)

    @staticmethod
    async def _sleep_until(target: datetime):
        while True:
            remain = (target - datetime.now()).total_seconds()
            if remain <= 0:
                return
            await asyncio.sleep(min(remain, 0.5))
