"""Authenticated reservation requests, platform responses and Store updates."""
from __future__ import annotations

import asyncio
import logging
import os
import time
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import replace
from datetime import datetime
from hashlib import sha256

from protocol.messages import Credential, ReservationSite, UserInfo

from server.core.auth import AuthError, AuthManager
from server.core.http import HttpClient, Response
from server.core.vid import VidPool, VidUnavailable
from server.data.models import (
    BookingRules, Court, CourtAvailability, Order, ReservationTarget,
    Result, ResultStatus, Venue,
)
from server.data.store import Store
from server.utils.time import format_stamp, norm_hm

log = logging.getLogger("court")
BASE_URL = f"https://{ReservationSite.host}/api/blade-app/qywx/"
AUTH_CODES = {"401", "403"}
RESERVATION_COOLDOWN = 5.0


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
    if response.connection_failed:
        return Result(ResultStatus.NETWORK_ERROR, response.error or "连接未建立")
    if not response.sent_at:
        return Result(ResultStatus.REJECTED, response.error or "请求未发送")
    if status is None or status >= 500 or status == 408:
        kind = ResultStatus.UNKNOWN if write else ResultStatus.NETWORK_ERROR
        message = response.error or "网络异常"
    elif (str(status) in AUTH_CODES or code in AUTH_CODES or
          (success is False and ("鉴权失败" in message or invalid_token))):
        kind = ResultStatus.AUTH_FAILED
        message = message or "平台鉴权失败"
    elif status == 200 and success is True:
        return Result(ResultStatus.SUCCESS, data=payload.get("data"),
                      sent_at=response.sent_at, returned_at=response.returned_at)
    elif 200 <= status < 400 and (status != 200 or success is not False):
        kind = ResultStatus.UNKNOWN if write else ResultStatus.NETWORK_ERROR
        message = response.error or "响应缺少明确结果"
    else:
        kind = ResultStatus.REJECTED
        message = message or response.error or f"平台拒绝请求（{code or '无状态码'}）"
    return Result(kind, message, {"code": code} if code else None,
                  response.sent_at, response.returned_at, http_status=status)


class ReservationAPI:
    def __init__(self, http: HttpClient, auth: AuthManager, vid: VidPool, store: Store):
        self.http = http
        self.auth = auth
        self.vid = vid
        self.store = store

    async def request(
        self, endpoint: str, *, method: str = "GET", params: dict | None = None,
        payload: dict | None = None, write: bool = False, stop: asyncio.Event | None = None,
        prepare: Callable[[UserInfo], Awaitable[dict]] | None = None, timeout: float = 6.0,
        order_tag: str = "",
    ) -> Result:
        async def send(credential: Credential) -> Result:
            body = await prepare(credential.user) if prepare else payload
            if order_tag and (stop is None or not stop.is_set()):
                started_at = time.time()
                log.info("→ 下单 %s 发送 @ %s", order_tag, format_stamp(started_at)[11:])
            response = await self.http.request(
                method, BASE_URL + endpoint,
                params={**(params or {}), "userid": credential.user.id, "token": credential.token},
                json=body, stop=stop, timeout=timeout)
            result = _classify(response, credential.token, write)
            if order_tag and (response.sent_at or response.connection_failed):
                user = credential.user
                message = (response.data or {}).get("msg") or result.message
                message = message if isinstance(message, str) else ""
                for secret in (credential.token, body["id"], user.id, user.customer_id, user.name, user.tel):
                    if secret:
                        message = message.replace(secret, "[已隐藏]")
                        result.message = result.message.replace(secret, "[已隐藏]")
                http = f"HTTP {response.status} | " if response.status is not None else ""
                log.log(logging.INFO if result.ok else logging.WARNING,
                        "← 下单 %s 返回 @ %s (+%.0fms) | %s%s | %s", order_tag,
                        format_stamp(response.returned_at)[11:],
                        (response.returned_at - (response.sent_at or started_at)) * 1000,
                        http, result.status, " ".join(message.split())[:180])
            return result

        if stop is not None and stop.is_set():
            return Result(ResultStatus.REJECTED, "任务已停止，未发送请求")
        return await self.auth.request(send)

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

    async def probe(self, court: Court, date: str, *,
                    stop: asyncio.Event | None = None) -> Result:
        return await self.request("getOrderTimeConfigList", params={
            "groundId": court.id, "startDate": date, "endDate": date,
        }, timeout=4.0, stop=stop)

    async def query_court(self, venue: Venue, court: Court, date: str, *,
                          stop: asyncio.Event | None = None) -> Result:
        result = await self.probe(court, date, stop=stop)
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
        stop: asyncio.Event | None = None, on_progress: Callable[[], None] | None = None,
    ) -> dict[str, Result]:
        async def query(court: Court) -> tuple[str, Result]:
            result = await self.query_court(venue, court, date, stop=stop)
            if on_progress is not None:
                on_progress()
            return court.id, result

        return dict(await asyncio.gather(*(query(court) for court in courts)))

    async def refresh_courts(
        self, venue: Venue, date: str, *, stop: asyncio.Event | None = None,
        on_progress: Callable[[], None] | None = None,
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
            on_progress()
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

    @staticmethod
    def prepare_order(target: ReservationTarget, venue: Venue, court: Court, date: str) -> dict:
        start, end = f"{date} {target.start}:00", f"{date} {target.end}:00"
        return {"customerEmail": "", "endTime": end, "groundId": court.id, "groundName": court.name,
                "groundType": "0", "gymId": venue.id, "gymName": venue.name, "isIllegal": "0",
                "messagePushType": "0", "startTime": start, "tmpEndTime": end,
                "tmpStartTime": start, "userNum": "1"}

    async def reserve(
        self, target: ReservationTarget, *, venue: Venue, date: str,
        stop: asyncio.Event, prepared: dict | None = None,
        manual_timing: tuple[float, float, str] | None = None,
    ) -> Result:
        court = venue.court_by_id(target.court_id)
        if venue.id != target.venue_id or court is None:
            return Result(ResultStatus.REJECTED, "预约目标场地不存在")
        if any(order.matches(target, date, court.name) for order in self.store.orders):
            return Result(ResultStatus.REJECTED, "相同目标已预约")

        cooldown_start = time.monotonic()
        wait = self.store.last_reservation_at + RESERVATION_COOLDOWN - cooldown_start
        if wait > 0:
            log.info("预约冷却，等待 %.2fs", wait)
            await asyncio.sleep(wait)
        vid_start = time.monotonic()
        cooldown = vid_start - cooldown_start if wait > 0 else 0.0
        try:
            proof = await self.vid.acquire(stop)
        except VidUnavailable as exc:
            log.warning("%s 无法提交预约：%s", venue.label, exc)
            return Result(ResultStatus.REJECTED, str(exc))
        vid_elapsed = time.monotonic() - vid_start
        prepared = prepared or self.prepare_order(target, venue, court, date)
        tag = (f"{venue.label} {court.name}（编号 {court.no}） {date} {target.start}–{target.end} "
               f"(vid={sha256(proof.encode()).hexdigest()[:8]})")
        order_date = f'{date} {datetime.now().strftime("%H:%M")}:00'

        async def prepare(user: UserInfo) -> dict:
            nonlocal manual_timing
            body = {**prepared, "customerId": user.customer_id, "customerName": user.name,
                    "customerTel": user.tel, "id": proof, "orderDate": order_date,
                    "tmpOrderDate": order_date}
            if manual_timing is not None and not stop.is_set():
                registered_at, started_at, holder = manual_timing
                manual_timing = None  # 仅统计首次发送，跳过鉴权和网络重试
                total = time.monotonic() - registered_at
                if total > 0.2:
                    queued = started_at - registered_at
                    occupied = f" | 占用任务{holder}" if queued > 0.2 else ""
                    preparation = total - queued - cooldown - vid_elapsed
                    log.info("手动预约耗时 | 总计%.0fms | 调度%.0fms%s | 冷却%.0fms | VID %.0fms | 鉴权及准备%.0fms",
                             total * 1000, queued * 1000, occupied, cooldown * 1000,
                             vid_elapsed * 1000, preparation * 1000)
            return body

        async def submit() -> Result:
            return await self.request("saveOrder", method="POST", write=True,
                                      prepare=prepare, stop=stop, order_tag=tag)

        result = await submit()
        retryable = result.status == ResultStatus.NETWORK_ERROR or (
            result.status == ResultStatus.UNKNOWN and result.http_status in (None, 502)
            and os.getenv("BADMINTON_ORDER_VID_IDEMPOTENT") == "1")
        if retryable and not stop.is_set():
            log.warning("%s 等待 1s 后重发一次 | %s", tag, result.message)
            await asyncio.sleep(1)
            if not stop.is_set():
                retry = await submit()
                if retry.ok or result.status != ResultStatus.UNKNOWN:
                    result = retry
        if not result.ok:
            if result.status == ResultStatus.UNKNOWN:
                result.message = f"{result.message}；预约结果未知"
            return replace(result, data=None)

        data = result.data if isinstance(result.data, dict) else {}
        order_id = str(data.get("id") or data.get("orderId") or "")
        order = self._read_order({
            "id": order_id, "gymId": data.get("gymId") or target.venue_id,
            "groundId": data.get("groundId") or target.court_id,
            "startTime": data.get("startTime") or prepared["startTime"],
            "endTime": data.get("endTime") or prepared["endTime"], "orderDate": data.get("orderDate") or date,
            "gymName": data.get("gymName") or venue.name, "groundName": data.get("groundName") or court.name,
        })
        if order_id:
            self.store.orders = [row for row in self.store.orders if row.id != order_id]
        self.store.orders.append(order)
        self.store.orders.sort(key=lambda row: (row.date, row.target.start))
        self.store.last_reservation_at = time.monotonic()
        self.store.changed()
        return replace(result, message="预约成功", data=order)

    @staticmethod
    def _active_order(row: dict) -> bool:
        return (str(row.get("status")) == "2" and str(row.get("isDeleted")) == "0"
                and not row.get("cancelTime"))

    @staticmethod
    def _read_order(row: dict) -> Order:
        return Order(
            str(row["id"]),
            ReservationTarget(str(row["gymId"]), str(row.get("groundId") or ""),
                              str(row["startTime"])[11:16], str(row["endTime"])[11:16]),
            str(row["orderDate"])[:10], row.get("gymName") or "", row.get("groundName") or "",
        )

    async def list_orders(self, *, stop: asyncio.Event | None = None) -> Result:
        result = await self._records("getOrderPageListByParam", {
            "status": 2, "date": int(time.time() * 1000),
        }, size=20, stop=stop)
        if not result.ok:
            return result
        try:
            orders = [self._read_order(row) for row in result.data if self._active_order(row)]
        except (KeyError, TypeError):
            return Result(ResultStatus.REJECTED, "订单响应格式异常")
        return replace(result, data=sorted(orders, key=lambda order: (order.date, order.target.start)))

    async def refresh_orders(self, *, quiet: bool = False, stop: asyncio.Event | None = None) -> Result:
        result = await self.list_orders(stop=stop)
        if result.ok:
            self.store.orders = result.data
            self.store.orders_known = True
            self.store.orders_error = ""
        elif stop is None or not stop.is_set():
            self.store.orders_error = result.message
            log.log(logging.DEBUG if quiet else logging.WARNING, "订单查询失败：%s", result.message)
        self.store.changed()
        return result

    async def cancel_order(self, order_id: str, *, stop: asyncio.Event | None = None) -> Result:
        order = next((order for order in self.store.orders if order.id == order_id), None)
        detail = await self.request("getOrderDetailByParam", method="POST",
                                    params={"orderId": order_id}, stop=stop)
        if not detail.ok:
            return detail
        if (not isinstance(detail.data, dict) or str(detail.data.get("id")) != order_id
                or not self._active_order(detail.data)):
            return Result(ResultStatus.REJECTED, "订单状态已变化，请刷新")
        try:
            order = order or self._read_order(detail.data)
        except (KeyError, TypeError):
            return Result(ResultStatus.REJECTED, "订单详情缺少退订所需字段")
        appointment = f"{order.date.replace('-', '/')} {order.target.start}-{order.target.end}"
        result = await self.request(
            "operatOrder", method="POST", write=True, stop=stop,
            payload={**detail.data, "status": 6, "appointmentTime": appointment})
        if result.ok:
            self.store.orders = [row for row in self.store.orders if row.id != order_id]
            result.message = "取消预约成功"
            self.store.changed()
        elif result.status == ResultStatus.UNKNOWN:
            result.message = f"{result.message}；取消结果未知"
        log.log(logging.INFO if result.ok else logging.WARNING, "%s %s %s：%s",
                order.venue_name, order.date, order.court_name, result.message)
        return replace(result, data=None)
