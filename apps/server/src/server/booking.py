"""Court query, manual booking coordination and order history."""
from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable
from datetime import datetime
from uuid import uuid4

from server.utils.http import (
    BASE_URL, classify_order_reply, get_cffi_session, get_order_once, is_auth_fail,
    limited_get, save_order_once,
)
from server.structures.common import ReservationTarget
from server.structures.order import Order, OrderAttempt
from server.structures.state import Runtime
from server.structures.venue import Court, Venue
from server.utils.timefmt import format_stamp


log = logging.getLogger("court")


def apply_refresh(runtime: Runtime, venue_key: str, court_no: str,
                  result: dict, date: str) -> Court | None:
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
    # 鉴权恢复后的重试次数：查询类接口（订单列表等）允许重试一次，下单类不重试。
    AUTH_RETRY = 1

    def __init__(self, runtime: Runtime, vids, tuning, recover_auth):
        self.runtime = runtime
        self.vids = vids
        self.tuning = tuning
        self.recover_auth = recover_auth
        self.current_order: OrderAttempt | None = None
        self.orders: list[Order] = []
        self.orders_error = "尚未查询"
        self._orders_lock = asyncio.Lock()

    # ── refresh ──────────────────────────────────────────────
    async def refresh_one(self, venue: str, court_no: str, date: str) -> bool:
        gym = self.runtime.venues.get(venue)
        court = gym.court(court_no) if gym else None
        if court is None:
            return False
        result = await self.query_court(venue, court, date, recover=True)
        live = apply_refresh(self.runtime, venue, court_no, result, date)
        if live is None:
            await self.publish_refresh_error(
                venue, court, date, "场地配置已变化，查询结果已丢弃")
        elif result.get("ok"):
            await self.publish_refresh(venue, live, date)
            return True
        else:
            await self.publish_refresh_error(
                venue, live, date, str(result.get("error") or "查询失败"))
        return False

    async def query_court(self, venue: str, court: Court, date: str,
                          timeout: float | None = None, *,
                          quiet: bool = False, recover: bool = False) -> dict:
        """查询一块场地；鉴权失败时按需恢复 Token 后重试一次。

            recover=False 只报告 auth_fail，由外层整轮恢复（检漏一轮只恢复一次）。
        """
        gym = self.runtime.venue(venue)
        for attempt in range(1 + (self.AUTH_RETRY if recover else 0)):
            token = self.runtime.token
            try:
                query = get_order_once(
                    gym.id, gym.name, court.id, court.name, date,
                    token, self.runtime.config.user.id, quiet=quiet)
                result = await asyncio.wait_for(query, timeout) if timeout else await query
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                if not quiet:
                    log.warning("%s 刷新 %s 失败: %s", gym.label, court.name, exc)
                return {"ok": False, "auth_fail": False, "error": str(exc),
                        "venue_id": gym.id, "court_id": court.id}
            result["venue_id"] = gym.id
            result["court_id"] = court.id
            result["token"] = token
            if not result.get("auth_fail"):
                return result
            if attempt == self.AUTH_RETRY:
                return result
            await self.recover_auth(token, action="查询")
        return result

    async def probe(self, venue: str, date: str, court_no: str) -> dict:
        """One probe against the first court in the RefreshTask pool snapshot."""
        gym = self.runtime.venues.get(venue)
        court = gym.court(court_no) if gym else None
        if court is None:
            return {"ok": False, "venue": venue, "date": date, "msg": "探测场地已不存在"}
        result = await self.query_court(venue, court, date, recover=True)
        if result.get("ok"):
            live = apply_refresh(self.runtime, venue, court_no, result, date)
            if live is not None:
                await self.publish_refresh(venue, live, date)
                return {"ok": True, "venue": venue, "date": date}
            return {"ok": False, "venue": venue, "date": date,
                    "msg": "场地配置已变化，探测结果已丢弃"}
        return {"ok": False, "venue": venue, "date": date,
                "error": result.get("error") or "探测失败"}

    async def refresh_courts(self, venue: str, date: str,
                             court_nos: list[str]) -> dict:
        """Refresh the given courts concurrently within the caller's Operation."""
        results = await asyncio.gather(*(
            self.refresh_one(venue, court_no, date) for court_no in court_nos))
        refreshed = sum(results)
        ok = bool(results) and all(results)
        return {"ok": ok, "venue": venue, "date": date,
                "total": len(court_nos), "refreshed": refreshed,
                "msg": "" if ok else "部分或全部场地刷新失败"}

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
        gym = self.runtime.venues.get(venue)
        await self.runtime.bus.publish("refresh.result", {
            "venue": venue, "gym": gym.name if gym else venue, "date": date,
            "court": court.no, "name": court.name,
            "ok": False, "ts": datetime.now().strftime("%H:%M:%S"),
            "error": error,
        })
        log.warning("%s 刷新 %s：查询失败（%s）",
                    self.runtime.venue_label(venue), court.name, error)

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

        if not self.runtime.venues:
            return {"accepted": False, "kind": "setup",
                    "msg": "尚未生成配置：请先自动获取 Token"}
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
        target = ReservationTarget(gym.id, court.id, start, end)
        plan = ManualPlan(venue, gym.name, target, court.no, court.name, date)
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
        target: ReservationTarget, date: str,
        court_no: str, court_name: str,
        *, vid: str | None = None,
        should_stop: Callable[[], bool],
    ) -> dict:
        link_id = f"{scope}:{venue}:{uuid4().hex}"
        cancelled = {"ok": False, "kind": "cancelled", "link_id": link_id, "sent_at": "",
                     "msg": "任务已停止：未发出预约请求"}
        if should_stop():
            return cancelled
        current = self.current_order
        if current is not None:
            if current.phase == "unconfirmed":
                status = await self.refresh_and_status(current)
                if should_stop():
                    return cancelled
                if status not in ("created", "none"):
                    return {"ok": False, "kind": "busy", "link_id": link_id,
                            "msg": "上一笔订单结果未确认，无法提交新订单"}
            else:
                return {"ok": False, "kind": "busy", "link_id": link_id,
                        "msg": "已有下单任务正在提交，请稍后"}
        assert self.current_order is None
        order = OrderAttempt(scope=scope, venue=venue, venue_name=venue_name,
                             target=target, date=date, court_no=court_no,
                             court_name=court_name, vid=vid or "", link_id=link_id)
        self.current_order = order
        kind, msg, outcome = await self.place_order(order, should_stop)
        if kind != "cancelled":
            await self.publish_order_result(
                venue, court_no, court_name, date, kind, msg, outcome, link_id=link_id)
        return {"ok": kind == "ok", "kind": kind, "msg": msg,
                "sent_at": outcome.get("sent_at") or "",
                "returned_at": outcome.get("returned_at") or "",
                "elapsed_ms": int(outcome.get("elapsed_ms") or
                                  (datetime.now() - order.attempt_at).total_seconds() * 1000),
                "order_id": order.vid if order.sent_at else "", "link_id": link_id,
                "settled_at": order.settled_at}

    def release_order(self, order: OrderAttempt) -> None:
        if self.current_order is order:
            self.current_order = None

    async def try_order(self, order: OrderAttempt,
                        should_stop: Callable[[], bool]) -> tuple[str, str, dict]:
        started = datetime.now()
        try:
            if not order.vid:
                order.vid = await self.vids.acquire()
            # No suspension between the last stop check and starting the POST.
            if should_stop():
                self.release_order(order)
                return "cancelled", "任务已停止：未发出预约请求", {}
            order.phase = "sending"
            # 记录实际发送所用的 Token：鉴权失败时据此判断是否需要恢复。
            token = self.runtime.token
            reply = await self._save_order(order.vid, order, token, should_stop)
            if reply.get("auth_fail"):
                # 下单保持单次发送、不重试；只恢复凭证供后续操作使用。
                await self.recover_auth(token, action="下单")
            if reply.get("sent") is False:
                # 限流放弃或等待期间停止：没有发出请求，不产生订单核对义务。
                self.release_order(order)
                order.sent_at = ""
                return "cancelled", str(reply.get("msg") or "未发出预约请求"), {}
            order.sent_at = str(reply.get("sent_at") or format_stamp())
            order.returned_at = str(reply.get("returned_at") or format_stamp())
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

    async def place_order(self, order: OrderAttempt,
                          should_stop: Callable[[], bool]) -> tuple[str, str, dict]:
        kind, msg, outcome = await self.try_order(order, should_stop)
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
                          token: str, should_stop: Callable[[], bool]) -> dict:
        user = self.runtime.config.user
        reply = await save_order_once(
            vid=vid, venue_id=order.target.venue_id,
            venue_name=order.venue_name,
            court_id=order.target.court_id,
            court_name=order.court_name,
            date=order.date, start=order.target.start, end=order.target.end,
            token=token,
            user_id=user.id, customer_id=user.customer_id,
            customer_name=user.name, customer_tel=user.tel,
            # 下单发送限流按预约模式处理：自动模式不等待，直接在触发时刻发出。
            mode=order.scope, should_stop=should_stop,
        )
        if reply.get("uncertain"):
            # 超时或连接中断：结果不明，不能当作鉴权失败处理。
            return reply
        # 响应中的 http_status 与实际状态码一致；非 JSON 响应只有状态码可用。
        return {**reply, "auth_fail": is_auth_fail(reply, reply.get("http_status"))}

    async def publish_order_result(self, venue: str, court_no: str,
                                   court_name: str, date: str,
                                   kind: str, msg: str,
                                   result: dict | None = None, *, link_id: str):
        labels = {"ok": "✅ 预约成功", "busy": "⚠ 系统繁忙",
                  "uncertain": "⚠ 结果不明确，正在核对订单",
                  "error": "❌ 下单失败"}
        await self.runtime.bus.publish("order.result", {
            "venue": venue, "gym": self.runtime.venue_label(venue),
            "date": date, "court": court_no, "name": court_name,
            "kind": kind, "label": labels.get(kind, "❌ 下单失败"),
            "msg": msg, "code": (result or {}).get("code"), "link_id": link_id,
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
        """订单接口：鉴权失败时恢复 Token。只读接口恢复后重试一次。

            所有订单接口都是单次发送；取消类调用传 recover=False，只恢复凭证不重试，
            取消结果仍按现有流程核对。
        """
        url = BASE_URL + "/api/blade-app/qywx/" + endpoint
        retries = self.AUTH_RETRY if recover else 0
        for attempt in range(1 + retries):
            token = self.runtime.token
            if not token:
                if attempt == retries:
                    raise RuntimeError("未取得有效 Token")
                await self.recover_auth(token, action=f"订单接口 {endpoint}")
                continue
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
            if is_auth_fail(result, response.status_code):
                if attempt == retries:
                    raise RuntimeError(f"订单接口鉴权失败（HTTP {response.status_code}）")
                await self.recover_auth(token, action=f"订单接口 {endpoint}")
                continue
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
        order.settled_at = format_stamp()
        data = {
            "link_id": order.link_id,
            "status": status,
            "result": "ok" if created else "error",
            "order_id": order.vid,
            "venue": order.venue, "date": order.date,
            "court": order.court_no, "name": order.court_name,
            "msg": "订单已确认" if created else "确认未产生订单",
            "settled_at": order.settled_at,
        }
        record = self.runtime.jobs.settle_order(data)
        if record is not None:
            state = self.runtime.jobs.state(order.venue)
            if order.scope == "auto" and any(entry is record for entry in state.auto.applied):
                state.auto.msg = f"结束：{data['msg']}（目标 {order.court_name}）"
            if order.scope == "leak" and record is state.leak.found:
                await self.runtime.bus.publish("leak.found", record.copy())
        await self.runtime.bus.publish("order.settled", data)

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
        async with self._orders_lock:
            try:
                await self._read_orders()
            except Exception as exc:
                self.orders_error = str(exc)
                log.warning("订单查询失败: %s", self.orders_error)
            else:
                await self._settle_from_orders()
            result = self.orders_state()
        await self.runtime.bus.publish("orders.updated", result)
        await self.publish_order_state()
        return result

    async def cancel_order(self, order_id):
        async with self._orders_lock:
            try:
                await self._read_orders()
                # Record that an unconfirmed order existed before cancelling it.
                await self._settle_from_orders()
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
