"""Authenticated reservation requests, platform responses and Store updates."""
from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import replace
from datetime import datetime
from itertools import chain
from uuid import uuid4

from protocol.messages import Credential, ReservationSite, UserInfo

from server.core.auth import AuthError, AuthManager
from server.core.http import HttpClient, Response
from server.core.vid import VidPool, VidUnavailable
from server.data.models import (
    BookingRules, Court, CourtAvailability, Order, PendingOrder, ReservationTarget,
    Result, ResultStatus, Venue,
)
from server.data.store import Store
from server.utils.time import norm_hm

log = logging.getLogger("court")
BASE_URL = f"https://{ReservationSite.host}/api/blade-app/qywx/"
AUTH_CODES = {"401", "403"}
ORDER_CONFIRM_GRACE = 10.0


def _classify(response: Response, token: str, write: bool) -> Result:
    payload = response.data or {}
    status = response.status
    success = payload.get("success")
    message = str(payload.get("msg") or "")
    code = str(payload.get("code") or "")
    if token:
        message = message.replace(token, "[已隐藏]")
        code = code.replace(token, "[已隐藏]")
    invalid_token = "token" in message.lower() and any(
        phrase in message for phrase in ("失效", "无效", "过期"))
    if not response.sent_at:
        return Result(ResultStatus.REJECTED, response.error or "请求未发送")
    if status is None or status >= 500 or status == 408:
        kind = ResultStatus.UNKNOWN if write else ResultStatus.NETWORK_ERROR
        message = response.error or "网络异常"
    elif status == 200 and success is True:
        return Result(ResultStatus.SUCCESS, data=payload.get("data"),
                      sent_at=response.sent_at, returned_at=response.returned_at)
    elif (str(status) in AUTH_CODES or code in AUTH_CODES or
          (success is False and ("鉴权失败" in message or invalid_token))):
        kind = ResultStatus.AUTH_FAILED
        message = message or "平台鉴权失败"
    elif 200 <= status < 400 and (status != 200 or success is not False):
        kind = ResultStatus.UNKNOWN if write else ResultStatus.NETWORK_ERROR
        message = response.error or "响应缺少明确结果"
    else:
        kind = ResultStatus.REJECTED
        message = message or response.error or f"平台拒绝请求（{code or '无状态码'}）"
    return Result(kind, message, {"code": code} if code else None,
                  response.sent_at, response.returned_at)


class ReservationAPI:
    def __init__(self, http: HttpClient, auth: AuthManager, vid: VidPool, store: Store):
        self.http = http
        self.auth = auth
        self.vid = vid
        self.store = store
        self.on_settled: Callable[[str, PendingOrder, Result], None] | None = None

    async def request(
        self, endpoint: str, *, method: str = "GET", params: dict | None = None,
        payload: dict | None = None, write: bool = False, stop: asyncio.Event | None = None,
        send_before: float | None = None,
        prepare: Callable[[UserInfo], Awaitable[dict]] | None = None, timeout: float = 6.0,
    ) -> Result:
        failed_token = ""
        failed = None
        for _ in range(2):
            delay = None if send_before is None else max(0.0, send_before - time.time())
            try:
                async with asyncio.timeout(delay):
                    credential = await self._credential(stop)
            except AuthError as exc:
                return Result(ResultStatus.AUTH_FAILED, str(exc)) if failed is None else replace(
                    failed, message=f"{failed.message}；凭证恢复失败：{exc}")
            except TimeoutError:
                return failed or Result(ResultStatus.REJECTED, "已错过发送时限")
            if credential is None:
                return failed or Result(ResultStatus.REJECTED, "任务已停止，未发送请求")
            if failed is not None and credential.token == failed_token:
                break

            async def prepare_json() -> dict:
                return await prepare(credential.user)

            options = {"json": payload} if payload is not None else {}
            try:
                response = await self.http.request(
                    method, BASE_URL + endpoint,
                    params={**(params or {}), "userid": credential.user.id,
                            "token": credential.token},
                    stop=stop, send_before=send_before, timeout=timeout,
                    prepare_json=prepare_json if prepare is not None else None, **options)
            except VidUnavailable as exc:
                return Result(ResultStatus.REJECTED, str(exc)) if failed is None else replace(
                    failed, message=f"{failed.message}；没有新的验证凭证，未重发预约")
            result = _classify(response, credential.token, write)
            if result.status != ResultStatus.AUTH_FAILED:
                return result
            self.auth.invalidate(credential.token)
            failed_token, failed = credential.token, result
        assert failed is not None
        return failed

    async def _credential(self, stop: asyncio.Event | None) -> Credential | None:
        if stop is None:
            return await self.auth.get()
        if stop.is_set():
            return None
        # Cancelling this waiter leaves AuthManager's shared refresh running.
        auth = asyncio.create_task(self.auth.get())
        stopped = asyncio.create_task(stop.wait())
        try:
            await asyncio.wait((auth, stopped), return_when=asyncio.FIRST_COMPLETED)
            return None if stop.is_set() else auth.result()
        finally:
            for task in (auth, stopped):
                if not task.done():
                    task.cancel()
            await asyncio.gather(auth, stopped, return_exceptions=True)

    async def verify_user(self, token: str, user_id: str) -> UserInfo:
        response = await self.http.request(
            "GET", BASE_URL + "getUserInfoByUserid", params={"userid": user_id, "token": token})
        result = _classify(response, token, False)
        if not result.ok:
            raise AuthError(result.message)
        data = result.data
        if not isinstance(data, dict) or data.get("token") not in (None, "", token):
            raise AuthError("平台返回的凭证与提交的 Token 不一致")
        try:
            user = UserInfo.from_dict({
                key: str(data.get(source) or "") for key, source in
                (("id", "code"), ("customer_id", "id"), ("name", "name"), ("tel", "tel"))
            })
        except ValueError:
            raise AuthError("平台返回的账号资料不完整") from None
        if user.id != user_id:
            raise AuthError("Token 对应的账号与提交的账号不一致")
        return user

    async def _records(self, endpoint: str, params: dict, *, size=50, method="GET",
                       stop: asyncio.Event | None = None) -> Result:
        records = []
        for page in range(1, 101):
            result = await self.request(
                endpoint, method=method, params={**params, "current": page, "size": size},
                stop=stop, timeout=10.0 if size == 50 else 6.0)
            if not result.ok:
                return result
            data = result.data
            if not isinstance(data, dict) or not isinstance(data.get("records"), list):
                return Result(ResultStatus.REJECTED, "列表响应格式异常")
            rows = data["records"]
            records.extend(row for row in rows if isinstance(row, dict))
            try:
                complete = (page >= int(data["pages"]) if "pages" in data else
                            len(records) >= int(data.get("total") or 0))
            except (ValueError, TypeError):
                return Result(ResultStatus.REJECTED, "分页响应格式异常")
            if complete or not rows:
                return replace(result, data=records)
        return Result(ResultStatus.REJECTED, "分页超过 100 页")

    async def list_venues(self) -> Result:
        return await self._records("getAppGymPageByCustomerId", {"gymName": ""})

    async def list_courts(self, venue: Venue | str) -> Result:
        gym_id = venue.id if isinstance(venue, Venue) else venue
        return await self._records("getAppGroundPageByGymId", {
            "gymId": gym_id, "status": "", "startTime": "", "endTime": "", "groundId": "",
        }, method="POST")

    async def probe(self, venue: Venue, court: Court, date: str, *,
                    stop: asyncio.Event | None = None) -> Result:
        return await self.request("getOrderTimeConfigList", params={
            "groundId": court.id, "startDate": date, "endDate": date,
        }, timeout=4.0, stop=stop)

    async def query_court(self, venue: Venue, court: Court, date: str, *,
                          stop: asyncio.Event | None = None) -> Result:
        result = await self.probe(venue, court, date, stop=stop)
        if result.ok:
            try:
                data = result.data
                blocks = sorted((
                    {"time": norm_hm(item.get("time") or ""),
                     "endTime": norm_hm(item.get("endTime") or ""),
                     "status": item.get("status"), "customerName": item.get("customerName"),
                     "type": item.get("type")}
                    for config in data.get("configList") or [] if config.get("date") == date
                    for item in config.get("timeBlockList") or []
                ), key=lambda item: item["time"])
                rules = BookingRules.from_query(data)
            except (AttributeError, TypeError, ValueError):
                result = replace(result, status=ResultStatus.REJECTED,
                                 message="场地查询响应格式异常", data=None)
            else:
                entry = CourtAvailability(
                    datetime.fromtimestamp(result.returned_at),
                    {item["time"]: item["status"] for item in blocks}, blocks)
                self.store.availability.setdefault(venue.id, {}).setdefault(date, {})[court.id] = entry
                venue.rules = rules
                self.store.changed()
                return replace(result, data=entry)
        cached = self.store.availability.get(venue.id, {}).get(date, {})
        if result.sent_at is not None and cached.pop(court.id, None) is not None:
            self.store.changed()
        return result

    async def query_courts(
        self, venue: Venue, courts: Iterable[Court], date: str, *,
        stop: asyncio.Event | None = None, on_progress: Callable[[Court, Result], None] | None = None,
    ) -> dict[str, Result]:
        async def query(court: Court) -> tuple[str, Result]:
            result = await self.query_court(venue, court, date, stop=stop)
            if on_progress is not None:
                on_progress(court, result)
            return court.id, result

        return dict(await asyncio.gather(*(query(court) for court in courts)))

    async def refresh_courts(
        self, venue: Venue, date: str, *, stop: asyncio.Event | None = None,
        on_progress: Callable[[Court, Result], None] | None = None,
    ) -> Result:
        courts = list(venue.courts.values())
        if not courts:
            return Result(ResultStatus.REJECTED, f"{venue.label} 未配置场地", {"refreshed": 0})
        self.store.clear_availability(venue.id, date)
        first = await self.query_court(venue, courts[0], date, stop=stop)
        if first.status == ResultStatus.NETWORK_ERROR:
            log.warning("%s %s 首块场地探测失败，重试一次：%s", venue.label, date, first.message)
            first = await self.query_court(venue, courts[0], date, stop=stop)
        if on_progress is not None:
            on_progress(courts[0], first)
        if not first.ok:
            return replace(first, message=f"探测失败：{first.message}", data={"refreshed": 0})
        results = await self.query_courts(venue, courts[1:], date, stop=stop,
                                          on_progress=on_progress)
        refreshed = 1 + sum(result.ok for result in results.values())
        failure = next((result for result in results.values() if not result.ok), None)
        data = {"refreshed": refreshed}
        if failure is None:
            return Result(ResultStatus.SUCCESS, data=data)
        return Result(failure.status, f"刷新 {refreshed}/{len(courts)} 块场地成功", data)

    async def reserve(
        self, target: ReservationTarget, *, venue: Venue, date: str, link_id: str = "",
        stop: asyncio.Event | None = None, send_before: float | None = None,
    ) -> Result:
        link_id = link_id or uuid4().hex
        info = {"link_id": link_id}
        court = venue.court_by_id(target.court_id)
        if venue.id != target.venue_id or court is None:
            return Result(ResultStatus.REJECTED, "预约目标场地不存在", info)
        for key, pending in self.store.pending_orders.items():
            if pending.date == date and pending.target == target:
                return Result(ResultStatus.UNKNOWN, "相同目标已有待确认订单，请刷新订单核对",
                              {"link_id": key})
        known_orders = chain(self.store.orders.values(), self.store.unidentified_orders.values())
        if any(order.matches(target, date, court.name) for order in known_orders):
            return Result(ResultStatus.REJECTED, "相同目标已预约，请刷新订单核对", info)

        proof = ""

        async def prepare(user: UserInfo) -> dict:
            nonlocal proof
            proof = await self.vid.acquire()
            start, end = f"{date} {target.start}:00", f"{date} {target.end}:00"
            order_date = f'{date} {datetime.now().strftime("%H:%M")}:00'
            return {
                "customerEmail": "", "customerId": user.customer_id, "customerName": user.name,
                "customerTel": user.tel, "endTime": end, "groundId": court.id,
                "groundName": court.name, "groundType": "0", "gymId": venue.id, "gymName": venue.name,
                "id": proof, "isIllegal": "0", "messagePushType": "0", "orderDate": order_date,
                "startTime": start, "tmpEndTime": end, "tmpOrderDate": order_date,
                "tmpStartTime": start, "userNum": "1",
            }

        result = await self.request(
            "saveOrder", method="POST", write=True, prepare=prepare, stop=stop, send_before=send_before)
        if proof:
            result.message = result.message.replace(proof, "[已隐藏]")
        if result.ok:
            self.http.reservation_confirmed()
            # Only the server's explicit order ID identifies a cancellable order.
            raw_id = result.data.get("orderId") if isinstance(result.data, dict) else None
            order_id = str(raw_id) if raw_id and str(raw_id) != proof else ""
            order = Order(order_id, target, date, venue.name, court.name)
            if order_id:
                self.store.orders[order_id] = order
            else:
                self.store.unidentified_orders[link_id] = order
            self.store.changed()
            return replace(result, message="预约成功", data={**info, "order": order}, order_id=order_id)
        if result.status == ResultStatus.UNKNOWN:
            self.store.pending_orders[link_id] = PendingOrder(target, date, court.name)
            self.store.changed()
            result.message = f"{result.message}；订单待确认，请刷新订单核对"
        code = (result.data or {}).get("code")
        if code and code != proof:
            info["code"] = code
        return replace(result, data=info)

    @staticmethod
    def _active_order(row: dict) -> bool:
        return (str(row.get("status")) == "2" and str(row.get("isDeleted")) == "0"
                and not row.get("cancelTime"))

    async def list_orders(self, *, stop: asyncio.Event | None = None) -> Result:
        result = await self._records("getOrderPageListByParam", {
            "status": 2, "date": int(time.time() * 1000),
        }, size=20, stop=stop)
        if not result.ok:
            return result
        try:
            orders = [Order(
                str(row["id"]),
                ReservationTarget(str(row["gymId"]), str(row.get("groundId") or ""),
                                  row["startTime"][11:16], row["endTime"][11:16]),
                row["orderDate"][:10], row.get("gymName") or "", row.get("groundName") or "",
            ) for row in result.data if self._active_order(row)]
        except (KeyError, TypeError):
            return Result(ResultStatus.REJECTED, "订单响应格式异常")
        return replace(result, data=sorted(orders, key=lambda order: (order.date, order.target.start)))

    async def refresh_orders(self, *, quiet: bool = False, stop: asyncio.Event | None = None) -> Result:
        result = await self.list_orders(stop=stop)
        if not result.ok and stop is not None and stop.is_set():
            return replace(result, data={"orders": list(self.store.orders.values()), "settled": {}})
        self.store.orders_error = "" if result.ok else result.message
        settled = {}
        if result.ok:
            self.store.orders = {order.id: order for order in result.data}
            now = time.time()
            orders = self.store.orders
            for key, attempt in tuple(self.store.pending_orders.items()):
                if attempt.cancel_id:
                    if attempt.cancel_id not in orders:
                        resolution = Result(ResultStatus.SUCCESS, "退订已确认", order_id=attempt.cancel_id)
                    elif attempt.first_empty_at is None or now - attempt.first_empty_at < ORDER_CONFIRM_GRACE:
                        attempt.first_empty_at = attempt.first_empty_at or now
                        continue
                    else:
                        resolution = Result(ResultStatus.REJECTED, "订单仍存在，退订未生效",
                                            order_id=attempt.cancel_id)
                else:
                    matched = next((order for order in orders.values() if order.matches(
                        attempt.target, attempt.date, attempt.court_name)), None)
                    if matched:
                        resolution = Result(ResultStatus.SUCCESS, "订单已确认", order_id=matched.id)
                    elif attempt.first_empty_at is None or now - attempt.first_empty_at < ORDER_CONFIRM_GRACE:
                        attempt.first_empty_at = attempt.first_empty_at or now
                        continue
                    else:
                        resolution = Result(ResultStatus.REJECTED, "确认未产生订单")
                del self.store.pending_orders[key]
                settled[key] = resolution
                log.info("订单核对：%s", resolution.message)
                if self.on_settled is not None:
                    self.on_settled(key, attempt, resolution)
            today = datetime.now().date().isoformat()
            for key, local in tuple(self.store.unidentified_orders.items()):
                if local.date < today or any(order.matches(local.target, local.date, local.court_name)
                                             for order in orders.values()):
                    del self.store.unidentified_orders[key]
        else:
            log.log(logging.DEBUG if quiet else logging.WARNING, "订单查询失败：%s", result.message)
        self.store.changed()
        return replace(result, data={"orders": list(self.store.orders.values()), "settled": settled})

    async def cancel_order(self, order_id: str, *, stop: asyncio.Event | None = None) -> Result:
        key = f"cancel:{order_id}"
        if key in self.store.pending_orders:
            return Result(ResultStatus.UNKNOWN, "退订待确认，请刷新订单核对", order_id=order_id)
        order = self.store.orders.get(order_id)
        if order is None:
            refreshed = await self.refresh_orders(stop=stop)
            if not refreshed.ok:
                return refreshed
            order = self.store.orders.get(order_id)
        if order is None:
            return Result(ResultStatus.REJECTED, "该订单已不存在或不可取消")
        detail = await self.request("getOrderDetailByParam", method="POST",
                                    params={"orderId": order_id}, stop=stop)
        if not detail.ok:
            return detail
        if (not isinstance(detail.data, dict) or str(detail.data.get("id")) != order_id
                or not self._active_order(detail.data)):
            return Result(ResultStatus.REJECTED, "订单状态已变化，请刷新")
        appointment = f"{order.date.replace('-', '/')} {order.target.start}-{order.target.end}"
        result = await self.request(
            "operatOrder", method="POST", write=True, stop=stop,
            payload={**detail.data, "status": 6, "appointmentTime": appointment})
        if result.ok:
            self.store.orders.pop(order_id, None)
            result.message = "取消预约成功"
            self.store.changed()
        elif result.status == ResultStatus.UNKNOWN:
            self.store.pending_orders[key] = PendingOrder(
                order.target, order.date, order.court_name, cancel_id=order_id)
            result.message = f"{result.message}；取消未确认，请刷新订单核对"
            self.store.changed()
        log.log(logging.INFO if result.ok else logging.WARNING, "%s %s %s：%s",
                order.venue_name, order.date, order.court_name, result.message)
        return replace(result, data=None, order_id=order_id)
