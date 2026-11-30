"""Court query, manual booking coordination and order history."""
from __future__ import annotations

import asyncio
import logging
import time
from datetime import datetime

from server.utils.http import (
    BASE_URL, classify_order_reply, get_cffi_session, get_order_once,
    is_auth_fail, limited_get, save_order_once,
)
from server.structures.common import ReservationTarget
from server.structures.order import Order, OrderAttempt
from server.structures.state import Runtime
from server.structures.venue import Court, Venue
from server.utils.timefmt import format_stamp


log = logging.getLogger("court")


def apply_refresh(runtime: Runtime, venue_key: str, court_id: str,
                  court_no: str, result: dict, date: str) -> Court | None:
    """把查询结果落地到当前场馆的当前场地。

    查询期间配置可能热重载；只有场馆 ID 与场地 ID 都未变化时才写结果，
    避免过期查询污染新场地数据。返回落地到的当前 Court，过期时返回 None。
    """
    gym = runtime.venues.get(venue_key)
    court = gym.court(court_no) if gym else None
    if gym is None or court is None or gym.id != result.get("venue_id") \
            or court.id != result.get("court_id"):
        return None
    if not result.get("ok"):
        court.clear(date)
        return court
    court.update(date, result["avail"], result["blocks"])
    if result.get("rules"):
        gym.rules = result["rules"]
    return court


class Booking:
    """Owns order coordination and the order list; venues live in Runtime."""

    ORDER_CONFIRM_GRACE = 10.0

    def __init__(self, runtime: Runtime, vids, tuning, fetch_token):
        self.runtime = runtime
        self.vids = vids
        self.tuning = tuning
        self.fetch_token = fetch_token
        self.current_order: OrderAttempt | None = None
        self.orders: list[Order] = []
        self.orders_error = "尚未查询"
        self._orders_lock = asyncio.Lock()

    # ── refresh ──────────────────────────────────────────────
    async def refresh_one(self, venue: str, court: Court, date: str,
                          timeout: float | None = None, *, publish: bool = True,
                          quiet: bool = False):
        result = await self.query_court(venue, court, date, timeout, quiet=quiet)
        live = apply_refresh(
            self.runtime, venue, court.id, court.no, result, date)
        if live is None:
            if publish:
                await self.publish_refresh_error(
                    venue, court, date, "场地配置已变化，查询结果已丢弃")
            return court, result
        if publish:
            if result.get("ok"):
                await self.publish_refresh(venue, live, date)
            else:
                await self.publish_refresh_error(
                    venue, live, date, str(result.get("error") or "查询失败"))
        return live, result

    async def query_court(self, venue: str, court: Court, date: str,
                          timeout: float | None = None, *,
                          quiet: bool = False) -> dict:
        gym = self.runtime.venue(venue)
        try:
            query = get_order_once(
                gym.id, gym.name, court.id, court.name, date,
                self.runtime.token, self.runtime.config.user.id, quiet=quiet)
            result = await asyncio.wait_for(query, timeout) if timeout else await query
            result["venue_id"] = gym.id
            result["court_id"] = court.id
            return result
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            if not quiet:
                log.warning("%s 刷新 %s 失败: %s", gym.label, court.name, exc)
            return {"ok": False, "error": str(exc),
                    "venue_id": gym.id, "court_id": court.id}

    async def probe(self, venue: str, date: str, proxy: str = "") -> dict:
        """One probe against the first court in the RefreshTask pool snapshot."""
        gym = self.runtime.venue(venue)
        pool = [gym.court(no) for no in self.runtime.jobs.state(venue).refresh.pool]
        pool = [court for court in pool if court is not None]
        if not pool:
            return {"ok": False, "attempt": 1, "venue": venue, "date": date,
                    "msg": "刷新池为空"}
        court = pool[0]
        result = await get_order_once(
            gym.id, gym.name, court.id, court.name, date,
            self.runtime.token, self.runtime.config.user.id)
        result["venue_id"] = gym.id
        result["court_id"] = court.id
        if not result.get("ok") and result.get("auth_fail"):
            token_result = await self.fetch_token()
            log.info("%s 探测恢复凭证: %s", gym.label, token_result["msg"])
        if result.get("ok"):
            live = apply_refresh(
                self.runtime, venue, court.id, court.no, result, date)
            if live is not None:
                await self.publish_refresh(venue, live, date)
                return {"ok": True, "attempt": 1, "venue": venue, "date": date}
            return {"ok": False, "attempt": 1, "venue": venue, "date": date,
                    "msg": "场地配置已变化，探测结果已丢弃"}
        return {"ok": False, "attempt": 1, "venue": venue, "date": date,
                "error": result.get("error") or "探测失败"}

    async def refresh_courts(self, venue: str, date: str,
                             court_nos: list[str]) -> dict:
        """Refresh the given courts concurrently within the caller's Operation."""
        gym = self.runtime.venue(venue)
        pool = [gym.court(no) for no in court_nos]
        pool = [court for court in pool if court is not None]
        if not pool:
            return {"ok": False, "venue": venue, "date": date, "total": 0,
                    "refreshed": 0, "msg": "刷新池为空"}
        results = await asyncio.gather(*(
            self.refresh_one(venue, court, date) for court in pool))
        refreshed = sum(
            1 for live, result in results
            if result.get("ok") and live is not None)
        return {"ok": True, "venue": venue, "date": date,
                "total": len(pool), "refreshed": refreshed}

    async def publish_refresh(self, venue: str, court: Court, date: str) -> None:
        gym = self.runtime.venue(venue)
        event = court.to_event(venue, gym.name, date)
        free = court.available_slots(date)
        log.info(
            "%s 刷新 %s：%s", gym.label, court.name,
            "有空场（%s）" % ", ".join(free) if free else "无空场")
        await self.runtime.bus.publish("refresh.result", event)

    async def publish_refresh_error(self, venue: str, court: Court, date: str,
                                    error: str) -> None:
        gym = self.runtime.venue(venue)
        await self.runtime.bus.publish("refresh.result", {
            "venue": venue, "gym": gym.name, "date": date,
            "court": court.no, "name": court.name,
            "ok": False, "ts": datetime.now().strftime("%H:%M:%S"),
            "error": error,
        })
        log.warning("%s 刷新 %s：查询失败（%s）", gym.label, court.name, error)

    # ── manual booking ───────────────────────────────────────
    def order_state(self) -> dict:
        order = self.current_order
        if order is None:
            return {"busy": False}
        return {"busy": True, "venue": order.venue, "scope": order.scope,
                "court": order.court_no, "name": order.court_name,
                "date": order.date, "start": order.target.start,
                "end": order.target.end, "phase": order.phase}

    async def reserve(self, venue: str, court_no: str, start: str, end: str,
                      date: str | None = None) -> dict:
        from server.tasks.manual import ManualTask, manual_task_id
        from server.structures.job import ManualPlan

        gym = self.runtime.venue(venue)
        date = date or self.runtime.target_date(venue)
        if not self.runtime.token:
            return {"accepted": False, "kind": "err",
                    "label": "❌ 未配置 Token", "msg": "请先保存或获取 Token"}
        invalid = self._check_slot(gym, date, court_no, start, end)
        if invalid:
            return {"accepted": False, "kind": "err",
                    "label": "❌ 无法预约", "msg": invalid}
        court = gym.court(court_no)
        if court is None:
            return {"accepted": False, "kind": "err",
                    "label": "❌ 无法预约", "msg": f"{gym.label} 没有场地 {court_no!r}"}
        plan = ManualPlan(venue, court.no, court.name, date, start, end)
        task_id = manual_task_id(plan)
        if task_id in self.runtime.jobs.registered:
            return {"accepted": False, "kind": "warn",
                    "label": "⏳ 该时段已在提交", "msg": "同一时段已有请求在飞"}
        self.runtime.jobs.register(ManualTask(self.runtime, self, plan))
        return {"accepted": True, "venue": venue, "gym": gym.name,
                "court": court.no, "name": court.name,
                "start": start, "end": end, "date": date}

    def _check_slot(self, gym: Venue, date: str, court_no: str, start: str,
                    end: str) -> str | None:
        court = gym.court(court_no)
        if court is None:
            return f"{gym.label} 没有场地 {court_no!r}"
        invalid = gym.validate_slot(start, end)
        if invalid:
            return invalid
        if date < datetime.now().strftime("%Y-%m-%d"):
            return "不能预约过去的日期"
        return None

    async def reserve_target(
        self, scope: str, venue: str, venue_name: str,
        target: ReservationTarget, date: str, start: str, end: str,
        court_no: str, court_name: str,
        *, plan=None, vid: str | None = None, link_id: str = "",
    ) -> dict:
        current = self.current_order
        if current is not None:
            if current.phase == "unconfirmed":
                status = await self.refresh_and_status(current)
                if status not in ("created", "none"):
                    return {"ok": False, "kind": "uncertain", "link_id": link_id,
                            "msg": "上一笔订单结果未确认，无法提交新订单"}
            elif current.phase == "sending":
                return {"ok": False, "kind": "busy", "link_id": link_id,
                        "msg": "已有下单任务正在提交，请稍后"}
        order = self.begin_order(
            scope, venue, court_no, date, start, end, plan=plan,
            venue_name=venue_name, court_name=court_name, target=target,
            vid=vid or "", link_id=link_id)
        if order is None:
            return {"ok": False, "kind": "busy", "link_id": link_id,
                    "msg": "无法创建订单快照"}
        try:
            kind, msg, outcome = await self.place_order(order)
            await self.publish_order_result(
                venue, court_no, court_name, date, kind, msg, outcome)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            kind, msg, outcome = "error", str(exc), {}
        return {"ok": kind == "ok", "kind": kind, "msg": msg,
                "sent_at": outcome.get("sent_at") or "",
                "returned_at": outcome.get("returned_at") or "",
                "elapsed_ms": int(outcome.get("elapsed_ms") or
                                  (datetime.now() - order.attempt_at).total_seconds() * 1000),
                "order_id": vid, "link_id": link_id}

    def begin_order(
        self, scope: str, venue: str, court_no: str, date: str,
        start: str, end: str, *, plan=None,
        venue_name: str | None = None, court_name: str | None = None,
        target: ReservationTarget | None = None,
        vid: str = "", link_id: str = "",
    ) -> OrderAttempt | None:
        """Create the single current order snapshot. Synchronous: no await.

        All parameters come from the caller's frozen snapshot; no live Venue or
        Court object is retained by the running task.
        """
        if self.current_order is not None:
            return None
        if plan is not None:
            target = plan.target
            venue_name = plan.venue_name
            court_name = plan.court_name
        elif target is None:
            gym = self.runtime.venue(venue)
            court = gym.court(court_no)
            if court is None:
                return None
            target = ReservationTarget(gym.id, court.id, start, end)
            venue_name = gym.name
            court_name = court.name
        order = OrderAttempt(
            scope=scope, venue=venue, venue_name=venue_name or "",
            target=target, date=date, court_no=court_no,
            court_name=court_name or "", vid=vid, link_id=link_id)
        self.current_order = order
        return order

    def release_order(self, order: OrderAttempt) -> None:
        if self.current_order is order:
            self.current_order = None

    async def try_order(self, order: OrderAttempt) -> tuple[str, str, dict]:
        started = datetime.now()
        try:
            if not order.vid:
                order.vid = await self.vids.acquire()
            order.phase = "sending"
            order.sent_at = format_stamp()
            reply = await self._save_order(
                order.vid, order, self.runtime.token)
            order.returned_at = str(reply.get("returned_at") or format_stamp())
            if reply.get("sent_at"):
                order.sent_at = str(reply["sent_at"])
        except asyncio.CancelledError:
            if order.phase == "preparing":
                self.release_order(order)
                order.result = "cancelled"
            else:
                order.phase = "unconfirmed"
                order.returned_at = order.returned_at or format_stamp()
                order.result = "uncertain"
            raise
        except Exception as exc:
            tag = f"{self.runtime.venue_label(order.venue)} {order.court_name}"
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

    async def place_order(self, order: OrderAttempt) -> tuple[str, str, dict]:
        kind, msg, outcome = await self.try_order(order)
        if kind == "uncertain":
            kind, msg = await self.resolve_uncertain(order, msg)
        self.record_outcome(order, kind, msg, outcome)
        return kind, msg, outcome

    async def resolve_uncertain(self, order: OrderAttempt,
                                msg: str) -> tuple[str, str]:
        status = await self.refresh_and_status(order)
        if status == "created":
            return "ok", "订单已确认"
        if status == "none":
            return "error", "确认未产生订单"
        return "uncertain", f"结果不明确且订单核对失败：{msg}"

    def record_outcome(self, order: OrderAttempt, kind: str,
                       msg: str, outcome: dict) -> None:
        order.result = kind
        order.sent_at = str(outcome.get("sent_at") or "")
        order.returned_at = str(outcome.get("returned_at") or "")

    async def _save_order(self, vid: str, order: OrderAttempt,
                          token: str) -> dict:
        user = self.runtime.config.user
        return await save_order_once(
            vid=vid, venue_id=order.target.venue_id,
            venue_name=order.venue_name,
            court_id=order.target.court_id,
            court_name=order.court_name,
            date=order.date, start=order.target.start, end=order.target.end,
            token=token,
            user_id=user.id, customer_id=user.customer_id,
            customer_name=user.name, customer_tel=user.tel,
        )

    async def publish_order_result(self, venue: str, court_no: str,
                                   court_name: str, date: str,
                                   kind: str, msg: str,
                                   result: dict | None = None):
        labels = {"ok": "✅ 预约成功", "busy": "⚠ 系统繁忙",
                  "uncertain": "⚠ 结果不明确，正在核对订单",
                  "error": "❌ 下单失败"}
        await self.runtime.bus.publish("order.result", {
            "venue": venue, "gym": self.runtime.venue_label(venue),
            "date": date, "court": court_no, "name": court_name,
            "kind": kind, "label": labels.get(kind, "❌ 下单失败"),
            "msg": msg, "code": (result or {}).get("code"),
            "ts": datetime.now().strftime("%H:%M:%S"),
        })

    # ── orders ──────────────────────────────────────────────
    def orders_state(self):
        return {"ok": not self.orders_error, "msg": self.orders_error,
                "orders": [self._order_json(order) for order in self.orders]}

    @staticmethod
    def _order_json(order: Order) -> dict:
        return {"id": order.id, "date": order.date,
                "start": order.target.start, "end": order.target.end,
                "gym_id": order.target.venue_id, "gym": order.venue_name,
                "court": order.court_name, "court_id": order.target.court_id}

    def booked_dates_in(self, venue: str) -> set[str]:
        gym = self.runtime.venues.get(venue)
        if gym is None or self.orders_error:
            return set()
        return {order.date for order in self.orders if order.target.venue_id == gym.id}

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
            query = {**(params or {}), "userid": self.runtime.config.user.id,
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
        orders: list[Order] = []
        page = 1
        while True:
            data = await self._order_api("getOrderPageListByParam", params={
                "current": page, "size": 20, "status": 2,
                "date": int(time.time() * 1000)})
            if not isinstance(data, dict) or not isinstance(data.get("records"), list):
                raise RuntimeError("订单列表格式异常")
            for row in data["records"]:
                if self._active_order(row):
                    orders.append(Order(
                        id=str(row["id"]),
                        target=ReservationTarget(
                            venue_id=str(row["gymId"]),
                            court_id=str(row.get("groundId") or ""),
                            start=row["startTime"][11:16],
                            end=row["endTime"][11:16]),
                        date=row["orderDate"][:10],
                        venue_name=row.get("gymName") or "",
                        court_name=row.get("groundName") or ""))
            if page >= int(data["pages"]):
                break
            page += 1
        self.orders = sorted(orders, key=lambda o: (o.date, o.target.start))
        self.orders_error = ""

    async def _settle_from_orders(self) -> OrderAttempt | None:
        order = self.current_order
        if order is None or order.phase != "unconfirmed":
            return None
        if order.venue not in self.runtime.venues:
            created = any(
                row.target == order.target and row.date == order.date
                for row in self.orders)
            status = "created" if created else "none"
            order.result = status
            self.current_order = None
            log.warning(
                "[系统] %s 已被删除，订单核对%s后释放",
                order.venue, "成功" if created else "未产生")
            await self._apply_order_result(order, status)
            return order
        if any(row.matches(order.target, order.date, order.court_name)
               for row in self.orders):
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
        await self._apply_order_result(order, status)
        return order

    async def _apply_order_result(self, order: OrderAttempt, status: str) -> None:
        created = status == "created"
        log.info(
            "%s 订单核对完成：%s",
            f"{self.runtime.venue_label(order.venue)} {order.court_name}",
            "已创建" if created else "未创建")
        order.result = status
        await self.runtime.bus.publish("order.settled", {
            "link_id": order.link_id,
            "status": status,
            "result": "ok" if created else "error",
            "order_id": order.vid,
            "venue": order.venue, "date": order.date,
            "court": order.court_no, "name": order.court_name,
            "msg": "订单已确认" if created else "确认未产生订单",
        })

    async def refresh_and_status(self, order: OrderAttempt) -> str:
        await self.refresh_orders()
        if self.current_order is order:
            return "unknown"
        return order.result or "unknown"

    async def publish_order_state(self):
        order = self.current_order
        if order is not None and order.venue not in self.runtime.venues:
            log.warning("[系统] 在途订单所属场馆已不在配置中，订单核对完成后释放")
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
                settled = await self._settle_from_orders()
            result = self.orders_state()
        await self.runtime.bus.publish("orders.updated", result)
        await self.publish_order_state()
        return result

    async def cancel_order(self, order_id):
        async with self._orders_lock:
            try:
                await self._read_orders()
                order = next((row for row in self.orders if row.id == order_id), None)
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
                        f"{order.date.replace('-', '/')} {order.target.start}-{order.target.end}",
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
