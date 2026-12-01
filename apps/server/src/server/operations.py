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
    BASE_URL, classify_order_reply, get_cffi_session, get_order_once, is_auth_fail,
    limited_get, save_order_once,
)
from server.utils.timefmt import format_stamp

log = logging.getLogger("court")

# 时间未到或本 due_at 已经执行过：与实际执行的成功、失败结果区分。
SKIPPED = object()


class Operation:
    """一个在计划时刻最多执行一次的异步业务操作。"""

    def __init__(self, execute: Callable[..., Awaitable]):
        self.execute = execute
        self.last_called_at = float("-inf")

    async def __call__(self, due_at: float, *args, **kwargs):
        now = time.time()
        if now < due_at:
            return SKIPPED
        if self.last_called_at >= due_at:
            return SKIPPED
        # 与判断之间没有异步等待：并发调用不会同时通过去重。
        self.last_called_at = now
        return await self.execute(*args, **kwargs)


class Operations:
    """所有任务共享的业务操作；时间判断、鉴权恢复与全局约束都在这里完成。"""

    # 订单列表最多读取的页数；超出说明接口分页异常。
    MAX_ORDER_PAGES = 100
    # 鉴权失败并取得新 Token 后，查询类操作的重试次数；已发出的下单请求不重试。
    AUTH_RETRY = 1
    # 未确认订单在订单列表中缺失多久后判定为未创建。
    ORDER_CONFIRM_GRACE = 10.0
    # 全部刷新时首个场地的最大探测次数（包含首次探测）。
    PROBE_MAX_TRIES = 2

    def __init__(self, runtime: Runtime):
        self.runtime = runtime
        self.orders: list[Order] = []
        self.orders_error = "尚未查询"
        self.current_order: OrderAttempt | None = None

        self.refresh_token = Operation(self._refresh_token)
        # VID 池由 Engine 持有；启动/停止作为普通 Operation 共享全局时间戳。
        self.start_vid_pool = Operation(self._start_vid_pool)
        self.stop_vid_pool = Operation(self._stop_vid_pool)

        self.refresh_courts = Operation(self._refresh_courts)
        self.scan_courts = Operation(self._scan_courts)

        self.reserve = Operation(self._reserve)
        self.refresh_orders = Operation(self._refresh_orders)
        self.cancel_order = Operation(self._cancel_order)

        self._orders_lock = asyncio.Lock()
        # 鉴权恢复：并发失败共享同一次 Token 获取（在途任务与它的结果）。
        self._auth_fetch: asyncio.Task | None = None
        self._auth_outcome: dict | None = None
        self._fetch_token: Callable[[], Awaitable[dict]] | None = None
        self._reload_config: Callable[[], None] | None = None
        self._vid_start: Callable[[], Awaitable[dict]] | None = None
        self._vid_stop: Callable[[], Awaitable[dict]] | None = None

    def bind(self, *, fetch_token, start_vid_pool, stop_vid_pool,
             reload_token) -> None:
        """注入采集端与配置能力；Operations 只依赖这些回调，不依赖 Engine。"""
        self._fetch_token = fetch_token
        self._vid_start = start_vid_pool
        self._vid_stop = stop_vid_pool
        self._reload_config = reload_token

    # ── token / vid ─────────────────────────────────────────
    async def _refresh_token(self) -> dict:
        """主动获取一次 Token，与其他调用共享 Token 获取过程。"""
        return await self._recover_auth(self.runtime.token, action="获取 Token")

    async def _start_vid_pool(self) -> dict:
        return await self._vid_start()

    async def _stop_vid_pool(self) -> dict:
        result = await self._vid_stop()
        # 池已停止：清除启动记录，下一次自动或手动启动必须真正执行。
        self.start_vid_pool.last_called_at = float("-inf")
        return result

    async def _recover_auth(self, failed_token: str, *, action: str) -> dict:
        """鉴权失败后获取新 Token；并发失败共享同一次获取过程。"""
        fetch = self._auth_fetch
        if fetch is None or fetch.done():
            if self.runtime.token and self.runtime.token != failed_token:
                log.info("[鉴权] %s鉴权失败，Token 已被其他请求恢复", action)
                return {"ok": True, "msg": "Token 已由其他请求恢复"}
            log.info("[鉴权] %s鉴权失败，正在自动获取 Token", action)
            # 主动获取、自动模式获取与鉴权恢复共用这一条实际获取记录。
            self.refresh_token.last_called_at = time.time()
            fetch = asyncio.create_task(self._fetch_new_token(failed_token),
                                        name="auth-recovery")
            self._auth_fetch = fetch
        else:
            log.info("[鉴权] %s鉴权失败，复用正在进行的 Token 获取", action)
        try:
            return {**await asyncio.shield(fetch)}
        except Exception as exc:
            return {"ok": False, "msg": f"Token 获取异常: {exc}"}

    async def _fetch_new_token(self, failed_token: str) -> dict:
        result = await self._fetch_token()
        if not result.get("ok") or self.runtime.token == failed_token:
            await asyncio.to_thread(self._reload_config)
        if self.runtime.token and self.runtime.token != failed_token:
            log.info("[鉴权] Token 恢复成功")
            return {**result, "ok": True}
        reason = result.get("msg") or "采集端没有返回新 Token"
        log.warning("[鉴权] Token 恢复失败：%s", reason)
        return {**result, "ok": False, "msg": reason}

    # ── court queries ───────────────────────────────────────
    async def _query_court(self, venue: str, court: Court, date: str, *,
                           recover: bool = True) -> dict:
        """查询一块场地；鉴权失败时取得新 Token 后重试一次。"""
        gym = self.runtime.venue(venue)
        token = self.runtime.token
        result: dict = {"ok": False, "auth_fail": False, "error": "未发出查询"}
        for attempt in range(1 + self.AUTH_RETRY):
            result = await get_order_once(
                gym.id, gym.name, court.id, court.name, date, token,
                self.runtime.config.user.id)
            if not result.get("auth_fail") or not recover:
                break
            if attempt == self.AUTH_RETRY:
                break
            outcome = await self._recover_auth(token, action="查询")
            if not outcome.get("ok"):
                break
            token = self.runtime.token
        result["venue_id"] = gym.id
        result["court_id"] = court.id
        result["court_no"] = court.no
        return result

    def _apply_refresh(self, venue: str, court_no: str, date: str,
                       result: dict) -> Court | None:
        """把查询结果落地到当前场地；场馆或场地 ID 已变化时丢弃过期结果。"""
        gym = self.runtime.venues.get(venue)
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

    async def _land(self, venue: str, court: Court, date: str,
                    result: dict) -> dict:
        """落地并发布一块场地的查询结果；返回本次查询是否成功。"""
        live = self._apply_refresh(venue, court.no, date, result)
        if live is None:
            await self._publish_refresh_error(
                venue, court, date, "场地配置已变化，查询结果已丢弃")
            return {"ok": False, "msg": "场地配置已变化，查询结果已丢弃"}
        if result.get("ok"):
            await self._publish_refresh(venue, live, date)
            return {"ok": True}
        msg = str(result.get("error") or "查询失败")
        await self._publish_refresh_error(venue, live, date, msg)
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

    async def _scan_courts(self, venue: str, date: str, *,
                           should_stop: Callable[[], bool]) -> dict:
        """并发查询一个日期的全部场地，按完成顺序处理，首个可约场地即为答案。

            收到退出通知后不再发起处理并回收全部并发查询子任务。
        """
        gym = self.runtime.venue(venue)
        courts = list(gym.courts.values())
        if not courts:
            return {"ok": False, "target": None, "found": None, "progress": None}
        queries = [asyncio.create_task(self._query_court(venue, court, date))
                   for court in courts]
        progress = {"total": len(courts), "done": 0, "ok": 0, "failed": 0}
        try:
            for query in asyncio.as_completed(queries):
                if should_stop():
                    break
                result = await query
                if should_stop():
                    break
                progress["done"] += 1
                if not result.get("ok"):
                    progress["failed"] += 1
                    log.warning("%s 检漏 %s 查询失败：%s", gym.label, date,
                                result.get("error"))
                    await self.runtime.bus.publish("leak.scan", progress)
                    continue
                progress["ok"] += 1
                live = self._apply_refresh(venue, result["court_no"], date, result)
                if live is not None:
                    await self._publish_refresh(venue, live, date)
                await self.runtime.bus.publish("leak.scan", progress)
                if live is None:
                    continue
                target = self._leak_target(venue, live, date)
                if target is not None:
                    return {"ok": True, "target": target, "progress": progress,
                            "found": {"found_at": format_stamp(), "venue": venue,
                                      "court": live.no, "name": live.name, "date": date,
                                      "start": target.start, "end": target.end}}
            return {"ok": True, "target": None, "found": None, "progress": progress}
        finally:
            for query in queries:
                query.cancel()
            await asyncio.gather(*queries, return_exceptions=True)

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
        gym = self.runtime.venues.get(venue)
        await self.runtime.bus.publish("refresh.result", {
            "venue": venue, "gym": gym.name if gym else venue, "date": date,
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
        await self._publish_order_state()
        return result

    async def _cancel_order(self, order_id: str) -> dict:
        async with self._orders_lock:
            try:
                await self._read_orders()
                # 先记录可能存在的未确认订单，再取消。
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

    async def _order_api(self, endpoint, *, method="GET", params=None,
                         payload=None, recover=True):
        """订单接口：鉴权失败时取得新 Token；只读接口恢复后重试一次。

            所有订单接口都是单次发送；取消类调用传 recover=False，只恢复凭证不重试，
            取消结果仍按现有流程核对。
        """
        url = BASE_URL + "/api/blade-app/qywx/" + endpoint
        retries = self.AUTH_RETRY if recover else 0
        token = self.runtime.token
        for attempt in range(1 + retries):
            if not token:
                outcome = await self._recover_auth("", action=f"订单接口 {endpoint}")
                if not outcome.get("ok"):
                    raise RuntimeError(f"未取得有效 Token：{outcome.get('msg')}")
                token = self.runtime.token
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
                outcome = await self._recover_auth(token, action=f"订单接口 {endpoint}")
                if not outcome.get("ok"):
                    raise RuntimeError(f"订单接口鉴权失败：{outcome.get('msg')}")
                token = self.runtime.token
                continue
            if response.status_code != 200 or result.get("success") is not True:
                raise RuntimeError(
                    f"订单接口失败（HTTP {response.status_code}）："
                    f"{result.get('msg', '未知错误')}")
            return result.get("data")
        raise RuntimeError("Token 恢复后仍无法查询订单")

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
        if order.venue not in self.runtime.venues:
            created = any(
                row.target == order.target and row.date == order.date
                for row in self.orders)
            status = "created" if created else "none"
            log.warning("[系统] %s 已被删除，订单核对%s后释放",
                        order.venue, "成功" if created else "未产生")
        elif any(row.matches(order.target, order.date, order.court_name)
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
        order = self.current_order
        if order is not None and order.venue not in self.runtime.venues:
            log.warning("[系统] 在途订单所属场馆已不在配置中，订单核对完成后释放")
        await self.runtime.bus.publish("order.state", self.order_state())

    async def _refresh_and_status(self, order: OrderAttempt) -> str:
        await self._refresh_orders()
        return "unknown" if self.current_order is order else order.result or "unknown"

    # ── reserve ─────────────────────────────────────────────
    # 预约目标自带完整场地 ID；自动、手动与检漏都用它定位下单场地。
    async def _reserve(self, target: ReservationTarget, *, venue: str, date: str,
                       trigger_at: datetime | None = None,
                       scope: str = "auto",
                       should_stop: Callable[[], bool] = lambda: False) -> dict:
        gym = self.runtime.venue(venue)
        court = gym.court_by_id(target.court_id)
        link_id = f"{scope}:{venue}:{uuid4().hex}"
        cancelled = {"ok": False, "kind": "cancelled", "link_id": link_id,
                     "sent_at": "", "msg": "任务已停止：未发出预约请求"}
        if should_stop():
            return cancelled
        busy = await self._busy_reason(should_stop)
        if busy is not None:
            return {"ok": False, "kind": "busy", "link_id": link_id, "msg": busy}
        vid = await self.runtime.vids.acquire()
        if trigger_at is not None:
            await wait_until(trigger_at)
        if should_stop():
            return cancelled
        order = OrderAttempt(
            scope=scope, venue=venue, venue_name=gym.name, target=target, date=date,
            court_no=court.no if court else "", court_name=court.name if court else "",
            vid=vid, link_id=link_id)
        self.current_order = order
        kind, msg, outcome = await self._try_order(order, should_stop)
        if kind == "uncertain":
            kind, msg = await self._resolve_uncertain(order, msg)
        order.result = kind
        order.sent_at = str(outcome.get("sent_at") or "")
        order.returned_at = str(outcome.get("returned_at") or "")
        if kind != "cancelled":
            await self._publish_order_result(venue, order, kind, msg, outcome)
        return {"ok": kind == "ok", "kind": kind, "msg": msg,
                "sent_at": order.sent_at, "returned_at": order.returned_at,
                "elapsed_ms": int(outcome.get("elapsed_ms") or 0),
                "order_id": order.vid if order.sent_at else "", "link_id": link_id,
                "settled_at": order.settled_at}

    async def _busy_reason(self, should_stop: Callable[[], bool]) -> str | None:
        current = self.current_order
        if current is None:
            return None
        if current.phase == "unconfirmed":
            status = await self._refresh_and_status(current)
            if should_stop():
                return "任务已停止：未发出预约请求"
            if status not in ("created", "none"):
                return "上一笔订单结果未确认，无法提交新订单"
            return None
        return "已有下单任务正在提交，请稍后"

    async def _try_order(self, order: OrderAttempt,
                         should_stop: Callable[[], bool]) -> tuple[str, str, dict]:
        started = datetime.now()
        try:
            # 最后一次停止检查与发出 POST 之间没有挂起点。
            if should_stop():
                self._release_order(order)
                return "cancelled", "任务已停止：未发出预约请求", {}
            order.phase = "sending"
            token = self.runtime.token
            reply = await self._save_order(order, token, should_stop)
            if reply.get("auth_fail"):
                # 下单保持单次发送、不重试；只恢复凭证供后续操作使用。
                await self._recover_auth(token, action="下单")
            if reply.get("sent") is False:
                # 限流放弃或等待期间停止：没有发出请求，不产生订单核对义务。
                self._release_order(order)
                order.sent_at = ""
                return "cancelled", str(reply.get("msg") or "未发出预约请求"), {}
            order.sent_at = str(reply.get("sent_at") or format_stamp())
            order.returned_at = str(reply.get("returned_at") or format_stamp())
        except asyncio.CancelledError:
            if order.phase == "preparing":
                self._release_order(order)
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
                self._release_order(order)
                kind, msg = "error", f"下单准备失败: {exc}"
            return kind, msg, {
                "sent_at": order.sent_at if kind == "uncertain" else "",
                "returned_at": order.returned_at if kind == "uncertain" else "",
                "elapsed_ms": int((datetime.now() - started).total_seconds() * 1000),
            }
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

    async def _save_order(self, order: OrderAttempt, token: str,
                          should_stop: Callable[[], bool]) -> dict:
        user = self.runtime.config.user
        reply = await save_order_once(
            vid=order.vid, venue_id=order.target.venue_id,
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
