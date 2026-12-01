"""Operations：全局唯一的业务操作集合。

    每个 Operation 自带全局调用时间戳：调用方只给出计划执行的绝对时刻 due_at，
    时间判断与去重都在 Operation 内完成。同一操作在整个服务里只会按 due_at
    递增的顺序各执行一次，不区分场馆、场地、任务与预约目标。
"""
from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta
from uuid import uuid4

from server.structures.common import ReservationTarget
from server.structures.order import Order, OrderAttempt
from server.structures.state import Runtime
from server.structures.venue import Court
from server.utils.http import (
    auth_error, classify_order_reply, get_order_once, is_auth_fail, order_request_once,
    save_order_once,
)
from server.utils.timefmt import format_stamp

log = logging.getLogger("court")

# 时间未到或本 due_at 已经执行过：与实际执行的成功、失败结果区分。
SKIPPED = object()


class Operation:
    """一个在计划时刻最多执行一次的异步业务操作。

        只要开始执行就记录本次调用时间，业务结果不影响时间戳；同一 due_at 之后
        的调用一律返回 SKIPPED。
    """

    def __init__(self, execute: Callable[..., Awaitable]):
        self.execute = execute
        self.last_called_at = float("-inf")

    async def __call__(self, due_at: float, *args, **kwargs):
        now = time.time()
        if now < due_at or self.last_called_at >= due_at:
            return SKIPPED
        self.last_called_at = now
        return await self.execute(*args, **kwargs)


class Operations:
    """所有任务共享的业务操作；时间判断、鉴权恢复与全局约束都在这里完成。"""

    # 订单列表最多读取的页数；超出说明接口分页异常。
    MAX_ORDER_PAGES = 100
    # 未确认订单在订单列表中缺失多久后判定为未创建。
    ORDER_CONFIRM_GRACE = 10.0
    # 全部刷新时首个场地的最大探测次数（包含首次探测）。
    PROBE_MAX_TRIES = 2

    def __init__(self, runtime: Runtime):
        self.runtime = runtime
        self.orders: list[Order] = []
        self.orders_error = "尚未查询"
        self.current_order: OrderAttempt | None = None

        # 唯一的实际 Token 获取：主动刷新、自动任务、鉴权恢复与首次初始化都经它。
        self._token_operation = Operation(self._fetch_new_token)
        # 在途的共享 Token 获取任务：并发调用等待同一个结果。
        self._token_fetch: asyncio.Task | None = None

        # VID 池由 Engine 持有；启动/停止作为普通 Operation 共享全局时间戳。
        self.start_vid_pool = Operation(self._start_vid_pool)
        self.stop_vid_pool = Operation(self._stop_vid_pool)

        self.refresh_courts = Operation(self._refresh_courts)
        self.scan_courts = Operation(self._scan_courts)

        self.reserve = Operation(self._reserve)
        self.refresh_orders = Operation(self._refresh_orders)
        self.cancel_order = Operation(self._cancel_order)

        self._fetch_token: Callable[[], Awaitable[dict]] | None = None
        self._account: Callable[[], str] = lambda: ""
        self._reload_config: Callable[[], None] | None = None
        self._vid_start: Callable[[], Awaitable[dict]] | None = None
        self._vid_stop: Callable[[], Awaitable[dict]] | None = None

    def bind(self, *, fetch_token, start_vid_pool, stop_vid_pool,
             reload_token, account) -> None:
        """注入采集端、配置与账号能力；Operations 只依赖这些回调，不依赖 Engine。"""
        self._fetch_token = fetch_token
        self._vid_start = start_vid_pool
        self._vid_stop = stop_vid_pool
        self._reload_config = reload_token
        self._account = account

    # ── token ───────────────────────────────────────────────
    async def refresh_token(self, due_at: float):
        """按计划时刻获取一次 Token；并发调用共享同一次实际获取。

            到期判断与全局去重都在 _token_operation 内完成，它是时间戳的唯一写入者。
        """
        if time.time() < due_at:
            return SKIPPED
        fetch = self._token_fetch
        if fetch is not None and not fetch.done():
            return await asyncio.shield(fetch)
        self._token_fetch = asyncio.create_task(
            self._token_operation(due_at), name="token-fetch")
        return await asyncio.shield(self._token_fetch)

    async def recover_token(self, failed_token: str) -> dict:
        """鉴权失败后取得可用的新 Token；已有新 Token 时直接复用。"""
        if self.runtime.token and self.runtime.token != failed_token:
            log.info("[鉴权] Token 已由其他请求恢复，直接复用")
            return {"ok": True, "msg": "Token 已由其他请求恢复"}
        outcome = await self.refresh_token(time.time())
        if outcome is SKIPPED:
            return {"ok": False, "msg": "Token 获取已跳过"}
        if self.runtime.token and self.runtime.token != failed_token:
            log.info("[鉴权] Token 恢复成功")
            return {"ok": True, "msg": outcome.get("msg") or "Token 已恢复"}
        reason = outcome.get("msg") or "没有取得新 Token"
        log.warning("[鉴权] Token 恢复失败：%s", reason)
        return {"ok": False, "msg": reason}

    async def _fetch_new_token(self) -> dict:
        """唯一的实际 Token 获取：请求采集端刷新一次，失败时重读配置。"""
        result = await self._fetch_token()
        if not result.get("ok"):
            # 采集端的凭证上报可能晚于刷新结果：重读配置以拿到已落盘的 Token。
            await asyncio.to_thread(self._reload_config)
        log.log(logging.INFO if result.get("ok") else logging.WARNING,
                "[鉴权] Token 获取%s：%s", "成功" if result.get("ok") else "失败",
                result.get("msg"))
        return result

    async def shutdown(self) -> None:
        """服务关闭：回收共享的 Token 获取任务。"""
        fetch = self._token_fetch
        self._token_fetch = None
        if fetch is None or fetch.done():
            return
        fetch.cancel()
        await asyncio.gather(fetch, return_exceptions=True)

    async def authenticated_request(self, send, *, account: str) -> dict:
        """唯一带 Token 的业务请求入口。

            取当前 Token 发送；明确鉴权失败时恢复凭证并重发一次，第二次仍失败则
            返回本次失败结果。send 只负责一次实际发送，不判断鉴权失败。
            任务是否应当继续由 Task 自己决定，这里不处理停止与抢占。
        """
        result = None
        for _ in range(2):
            if not self.runtime.token:
                await self.refresh_token(time.time())
            token = self.runtime.token
            if not token:
                return result or auth_error("未取得 Token")
            if account != self._account():
                return result or auth_error("账号不一致，请重启服务")
            reply = await send(token)
            if reply.get("sent") is False:
                return result or reply
            result = reply
            if not is_auth_fail(result):
                break
            recovered = await self.recover_token(token)
            if not recovered.get("ok"):
                break
        return result

    async def _start_vid_pool(self) -> dict:
        return await self._vid_start()

    async def _stop_vid_pool(self) -> dict:
        result = await self._vid_stop()
        # 池已停止：清除启动记录，下一次自动或手动启动必须真正执行。
        self.start_vid_pool.last_called_at = float("-inf")
        return result

    # ── court queries ───────────────────────────────────────
    async def _query_court(self, venue: str, court: Court, date: str) -> dict:
        """查询一块场地：唯一带 Token 的场地查询入口。"""
        gym = self.runtime.venue(venue)
        account = self.runtime.config.user.id
        result = await self.authenticated_request(
            lambda token: get_order_once(
                gym.id, gym.name, court.id, court.name, date, token, account),
            account=account)
        result["venue_id"] = gym.id
        result["court_id"] = court.id
        result["court_no"] = court.no
        return result

    async def _land(self, venue: str, court: Court, date: str,
                    result: dict) -> dict:
        """把查询结果写入场地并发布事件；返回本次查询是否成功。"""
        gym = self.runtime.venue(venue)
        if result.get("ok"):
            court.update(date, result["avail"], result["blocks"])
            if result.get("rules"):
                gym.rules = result["rules"]
            await self._publish_refresh(venue, court, date)
            return {"ok": True}
        court.clear(date)
        msg = str(result.get("error") or "查询失败")
        await self._publish_refresh_error(venue, court, date, msg)
        return {"ok": False, "msg": msg}

    async def _refresh_courts(self, venue: str, date: str) -> dict:
        """刷新全部场地：首个场地探测成功后，用首个结果加上其余场地的并发刷新。"""
        gym = self.runtime.venue(venue)
        courts = list(gym.courts.values())
        if not courts:
            return {"ok": False, "msg": f"未配置 {gym.name} 的场地"}
        gym.clear_availability(date)
        await self.runtime.bus.publish("refresh.reset", {"venue": venue, "date": date})
        first = {"ok": False, "msg": "未执行探测"}
        for attempt in range(1, self.PROBE_MAX_TRIES + 1):
            first = await self._land(
                venue, courts[0], date,
                await self._query_court(venue, courts[0], date))
            if first["ok"]:
                break
            log.warning("%s 探测 %s 失败 (%d/%d)：%s", gym.label, date, attempt,
                        self.PROBE_MAX_TRIES, first["msg"])
        if not first["ok"]:
            return await self._publish_refresh_done(
                venue, date, {"ok": False, "refreshed": 0,
                              "msg": f"探测失败：{first['msg']}"})

        async def query_and_land(court: Court) -> dict:
            result = await self._query_court(venue, court, date)
            return await self._land(venue, court, date, result)

        remaining = await asyncio.gather(
            *(query_and_land(court) for court in courts[1:]))
        refreshed = 1 + sum(1 for result in remaining if result["ok"])
        return await self._publish_refresh_done(venue, date, {
            "ok": refreshed == len(courts), "refreshed": refreshed,
            "msg": "" if refreshed == len(courts)
            else f"刷新 {refreshed}/{len(courts)} 块场地成功"})

    async def _scan_courts(self, venue: str, date: str) -> dict:
        """并发查询一个日期的全部场地，按完成顺序处理，首个可约场地即为答案。

            其余查询在得到答案后取消并回收。
        """
        gym = self.runtime.venue(venue)
        courts = list(gym.courts.values())
        progress = {"total": len(courts), "done": 0, "ok": 0, "failed": 0}
        if not courts:
            return {"target": None, "found": None, "progress": None}

        async def query(court: Court) -> tuple[float, dict]:
            return time.monotonic(), await self._query_court(venue, court, date)

        pending = {asyncio.create_task(query(court)) for court in courts}
        try:
            while pending:
                done, _ = await asyncio.wait(pending,
                                             return_when=asyncio.FIRST_COMPLETED)
                pending -= done
                for _, result in sorted((task.result() for task in done),
                                        key=lambda item: item[0]):
                    progress["done"] += 1
                    if not result.get("ok"):
                        progress["failed"] += 1
                        log.warning("%s 检漏 %s 查询失败：%s", gym.label, date,
                                    result.get("error"))
                        await self.runtime.bus.publish("leak.scan", progress)
                        continue
                    progress["ok"] += 1
                    court = gym.court(result["court_no"])
                    court.update(date, result["avail"], result["blocks"])
                    if result.get("rules"):
                        gym.rules = result["rules"]
                    await self._publish_refresh(venue, court, date)
                    await self.runtime.bus.publish("leak.scan", progress)
                    target = self._leak_target(venue, court, date)
                    if target is not None:
                        return {"target": target, "progress": progress,
                                "found": {"found_at": format_stamp(), "venue": venue,
                                          "court": court.no, "name": court.name,
                                          "date": date,
                                          "start": target.start, "end": target.end}}
            return {"target": None, "found": None, "progress": progress}
        finally:
            for task in pending:
                task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)

    def _leak_target(self, venue: str, court: Court,
                     date: str) -> ReservationTarget | None:
        gym = self.runtime.venue(venue)
        block = gym.booking_rules().block
        for start, end in leak_slots(date):
            if court.available(date, start, end, block):
                return ReservationTarget(gym.id, court.id, start, end)
        return None

    async def _publish_refresh(self, venue: str, court: Court, date: str) -> None:
        gym = self.runtime.venue(venue)
        free = court.available_slots(date)
        log.info("%s 刷新 %s：%s", gym.label, court.name,
                 "有空场（%s）" % ", ".join(free) if free else "无空场")
        await self.runtime.bus.publish("refresh.result",
                                       court.to_event(venue, gym.name, date))

    async def _publish_refresh_error(self, venue: str, court: Court, date: str,
                                     error: str) -> None:
        await self.runtime.bus.publish("refresh.result", {
            "venue": venue, "gym": self.runtime.venue(venue).name, "date": date,
            "court": court.no, "name": court.name,
            "ok": False, "ts": datetime.now().strftime("%H:%M:%S"),
            "error": error,
        })
        log.warning("%s 刷新 %s：查询失败（%s）",
                    self.runtime.venue_label(venue), court.name, error)

    async def _publish_refresh_done(self, venue: str, date: str,
                                    result: dict) -> dict:
        await self.runtime.bus.publish("refresh.done", {
            **result, "venue": venue, "date": date,
            "ts": datetime.now().strftime("%H:%M:%S")})
        return {**result, "venue": venue, "date": date}

    # ── orders ──────────────────────────────────────────────
    def order_state(self) -> dict:
        order = self.current_order
        if order is None:
            return {"busy": False}
        return {"busy": True, "venue": order.venue, "scope": order.scope,
                "court": order.court_no, "name": order.court_name,
                "date": order.date, "start": order.target.start,
                "end": order.target.end, "phase": order.phase}

    def orders_state(self) -> dict:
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

    async def _refresh_orders(self) -> dict:
        try:
            await self._read_orders()
        except Exception as exc:
            self.orders_error = str(exc)
            log.warning("订单查询失败: %s", self.orders_error)
        else:
            await self._settle_from_orders()
        result = self.orders_state()
        await self.runtime.bus.publish("orders.updated", result)
        await self._publish_order_state()
        return result

    async def _cancel_order(self, order_id: str) -> dict:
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
            await self._order_api("operatOrder", method="POST", payload=payload)
        except Exception as exc:
            return {"ok": False, "msg": f"取消未确认：{exc}；请刷新订单核对"}
        try:
            await self._read_orders()
        except Exception as exc:
            self.orders_error = str(exc)
        await self.runtime.bus.publish("orders.updated", self.orders_state())
        log.info("取消预约成功")
        return {"ok": True, "msg": "取消预约成功", "orders_state": self.orders_state()}

    async def _order_api(self, endpoint, *, method="GET", params=None,
                         payload=None):
        """订单接口：唯一带 Token 的订单请求入口，失败抛出业务异常。

            查询、详情、取消都走同一条路径：鉴权失败由统一入口恢复并重发一次。
        """
        account = self.runtime.config.user.id
        result = await self.authenticated_request(
            lambda token: order_request_once(
                endpoint, method=method, params=params or {}, payload=payload,
                token=token, user_id=account),
            account=account)
        if not result.get("ok"):
            raise RuntimeError(result.get("error") or "订单接口失败")
        return result.get("data")

    @staticmethod
    def _active_order(row) -> bool:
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
            if page >= min(int(data["pages"]), self.MAX_ORDER_PAGES):
                break
            page += 1
        self.orders = sorted(orders, key=lambda o: (o.date, o.target.start))
        self.orders_error = ""

    async def _settle_from_orders(self) -> OrderAttempt | None:
        """用订单列表核对未确认订单；核对结论以 order.settled 事件交付任务。"""
        order = self.current_order
        if order is None or order.phase != "unconfirmed":
            return None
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
        await self._publish_settled(order, status)
        return order

    async def _publish_settled(self, order: OrderAttempt, status: str) -> None:
        created = status == "created"
        log.info("%s 订单核对完成：%s",
                 f"{self.runtime.venue_label(order.venue)} {order.court_name}",
                 "已创建" if created else "未创建")
        order.settled_at = format_stamp()
        await self.runtime.bus.publish("order.settled", {
            "link_id": order.link_id, "status": status,
            "result": "ok" if created else "error",
            "order_id": order.vid, "venue": order.venue, "date": order.date,
            "court": order.court_no, "name": order.court_name,
            "msg": "订单已确认" if created else "确认未产生订单",
            "settled_at": order.settled_at,
        })

    async def _publish_order_state(self) -> None:
        await self.runtime.bus.publish("order.state", self.order_state())

    async def _refresh_and_status(self, order: OrderAttempt) -> str:
        await self._refresh_orders()
        return "unknown" if self.current_order is order else order.result or "unknown"

    # ── reserve ─────────────────────────────────────────────
    # 预约目标自带完整场地 ID；自动、手动与检漏都用它定位下单场地。
    async def _reserve(self, target: ReservationTarget, *, venue: str, date: str,
                       trigger_at: datetime | None = None,
                       scope: str = "auto") -> dict:
        busy = await self._busy_reason()
        if busy is not None:
            return {"ok": False, "kind": "error", "msg": busy, "sent_at": "",
                    "link_id": ""}
        gym = self.runtime.venue(venue)
        court = gym.court_by_id(target.court_id)
        link_id = f"{scope}:{venue}:{uuid4().hex}"
        vid = await self.runtime.vids.acquire()
        if trigger_at is not None:
            await wait_until(trigger_at)
        order = OrderAttempt(
            scope=scope, venue=venue, venue_name=gym.name, target=target, date=date,
            court_no=court.no if court else "", court_name=court.name if court else "",
            vid=vid, link_id=link_id)
        self.current_order = order
        kind, msg, outcome = await self._try_order(order)
        # 核对可能把 uncertain 改写为 ok / error，本次下单已经执行完毕。
        if kind == "uncertain":
            kind, msg = await self._resolve_uncertain(order, msg)
        order.result = kind
        order.sent_at = str(outcome.get("sent_at") or "")
        order.returned_at = str(outcome.get("returned_at") or "")
        await self._publish_order_result(venue, order, kind, msg, outcome)
        return {"ok": kind == "ok", "kind": kind, "msg": msg,
                "sent_at": order.sent_at, "returned_at": order.returned_at,
                "elapsed_ms": int(outcome.get("elapsed_ms") or 0),
                "order_id": order.vid if order.sent_at else "", "link_id": link_id,
                "settled_at": order.settled_at}

    async def _busy_reason(self) -> str | None:
        """上一笔订单尚未核对完成时不允许提交新订单。"""
        current = self.current_order
        if current is None:
            return None
        status = await self._refresh_and_status(current)
        if status == "unknown":
            # 核对请求本身失败：下一轮订单刷新时会再次核对。
            return None
        if status not in ("created", "none"):
            return "上一笔订单结果未确认，无法提交新订单"
        return None

    async def _try_order(self, order: OrderAttempt) -> tuple[str, str, dict]:
        started = datetime.now()
        order.phase = "sending"
        reply = await self._save_order(order)
        if reply.get("sent") is False:
            # 没有发出请求（任务已停止或未取得 Token）：不产生订单核对义务。
            self._release_order(order)
            order.sent_at = ""
            return "error", str(reply.get("msg") or "未发出预约请求"), {}
        order.sent_at = str(reply.get("sent_at") or format_stamp())
        order.returned_at = str(reply.get("returned_at") or format_stamp())
        kind, label = classify_order_reply(reply)
        if kind == "uncertain":
            order.phase = "unconfirmed"
        else:
            order.phase = "result"
            self._release_order(order)
        return kind, str(reply.get("msg") or label), {
            "sent_at": order.sent_at,
            "returned_at": order.returned_at,
            "elapsed_ms": int(reply.get("elapsed_ms") or
                              (datetime.now() - started).total_seconds() * 1000),
            "code": reply.get("code"),
        }

    async def _resolve_uncertain(self, order: OrderAttempt,
                                 msg: str) -> tuple[str, str]:
        status = await self._refresh_and_status(order)
        if status == "created":
            return "ok", "订单已确认"
        if status == "none":
            return "error", "确认未产生订单"
        return "uncertain", f"结果不明确且订单核对失败：{msg}"

    async def _save_order(self, order: OrderAttempt) -> dict:
        """发出下单请求：鉴权失败时由统一入口恢复凭证并重发一次。

            每次实际发送都遵循同一个 4 秒最小间隔，手动、检漏与自动模式没有区别。
        """
        user = self.runtime.config.user
        return await self.authenticated_request(
            lambda token: save_order_once(
                vid=order.vid, venue_id=order.target.venue_id,
                venue_name=order.venue_name,
                court_id=order.target.court_id,
                court_name=order.court_name,
                date=order.date, start=order.target.start, end=order.target.end,
                token=token,
                user_id=user.id, customer_id=user.customer_id,
                customer_name=user.name, customer_tel=user.tel),
            account=user.id)

    def _release_order(self, order: OrderAttempt) -> None:
        if self.current_order is order:
            self.current_order = None

    async def _publish_order_result(self, venue: str, order: OrderAttempt,
                                    kind: str, msg: str, outcome: dict) -> None:
        labels = {"ok": "✅ 预约成功", "busy": "⚠ 系统繁忙",
                  "uncertain": "⚠ 结果不明确，正在核对订单",
                  "error": "❌ 下单失败"}
        await self.runtime.bus.publish("order.result", {
            "venue": venue, "gym": self.runtime.venue_label(venue),
            "date": order.date, "court": order.court_no, "name": order.court_name,
            "kind": kind, "label": labels.get(kind, "❌ 下单失败"),
            "msg": msg, "code": outcome.get("code"), "link_id": order.link_id,
            "ts": datetime.now().strftime("%H:%M:%S"),
        })


def leak_slots(date: str) -> list[tuple[str, str]]:
    """检漏目标日期内尚未开始的两小时时段（18:00 起每半小时一个起点）。"""
    now = datetime.now()
    slots: list[tuple[str, str]] = []
    for minute in range(18 * 60, 20 * 60 + 1, 30):
        start = f"{minute // 60:02d}:{minute % 60:02d}"
        begin = datetime.fromisoformat(f"{date}T{start}")
        if begin <= now:
            continue
        slots.append((start, (begin + timedelta(hours=2)).strftime("%H:%M")))
    return slots


async def wait_until(target: datetime) -> None:
    """等待到指定的本地时刻。"""
    while True:
        remain = (target - datetime.now()).total_seconds()
        if remain <= 0:
            return
        await asyncio.sleep(min(remain, 0.5))
