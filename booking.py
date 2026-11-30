"""Court refresh, manual booking, order coordination and order history."""
from __future__ import annotations

import asyncio
import logging
import random
import time
from datetime import datetime
from typing import Callable

from reservation_api import (
    BASE_URL, classify_order_reply, get_cffi_session, get_order_once,
    is_auth_fail, limited_get, save_order_once,
)
from state import (
    CurrentOrder, Court, Runtime, format_stamp, hm_minutes, hhmm, job_key,
)

log = logging.getLogger("court")


class Booking:
    """Owns refresh cache, the single current order and the order list."""

    ORDER_CONFIRM_GRACE = 10.0

    def __init__(self, runtime: Runtime, vids, tuning, fetch_token: Callable):
        self.runtime = runtime
        self.vids = vids
        self.tuning = tuning
        self.fetch_token = fetch_token
        self.current_order: CurrentOrder | None = None
        self.orders: list[dict] = []
        self.orders_error = "尚未查询"
        self._orders_lock = asyncio.Lock()

    # ── refresh ──────────────────────────────────────────────
    def refresh_state(self, venue: str) -> dict:
        state = self.runtime.state(venue)
        return {"running": self.runtime.jobs.running(job_key(venue, "refresh")),
                "date": state.refresh_date}

    async def start_refresh(self, venue: str, date: str | None = None) -> dict:
        gym = self.runtime.gym(venue)
        date = date or self.runtime.target_date(venue)
        if self.runtime.state(venue).leak_scanning:
            return {"ok": False, "msg": f"{gym.label} 正在检漏查询，请稍后刷新"}
        if not self.runtime.token:
            return {"ok": False, "msg": "未配置 token"}
        if self.runtime.jobs.running(job_key(venue, "refresh")):
            return {"ok": True}
        pool = list(gym.courts)
        random.shuffle(pool)
        if not pool:
            return {"ok": False, "msg": f"config.toml 未配置 {gym.name} 的场地"}
        self.runtime.schedules = {
            key: value for key, value in self.runtime.schedules.items()
            if key[:2] != (venue, date)}
        await self.runtime.bus.publish("refresh.reset", {"venue": venue, "date": date})
        state = self.runtime.state(venue)
        state.refresh_date = date
        self.runtime.jobs.start(
            job_key(venue, "refresh"), self._refresh_task(venue, pool, date))
        return {"ok": True, "total": len(pool)}

    async def stop_refresh(self, venue: str):
        await self.runtime.jobs.stop(job_key(venue, "refresh"))

    async def _refresh_task(self, venue: str, pool: list[Court], date: str):
        try:
            await self._refresh_probe_then_fanout(
                self.runtime.gym(venue), venue, pool, date)
        finally:
            await self.runtime.bus.publish("refresh.done", {
                "venue": venue, "date": date,
                "ts": datetime.now().strftime("%H:%M:%S")})

    async def _refresh_probe_then_fanout(self, gym, venue: str,
                                         pool: list[Court], date: str):
        probe, rest = pool[0], pool[1:]
        max_tries = max(1, int(self.tuning.probe_max_tries))
        backoff = max(0.0, float(self.tuning.probe_backoff))
        recovered = False
        for attempt in range(1, max_tries + 1):
            started = time.monotonic()
            result = await get_order_once(
                gym.id, gym.name, probe, date, self.runtime.token,
                self.runtime.config.user_id)
            if result.get("ok"):
                await self.publish_refresh(venue, probe, result, date)
                await asyncio.gather(*(
                    self.refresh_one(gym, venue, court, date) for court in rest))
                return
            elapsed_ms = (time.monotonic() - started) * 1000
            log.warning(
                "%s 探测 %s 失败 (%d/%d, %.0fms): %s", gym.label, probe.name,
                attempt, max_tries, elapsed_ms, result.get("error", ""))
            if result.get("auth_fail") and not recovered:
                recovered = True
                token_result = await self.fetch_token()
                log.info(
                    "%s 探测恢复凭证: %s", gym.label, token_result["msg"])
            if backoff > 0:
                await asyncio.sleep(backoff)
        log.warning(
            "%s 探测 %s %d 次全部失败，放弃本次刷新",
            gym.label, probe.name, max_tries)
        await self.publish_refresh(venue, probe, {
            "ok": False, "error": f"探测 {max_tries} 次全部失败"}, date)

    async def refresh_one(self, gym, venue: str, court: Court, date: str,
                          timeout: float | None = None, *, publish: bool = True,
                          quiet: bool = False):
        try:
            query = get_order_once(
                gym.id, gym.name, court, date, self.runtime.token,
                self.runtime.config.user_id, quiet=quiet)
            result = await asyncio.wait_for(query, timeout) if timeout else await query
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            if not quiet:
                log.warning(
                    "%s 刷新 %s 失败: %s", gym.label, court.name, exc)
            result = {"ok": False, "error": str(exc)}
        if publish:
            await self.publish_refresh(venue, court, result, date)
        return court, result

    async def publish_refresh(self, venue: str, court: Court, result: dict,
                              date: str):
        gym = self.runtime.gym(venue)
        event = {
            "venue": venue, "gym": gym.name, "date": date,
            "court": court.no, "name": court.name,
            "ok": bool(result.get("ok")),
            "ts": datetime.now().strftime("%H:%M:%S"),
        }
        if result.get("ok"):
            event["avail"] = result["avail"]
            event["blocks"] = [
                {key: value for key, value in block.items()
                 if key not in ("customerCode", "customerTel")}
                for block in result["blocks"]
            ]
            self.runtime.schedules[(venue, date, court.no)] = event
            if len(self.runtime.schedules) > 400:
                self.runtime.schedules.pop(next(iter(self.runtime.schedules)))
            if result.get("rules"):
                self.runtime.state(venue).rules = result["rules"]
            free = [slot for slot, status in event["avail"].items() if str(status) == "1"]
            log.info(
                "%s 刷新 %s：%s", gym.label, court.name,
                "有空场（%s）" % ", ".join(sorted(free)) if free else "无空场")
        else:
            event["error"] = result.get("error", "查询失败")
            log.warning(
                "%s 刷新 %s：查询失败（%s）", gym.label, court.name, event["error"])
        await self.runtime.bus.publish("refresh.result", event)

    # ── manual booking ───────────────────────────────────────
    @property
    def reserve_inflight(self) -> bool:
        return self.current_order is not None

    def order_state(self) -> dict:
        order = self.current_order
        if order is None:
            return {"busy": False}
        return {"busy": True, "venue": order.venue, "scope": order.scope,
                "court": order.court.no, "name": order.court.name,
                "date": order.date, "start": order.start, "end": order.end,
                "phase": order.phase}

    def _orphan_orders(self) -> list[dict]:
        order = self.current_order
        if order is None or order.venue in self.runtime.config.venues:
            return []
        return [{"venue": order.venue, "scope": order.scope, "phase": order.phase,
                 "date": order.date, "court": order.court.no,
                 "msg": "场馆已从配置中移除，订单核对完成后自动释放"}]

    def _blocked_by_previous_order(self) -> dict | None:
        order = self.current_order
        if order is not None and order.phase == "unconfirmed":
            self.start_verify(order)
            return {"accepted": False, "kind": "warn",
                    "label": "⚠ 订单结果未确认",
                    "msg": (f"{self.runtime.venue_label(order.venue)} 上一笔订单结果未确认，"
                            f"正在核对；确认前不会提交新订单")}
        if order is not None:
            return {"accepted": False, "kind": "warn",
                    "label": "⏳ 已有下单任务",
                    "msg": f"{self.runtime.venue_label(order.venue)} 正在提交订单，请稍后"}
        return None

    def start_verify(self, order: CurrentOrder) -> None:
        try:
            self.runtime.jobs.start(
                job_key(order.venue, "verify"), self._verify_previous(order))
        except RuntimeError:
            pass

    async def _verify_previous(self, order: CurrentOrder) -> None:
        try:
            await self.refresh_and_status(order)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log.warning(
                "%s 核对未确认订单失败: %s",
                self.runtime.venue_label(order.venue), exc)

    async def reserve(self, venue: str, court_no: str, start: str, end: str,
                      date: str | None = None) -> dict:
        gym = self.runtime.gym(venue)
        date = date or self.runtime.target_date(venue)
        if not self.runtime.token:
            return {"accepted": False, "kind": "err",
                    "label": "❌ 未配置 Token", "msg": "请先保存或获取 Token"}
        invalid = self._check_slot(gym, date, court_no, start, end)
        if invalid:
            return {"accepted": False, "kind": "err",
                    "label": "❌ 无法预约", "msg": invalid}
        court = gym.court(court_no)
        slot_key = job_key(venue, ("reserve", date, court.no, start, end))
        if self.runtime.jobs.running(slot_key):
            return {"accepted": False, "kind": "warn",
                    "label": "⏳ 该时段已在提交", "msg": "同一时段已有请求在飞"}
        blocked = self._blocked_by_previous_order()
        if blocked:
            return blocked
        order = self.begin_order("manual", venue, court, date, start, end)
        if order is None:
            return {"accepted": False, "kind": "warn",
                    "label": "⏳ 已有下单任务", "msg": "已有下单任务正在提交，请稍后"}
        try:
            self.runtime.jobs.start(slot_key, self._reserve_worker(order))
        except Exception:
            self.release_order(order)
            raise
        return {"accepted": True, "venue": venue, "gym": gym.name,
                "court": court.no, "name": court.name,
                "start": start, "end": end, "date": date}

    def _check_slot(self, gym, date: str, court_no: str, start: str,
                    end: str) -> str | None:
        court = gym.court(court_no)
        if court is None:
            return f"{gym.label} 没有场地 {court_no!r}"
        rules = self.runtime.rules(gym.category)
        begin, finish = rules.open_minutes()
        start_min, end_min = hm_minutes(start), hm_minutes(end)
        if start_min is None or end_min is None:
            return "时段格式必须是 HH:MM"
        if not (begin <= start_min < end_min <= finish) or start_min % rules.block or end_min % rules.block:
            return (f"{gym.label} 可预约时段为 {hhmm(begin)}–{hhmm(finish)}，"
                    f"按 {rules.block} 分钟为单位")
        if end_min - start_min > rules.max_minutes:
            return f"{gym.label} 单笔最长 {rules.max_minutes // 60} 小时"
        if date < datetime.now().strftime("%Y-%m-%d"):
            return "不能预约过去的日期"
        return None

    def begin_order(self, scope: str, venue: str, court: Court, date: str,
                    start: str, end: str,
                    record: dict | None = None) -> CurrentOrder | None:
        """Create the global current order. Synchronous: no await before assignment."""
        if self.current_order is not None:
            return None
        order = CurrentOrder(scope=scope, venue=venue, date=date, court=court,
                             start=start, end=end, record=record)
        self.current_order = order
        return order

    def release_order(self, order: CurrentOrder) -> None:
        if self.current_order is order:
            self.current_order = None

    async def try_order(self, order: CurrentOrder, *,
                        announce: bool = False) -> tuple[str, str, dict]:
        started = datetime.now()
        try:
            if announce and order.record is not None:
                await self.runtime.bus.publish("leak.found", order.record)
            vid = await self.vids.acquire()
            order.phase = "sending"
            order.sent_at = format_stamp()
            reply = await self._save_order(
                vid, order.venue, order.court, order.date,
                order.start, order.end, self.runtime.token)
            order.returned_at = str(reply.get("returned_at") or format_stamp())
            if reply.get("sent_at"):
                order.sent_at = str(reply["sent_at"])
        except asyncio.CancelledError:
            if order.phase == "preparing":
                self.release_order(order)
                if order.record is not None:
                    order.record.update(result="cancelled", msg="下单任务已取消",
                                        confirmed_at="")
            else:
                order.phase = "unconfirmed"
                order.returned_at = order.returned_at or format_stamp()
                if order.record is not None:
                    order.record.update(result="uncertain",
                                        sent_at=order.sent_at,
                                        returned_at=order.returned_at,
                                        confirmed_at="",
                                        msg="下单请求已取消，结果未确认")
            raise
        except Exception as exc:
            tag = f"{self.runtime.venue_label(order.venue)} {order.court.name}"
            if order.phase == "sending":
                log.warning("下单结果异常 %s: %s", tag, exc)
                order.phase = "unconfirmed"
                order.returned_at = order.returned_at or format_stamp()
                kind, msg = "uncertain", f"下单请求结果未确认: {exc}"
            else:
                log.warning("下单准备失败 %s: %s", tag, exc)
                self.release_order(order)
                kind, msg = "error", f"下单准备失败: {exc}"
            return kind, msg, {
                "sent_at": order.sent_at if kind == "uncertain" else "",
                "returned_at": order.returned_at if kind == "uncertain" else "",
                "elapsed_ms": int((datetime.now() - started).total_seconds() * 1000),
                "code": None, "msg": msg,
            }
        kind, label = classify_order_reply(reply)
        if kind == "uncertain":
            order.phase = "unconfirmed"
        else:
            order.phase = "result"
            self.release_order(order)
        return kind, str(reply.get("msg") or label), {
            "sent_at": order.sent_at,
            "returned_at": order.returned_at,
            "elapsed_ms": int(reply.get("elapsed_ms") or
                              (datetime.now() - started).total_seconds() * 1000),
            "code": reply.get("code"),
            "msg": reply.get("msg"),
        }

    async def place_order(self, order: CurrentOrder, *,
                          announce: bool = False) -> tuple[str, str, dict]:
        kind, msg, outcome = await self.try_order(order, announce=announce)
        if kind == "uncertain":
            kind, msg = await self.resolve_uncertain(order, msg)
        self.record_outcome(order, kind, msg, outcome)
        return kind, msg, outcome

    async def resolve_uncertain(self, order: CurrentOrder,
                                msg: str) -> tuple[str, str]:
        status = await self.refresh_and_status(order)
        if status == "created":
            return "ok", "订单已确认"
        if status == "none":
            return "error", "确认未产生订单"
        return "uncertain", f"结果不明确且订单核对失败：{msg}"

    def record_outcome(self, order: CurrentOrder, kind: str,
                       msg: str, outcome: dict) -> None:
        if order.record is None:
            return
        sent_at = str(outcome.get("sent_at") or "")
        returned_at = str(outcome.get("returned_at") or "")
        order.record.update(
            sent_at=sent_at, returned_at=returned_at, result=kind, msg=msg,
            confirmed_at=returned_at if kind != "uncertain" and returned_at else "",
            elapsed_ms=int(outcome.get("elapsed_ms") or 0) if kind != "uncertain" else 0,
        )
        if order.scope == "leak":
            state = self.runtime.state(order.venue)
            state.leak_found = order.record
            if kind == "ok":
                state.leak_msg = (f"预约成功：{order.date} {order.court.name} "
                                  f"{order.start}-{order.end}，检漏已停止")

    async def _reserve_worker(self, order: CurrentOrder):
        try:
            kind, msg, result = await self.try_order(order)
            self.record_outcome(order, kind, msg, result)
            await self.publish_order_result(
                order.venue, order.court, order.date, kind, msg, result)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log.exception("reserve worker 异常: %s", exc)
            await self.publish_order_result(
                order.venue, order.court, order.date, "error", str(exc))

    def _order_matches(self, order: dict, venue: str, date: str, court: Court,
                       start: str, end: str) -> bool:
        gym = self.runtime.config.venues.get(venue)
        if gym is None:
            return False
        name = str(order.get("court") or "")
        same_court = (str(order.get("court_id") or "") == court.id
                      or name == court.name
                      or name.startswith(f"{court.no}号"))
        return (str(order.get("gym_id") or "") == gym.id
                and order.get("date") == date and order.get("start") == start
                and order.get("end") == end and same_court)

    async def _save_order(self, vid, venue: str, court: Court, date: str,
                          start: str, end: str, token: str) -> dict:
        gym = self.runtime.gym(venue)
        return await save_order_once(
            vid=vid, venue_id=gym.id, venue_name=gym.name, court=court, date=date,
            start=start, end=end, token=token,
            user_id=self.runtime.config.user_id,
            customer_id=self.runtime.config.customer_id,
            customer_name=self.runtime.config.customer_name,
            customer_tel=self.runtime.config.customer_tel,
        )

    async def publish_order_result(self, venue: str, court: Court, date: str,
                                   kind: str, msg: str,
                                   result: dict | None = None):
        labels = {"ok": "✅ 预约成功", "busy": "⚠ 系统繁忙",
                  "uncertain": "⚠ 结果不明确，正在核对订单",
                  "error": "❌ 下单失败"}
        await self.runtime.bus.publish("order.result", {
            "venue": venue, "gym": self.runtime.venue_label(venue),
            "date": date, "court": court.no, "name": court.name,
            "kind": kind, "label": labels.get(kind, "❌ 下单失败"),
            "msg": msg, "code": (result or {}).get("code"),
            "ts": datetime.now().strftime("%H:%M:%S"),
        })

    # ── orders ──────────────────────────────────────────────
    def orders_state(self):
        return {"ok": not self.orders_error, "msg": self.orders_error,
                "orders": list(self.orders)}

    def booked_dates_in(self, venue: str) -> set[str]:
        gym = self.runtime.config.venues.get(venue)
        if gym is None or self.orders_error:
            return set()
        return {order["date"] for order in self.orders if order["gym_id"] == gym.id}

    async def _order_api(self, endpoint, *, method="GET", params=None,
                         payload=None, recover=True):
        url = BASE_URL + "/api/blade-app/qywx/" + endpoint
        for attempt in range(2 if recover else 1):
            token = self.runtime.token
            if not token:
                if recover and attempt == 0:
                    log.warning(
                        "订单查询 %s 无有效 Token，自动获取 Token…", endpoint)
                    if (await self.fetch_token()).get("ok"):
                        continue
                raise RuntimeError("未取得有效 Token")
            query = {**(params or {}), "userid": self.runtime.config.user_id,
                     "token": token}
            if method == "GET":
                response = await limited_get(url, params=query, quiet=True)
            else:
                kwargs = {"params": query}
                if payload is not None:
                    kwargs["json"] = payload
                response = await get_cffi_session().post(url, **kwargs)
            try:
                result = response.json()
            except ValueError:
                result = {}
            if not isinstance(result, dict):
                raise RuntimeError("订单接口响应格式异常")
            if response.status_code in (401, 403) or is_auth_fail(result):
                if recover and attempt == 0:
                    log.warning(
                        "订单查询 %s 鉴权失败：HTTP %d | code=%s | msg=%s，自动获取 Token…",
                        endpoint, response.status_code, result.get("code"),
                        result.get("msg", ""))
                    if (await self.fetch_token()).get("ok"):
                        continue
                raise RuntimeError("订单接口鉴权失败")
            if response.status_code != 200 or result.get("success") is not True:
                raise RuntimeError(
                    f"订单接口失败（HTTP {response.status_code}）："
                    f"{result.get('msg', '未知错误')}")
            return result.get("data")
        raise RuntimeError("Token 恢复后仍无法查询订单")

    @staticmethod
    def _active_order(row):
        return (str(row.get("status")) == "2"
                and str(row.get("isDeleted")) == "0" and not row.get("cancelTime"))

    async def _read_orders(self):
        rows = []
        page = 1
        while True:
            data = await self._order_api("getOrderPageListByParam", params={
                "current": page, "size": 20, "status": 2,
                "date": int(time.time() * 1000)})
            if not isinstance(data, dict) or not isinstance(data.get("records"), list):
                raise RuntimeError("订单列表格式异常")
            for row in data["records"]:
                if self._active_order(row):
                    rows.append({
                        "id": str(row["id"]), "date": row["orderDate"][:10],
                        "start": row["startTime"][11:16], "end": row["endTime"][11:16],
                        "gym_id": str(row["gymId"]), "gym": row.get("gymName") or "",
                        "court": row.get("groundName") or "",
                        "court_id": str(row.get("groundId") or ""),
                    })
            if page >= int(data["pages"]):
                break
            page += 1
        self.orders = sorted(rows, key=lambda order: (order["date"], order["start"]))
        self.orders_error = ""

    def _settle_from_orders(self) -> CurrentOrder | None:
        order = self.current_order
        if order is None or order.phase != "unconfirmed":
            return None
        if order.venue not in self.runtime.config.venues:
            created = any(
                (row.get("date"), row.get("start"), row.get("end")) ==
                (order.date, order.start, order.end)
                and str(row.get("court") or "") == order.court.name
                for row in self.orders)
            status = "created" if created else "none"
            order.result = status
            self.current_order = None
            log.warning(
                "[系统] %s 已被删除，订单核对%s后释放",
                order.venue, "成功" if created else "未产生")
            self._apply_order_result(order, status)
            return order
        if any(self._order_matches(row, order.venue, order.date, order.court,
                                   order.start, order.end) for row in self.orders):
            status = "created"
        else:
            now = datetime.now()
            if order.first_empty_at is None:
                order.first_empty_at = now
            if (now - order.first_empty_at).total_seconds() < self.ORDER_CONFIRM_GRACE:
                return None
            status = "none"
        order.result = status
        self.current_order = None
        self._apply_order_result(order, status)
        return order

    def _apply_order_result(self, order: CurrentOrder, status: str) -> None:
        created = status == "created"
        log.info(
            "%s 订单核对完成：%s",
            f"{self.runtime.venue_label(order.venue)} {order.court.name}",
            "已创建" if created else "未创建")
        if order.record is not None:
            order.record.update(
                result="ok" if created else "error",
                msg="订单已确认" if created else "确认未产生订单",
                confirmed_at=format_stamp(),
                elapsed_ms=int((datetime.now() - order.attempt_at).total_seconds() * 1000),
            )
        state = self.runtime.state(order.venue)
        if order.scope == "auto":
            state.auto.msg = (f"结束：{'✅ 成功' if created else '❌ 未成功'}"
                              f"（目标 {order.court.name}）")
        if order.scope == "leak" and created:
            state.leak_msg = (f"预约成功：{order.date} {order.court.name} "
                              f"{order.start}-{order.end}，检漏已停止")

    async def refresh_and_status(self, order: CurrentOrder) -> str:
        await self.refresh_orders()
        if self.current_order is order:
            return "unknown"
        return order.result or "unknown"

    async def publish_order_state(self):
        if self._orphan_orders():
            log.warning(
                "[系统] 在途订单所属场馆已不在配置中，订单核对完成后释放")
        await self.runtime.bus.publish("order.state", self.order_state())

    async def refresh_orders(self):
        settled = None
        async with self._orders_lock:
            try:
                await self._read_orders()
            except Exception as exc:
                self.orders_error = str(exc)
                log.warning("订单查询失败: %s", self.orders_error)
            else:
                settled = self._settle_from_orders()
            result = self.orders_state()
        await self.runtime.bus.publish("orders.updated", result)
        if settled is not None and settled.scope == "leak" and settled.record is not None:
            await self.runtime.bus.publish("leak.found", settled.record)
        await self.publish_order_state()
        return result

    async def cancel_order(self, order_id):
        async with self._orders_lock:
            try:
                await self._read_orders()
                order = next((row for row in self.orders if row["id"] == order_id), None)
                if not order:
                    raise RuntimeError("该订单已不存在或不可取消")
                detail = await self._order_api(
                    "getOrderDetailByParam", method="POST",
                    params={"orderId": order_id})
                if (not isinstance(detail, dict) or str(detail.get("id")) != order_id
                        or not self._active_order(detail)):
                    raise RuntimeError("订单状态已变化，请刷新")
                payload = {
                    **detail, "status": 6,
                    "appointmentTime":
                        f"{order['date'].replace('-', '/')} {order['start']}-{order['end']}",
                }
                await self._order_api(
                    "operatOrder", method="POST", payload=payload, recover=False)
            except Exception as exc:
                return {"ok": False, "msg": f"取消未确认：{exc}；请刷新订单核对"}
            try:
                await self._read_orders()
            except Exception as exc:
                self.orders_error = str(exc)
            await self.runtime.bus.publish("orders.updated", self.orders_state())
            log.info("取消预约成功")
            return {"ok": True, "msg": "取消预约成功",
                    "orders_state": self.orders_state()}
