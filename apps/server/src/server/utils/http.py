"""External reservation API and captcha solving.

    Everything in this module talks to the reservation service. It performs no
    config writes, no order coordination and no task scheduling.
"""
from __future__ import annotations

import asyncio
import base64
import io
import logging
import os
import subprocess
import sys
import threading
import time
from collections import deque
from collections.abc import Callable
from datetime import datetime
from pathlib import Path

import cv2
import numpy as np
from PIL import Image
from curl_cffi import requests as curl_requests

from server.structures.venue import BookingRules, Court
from server.utils.timefmt import format_stamp, norm_hm


log = logging.getLogger("court")
ROOT = Path(__file__).parent

BASE_URL = "https://reservation.sustech.edu.cn"
RESERVATION_HOST = "reservation.sustech.edu.cn"
URL_GEN = BASE_URL + "/api/blade-base/captcha/generate/d"
URL_CHK = BASE_URL + "/api/blade-base/captcha/check/d"
URL_SAVE = BASE_URL + "/api/blade-app/qywx/saveOrder"
URL_QUERY = BASE_URL + "/api/blade-app/qywx/getOrderTimeConfigList"
URL_GYMS = BASE_URL + "/api/blade-app/qywx/getAppGymPageByCustomerId"
URL_GROUNDS = BASE_URL + "/api/blade-app/qywx/getAppGroundPageByGymId"
URL_ORDER_API = BASE_URL + "/api/blade-app/qywx/"

_REFRESH_OPERATION_BUDGET = 5.0
_REFRESH_PROCESS_TIMEOUT = 7.0
# 下单接口的全局最小发送间隔：任意两次实际发出 saveOrder 的时间差不少于该值。
_SAVE_ORDER_MIN_INTERVAL = 4.0
_save_lane = asyncio.Lock()
_save_sent_at: float | None = None
_NAV_TITLE = "场地预约"
_SEARCH_TITLE = "请输入搜索的场馆"

_cffi_session: curl_requests.AsyncSession | None = None


def get_cffi_session() -> curl_requests.AsyncSession:
    global _cffi_session
    if _cffi_session is None:
        _cffi_session = curl_requests.AsyncSession(
            impersonate="chrome", timeout=6.0, max_clients=20)
    return _cffi_session


async def close_cffi_session() -> None:
    global _cffi_session
    if _cffi_session is not None:
        try:
            await _cffi_session.close()
        except Exception:
            pass
        _cffi_session = None


_get_starts: deque = deque()
_get_lock = asyncio.Lock()


async def limited_get(url, *, court_name="", quiet: bool = False, method: str = "GET",
                       **kwargs):
    """All queries in this process share a 14 requests / 8.7 s budget.

        查询接口按平台实际实现有 GET 与 POST 两种（场地列表是 POST、参数仍在
        query string 且无请求体），二者共用同一预算。
    """
    async with _get_lock:
        while True:
            now = time.monotonic()
            while _get_starts and now - _get_starts[0] >= 8.7:
                _get_starts.popleft()
            if len(_get_starts) < 14:
                _get_starts.append(now)
                break
            delay = max(0.001, _get_starts[0] + 8.7 - now)
            log.warning("[GET限流] 14次/8.7s 已满，等待 %.0fms", delay * 1000)
            await asyncio.sleep(delay)
    name = url.rsplit("/", 1)[-1]
    tag = f"{name} {court_name}" if court_name else name
    sent = datetime.now().strftime("%H:%M:%S.%f")[:-3]
    start = time.monotonic()
    if not quiet:
        log.debug("[GET %s] → 发送 @ %s", tag, sent)
    try:
        session = get_cffi_session()
        if method.upper() == "GET":
            response = await session.get(url, **kwargs)
        else:
            response = await session.request(method.upper(), url, **kwargs)
        if not quiet:
            info = ""
            try:
                payload = response.json()
                data = payload.get("data") or {}
                if name == "getGroundDetailByParam":
                    info = f"maxDay={data.get('canOrderMaxDay')}"
                elif name != "getOrderTimeConfigList":
                    info = f"success={payload.get('success')}"
                if payload.get("success") is False:
                    info += f" code={payload.get('code')} msg={str(payload.get('msg') or '')[:60]}"
            except (ValueError, TypeError, AttributeError, KeyError):
                info = "non-json/字段异常"
            log.debug("[GET %s] ← 返回 @ %s (+%.0fms) HTTP %d %s",
                      tag, datetime.now().strftime("%H:%M:%S.%f")[:-3],
                      (time.monotonic() - start) * 1000, response.status_code, info)
        return response
    except Exception as exc:
        log.warning("[GET %s] ✗ 异常 @ %s (+%.0fms): %s",
                    name, datetime.now().strftime("%H:%M:%S.%f")[:-3],
                    (time.monotonic() - start) * 1000, exc)
        raise


AUTH_STATUS = (401, 403)


def is_auth_fail(payload: dict | None, status: int | None = None) -> bool:
    """业务接口是否因鉴权失败：HTTP 401/403，或业务响应中的鉴权错误。

        所有业务请求入口共用这一个判断，避免各处分别写状态码与 msg 匹配。
        status 为 None 表示调用方无法提供状态码（如只拿到业务响应体）；
        已由本函数标记过 auth_fail 的响应（各 *_once 的返回值）直接判为鉴权失败。
    """
    if status in AUTH_STATUS:
        return True
    payload = payload if isinstance(payload, dict) else {}
    if payload.get("auth_fail") is True:
        return True
    message = str(payload.get("msg", "") or "")
    if "鉴权失败" in message:
        return True
    low = message.lower()
    if "token" in low and ("失效" in message or "无效" in message or "过期" in message):
        return True
    return payload.get("code") in AUTH_STATUS


def auth_error(message: str) -> dict:
    """没有可用 Token：本次请求未发出，按鉴权失败返回给统一入口的调用方。"""
    return {"ok": False, "auth_fail": True, "sent": False,
            "error": message, "msg": message}


def _failed(error: str, auth_fail: bool = False) -> dict:
    return {"ok": False, "auth_fail": auth_fail, "error": error}


def classify_order_reply(reply: dict) -> tuple[str, str]:
    if reply.get("success"):
        return "ok", "✅ 预约成功"
    if reply.get("auth_fail"):
        # 鉴权已被统一入口恢复并重发一次；仍然失败说明本次请求未被受理。
        return "error", "❌ 鉴权失败（已尝试恢复 Token）"
    if reply.get("uncertain"):
        return "uncertain", "⚠ 结果不明确，正在核对订单"
    message = str(reply.get("msg", "") or "")
    for keyword in ("繁忙", "稍后", "系统忙", "请求过于", "频繁",
                    "frequent", "too many", "try again", "busy"):
        if keyword in message.lower() or keyword in message:
            return "busy", "⚠ 系统繁忙"
    if not message or message == "non-json":
        return "error", "❌ 响应异常"
    return "error", "❌ 下单失败"


async def _get_data(url: str, params: dict, what: str, method: str = "GET") -> dict:
    """一次查询接口：{ok, auth_fail, data, error}，鉴权失败由同一判断标记。"""
    try:
        response = await limited_get(url, params=params, quiet=True, timeout=10.0,
                                     method=method)
    except Exception as exc:
        return _failed(f"{what}查询网络异常: {exc}")
    try:
        payload = response.json()
    except ValueError:
        payload = None
    auth_fail = is_auth_fail(payload, response.status_code)
    if response.status_code != 200:
        return _failed(f"{what}查询 HTTP {response.status_code}", auth_fail)
    if not isinstance(payload, dict):
        return _failed(f"{what}查询返回非 JSON")
    if not payload.get("success"):
        message = str(payload.get("msg") or "").strip()
        return _failed(f"{what}查询失败: {message or payload.get('code')}", auth_fail)
    return {"ok": True, "auth_fail": False, "data": payload.get("data")}


async def _page(url: str, params: dict, what: str, method: str = "GET") -> dict:
    """分页读取一个列表接口：{ok, auth_fail, records, error}，直到取满 total 条。"""
    records: list[dict] = []
    page = 1
    while True:
        reply = await _get_data(url, {**params, "current": page, "size": 50},
                                what, method)
        if not reply["ok"]:
            return reply
        data = reply["data"]
        if not isinstance(data, dict) or not isinstance(data.get("records"), list):
            return _failed(f"{what}查询返回格式异常")
        page_records = [record for record in data["records"] if isinstance(record, dict)]
        records.extend(page_records)
        total = int(data.get("total") or 0)
        if not page_records or len(records) >= total:
            return {"ok": True, "auth_fail": False, "records": records}
        page += 1


async def list_gyms_once(
    user_id: str,
    token: str,
) -> dict:
    """Every gym the account can see; paged until `total` records are collected."""
    return await _page(URL_GYMS, {"userid": user_id, "token": token, "gymName": ""},
                       "场馆列表")


async def list_grounds_once(
    user_id: str,
    token: str,
    gym_id: str,
) -> dict:
    """Every court of one gym; paged until `total` records are collected.

        平台该接口是 POST，但参数全部放在 query string，不发送请求体，
        与 GET 的场馆列表共用查询与分页逻辑。
    """
    return await _page(URL_GROUNDS, {"userid": user_id, "token": token, "gymId": gym_id,
                                     "status": "", "startTime": "", "endTime": "",
                                     "groundId": ""}, "场地列表", method="POST")


async def get_order_once(venue_id: str, venue_name: str, court_id: str,
                         court_name: str, date: str, token: str, user_id: str,
                         timeout: float = 4.0, *, quiet: bool = False) -> dict:
    """Query one court's time blocks and the venue booking rules.

        鉴权失败（HTTP 401/403 或业务鉴权错误）统一标记 auth_fail，
        由统一入口 Operations.authenticated_request 决定是否恢复并重发。
    """
    try:
        response = await limited_get(
            URL_QUERY, court_name=f"[{venue_name}] {court_name}", quiet=quiet,
            params={"groundId": court_id, "startDate": date, "endDate": date,
                    "userid": user_id, "token": token},
            timeout=timeout)
    except Exception as exc:
        return {"ok": False, "auth_fail": False, "error": f"网络异常: {exc}"}

    try:
        payload = response.json()
    except Exception:
        payload = None
    auth_fail = is_auth_fail(payload, response.status_code)
    if response.status_code != 200:
        return {"ok": False, "auth_fail": auth_fail,
                "error": f"HTTP {response.status_code}"}
    if not isinstance(payload, dict):
        return {"ok": False, "auth_fail": False, "error": "non-json"}
    if not payload.get("success"):
        message = str(payload.get("msg", "") or "")
        return {"ok": False, "auth_fail": auth_fail,
                "error": message or f"success=false (code={payload.get('code')})"}

    avail: dict[str, str] = {}
    blocks: list[dict] = []
    for config in payload.get("data", {}).get("configList", []):
        if config.get("date") != date:
            continue
        for block in config.get("timeBlockList", []):
            start = norm_hm(block.get("time", ""))
            end = norm_hm(block.get("endTime", ""))
            avail[start] = block.get("status")
            blocks.append({
                "time": start, "endTime": end, "status": block.get("status"),
                "customerName": block.get("customerName"),
                "type": block.get("type"),
            })
    blocks.sort(key=lambda block: block["time"])
    return {"ok": True, "auth_fail": False, "avail": avail, "blocks": blocks,
            "rules": BookingRules.from_query(payload.get("data"))}


async def order_request_once(
    endpoint: str,
    *,
    method: str,
    params: dict,
    payload: dict | None,
    token: str,
    user_id: str,
) -> dict:
    """One order endpoint call: {ok, auth_fail, data, error}.

        订单列表、订单详情与取消订单共用这一次发送；鉴权失败只标记，不恢复。
    """
    url = URL_ORDER_API + endpoint
    query = {**params, "userid": user_id, "token": token}
    try:
        if method.upper() == "GET":
            response = await limited_get(url, params=query, quiet=True)
        else:
            kwargs = {"params": query}
            if payload is not None:
                kwargs["json"] = payload
            response = await get_cffi_session().post(url, **kwargs)
    except Exception as exc:
        return _failed(f"订单接口 {endpoint} 网络异常: {exc}")
    try:
        result = response.json()
    except ValueError:
        result = None
    auth_fail = is_auth_fail(result, response.status_code)
    if not isinstance(result, dict):
        return _failed(
            f"订单接口 {endpoint} 响应异常（HTTP {response.status_code}）", auth_fail)
    if response.status_code != 200 or result.get("success") is not True:
        message = result.get("msg", "未知错误")
        return _failed(
            f"订单接口 {endpoint} 失败（HTTP {response.status_code}）：{message}",
            auth_fail)
    return {"ok": True, "auth_fail": False, "data": result.get("data")}


def _save_wait() -> float:
    """距离下一次允许发送 saveOrder 还需等待的秒数；0 表示现在可以发送。"""
    if _save_sent_at is None:
        return 0.0
    return max(0.0, _SAVE_ORDER_MIN_INTERVAL - (time.monotonic() - _save_sent_at))


async def _save_slot(wait: bool, tag: str, should_stop) -> tuple[bool, str]:
    """取得下单发送权；返回 (是否可以发送, 不能发送的原因)。

        所有发送共用同一个发送时间记录。wait=True 时等待剩余间隔后重新检查任务是否
        已停止；wait=False（自动模式的首次发送）必须在触发时刻发出，间隔不足即放弃。
    """
    global _save_sent_at
    wall = datetime.now().strftime("%H:%M:%S.%f")[:-3]
    if _save_wait() <= 0:
        # 快路径：满足间隔时不做额外等待，自动模式的触发时刻不被推迟。
        _save_sent_at = time.monotonic()
        log.info("下单 %s 发送 @ %s", tag, wall)
        return True, ""
    if not wait:
        remain = _save_wait()
        log.warning("自动模式放弃本次下单：距上次下单不足 %.0fs（还需 %.1fs）",
                    _SAVE_ORDER_MIN_INTERVAL, remain)
        return False, f"距上次下单不足 {_SAVE_ORDER_MIN_INTERVAL:.0f}s，本次取消"
    async with _save_lane:
        remain = _save_wait()
        if remain > 0:
            log.info("下单限流 %s 等待 %.2fs（距上次下单不足 %.0fs）",
                     tag, remain, _SAVE_ORDER_MIN_INTERVAL)
            await asyncio.sleep(remain)
        if should_stop():
            log.info("下单 %s 等待限流期间任务已停止：未发出预约请求", tag)
            return False, "任务已停止：未发出预约请求"
        _save_sent_at = time.monotonic()
        log.info("下单 %s 发送 @ %s", tag,
                 datetime.now().strftime("%H:%M:%S.%f")[:-3])
        return True, ""


async def save_order_once(
    *, vid: str, venue_id: str, venue_name: str, court_id: str,
    court_name: str, date: str, start: str, end: str, token: str,
    user_id: str, customer_id: str, customer_name: str, customer_tel: str,
    wait: bool = True, should_stop: Callable[[], bool] = lambda: False,
) -> dict:
    """One POST saveOrder. Return the raw response dict; no events, no recovery.

        实际发送受全局最小间隔约束：wait=True 时等待剩余间隔后发送，wait=False（自动
        模式的首次发送）间隔不足时返回 {"sent": False, "msg": 原因}，调用方据此取消。
        鉴权拒绝标记 auth_fail 且不算未确认；超时与连接中断仍标记 uncertain。
    """
    start_at = f"{date} {start}:00"
    end_at = f"{date} {end}:00"
    now = datetime.now()
    order_at = datetime.strptime(start_at, "%Y-%m-%d %H:%M:%S").replace(
        hour=now.hour, minute=now.minute, second=0, microsecond=0)
    order_time = order_at.strftime("%Y-%m-%d %H:%M:%S")
    payload = {
        "customerEmail": "", "customerId": customer_id,
        "customerName": customer_name, "customerTel": customer_tel,
        "endTime": end_at, "groundId": court_id, "groundName": court_name,
        "groundType": "0", "gymId": venue_id, "gymName": venue_name,
        "id": vid, "isIllegal": "0", "messagePushType": "0",
        "orderDate": order_time, "startTime": start_at,
        "tmpEndTime": end_at, "tmpOrderDate": order_time, "tmpStartTime": start_at,
        "userNum": "1",
    }
    tag = f"[{venue_name}] {court_name}"
    allowed, reason = await _save_slot(wait, tag, should_stop)
    if not allowed:
        return {"sent": False, "msg": reason}
    sent_at = format_stamp()
    started = time.monotonic()
    log.info("→ 下单 %s 发送 @ %s (vid=%s…)", tag, sent_at[11:], vid[:8])
    try:
        response = await get_cffi_session().post(
            URL_SAVE, params={"userid": user_id, "token": token},
            json=payload, timeout=6.0)
        elapsed_ms = int((time.monotonic() - started) * 1000)
        returned_at = format_stamp()
        http_status = response.status_code
        log.info("← 下单 %s 返回 @ %s (+%dms): HTTP %d | %s",
                 tag, returned_at[11:], elapsed_ms, http_status,
                 response.text[:180])
        try:
            result = response.json()
        except Exception:
            result = {"success": False, "msg": "non-json", "uncertain": True}
    except Exception as exc:
        elapsed_ms = int((time.monotonic() - started) * 1000)
        returned_at = format_stamp()
        log.warning("✗ 下单 %s 异常 (+%dms): %s", tag, elapsed_ms, exc)
        result = {"success": False, "msg": str(exc), "uncertain": True}
        http_status = None
    if not isinstance(result, dict):
        result = {"success": False, "msg": "响应格式异常", "uncertain": True}
    if http_status is not None:
        result.setdefault("http_status", http_status)
    auth_fail = is_auth_fail(result, http_status)
    if auth_fail:
        # 明确的鉴权拒绝：请求未被受理，不属于"结果未确认"，必须走鉴权恢复。
        result["uncertain"] = False
        result["auth_fail"] = True
    else:
        result.setdefault("auth_fail", False)
    result.setdefault("sent_at", sent_at)
    result.setdefault("returned_at", returned_at)
    result.setdefault("elapsed_ms", elapsed_ms)
    return result


_DB = np.load(ROOT / "fast_db.npz", allow_pickle=False)
_BG_DESCS = _DB["bg_descs"]
_REF_FFTS = _DB["ref_ffts"]
_ANGLE_BINS = int(_DB["angle_bins"][0])
_RADIAL_BINS = int(_DB["radial_bins"][0])
_DIR_SIGN = int(_DB["direction_sign"][0])


class _CaptchaSolver:
    W, H, TRAVEL = 242, 180, 242
    BG_W, BG_H = 48, 36

    def __init__(self, timeout: float = 2.0, impersonate: str = "chrome"):
        self.timeout = timeout
        self.impersonate = impersonate
        self.timing: dict = {}

    async def solve(self) -> str:
        started = time.perf_counter()
        session = curl_requests.AsyncSession(
            impersonate=self.impersonate, timeout=self.timeout)
        try:
            cid, captcha = await self._generate(session)
            after_generate = time.perf_counter()
            start, monotonic = datetime.now(), time.monotonic()
            move_x = await asyncio.to_thread(self._recognize, captcha)
            after_recognize = time.perf_counter()
            track = await asyncio.to_thread(self._make_track_sync, move_x, monotonic)
            after_track = time.perf_counter()
            stop = datetime.now()
            vid = await self._check(session, cid, track, start, stop)
            finished = time.perf_counter()
            self.timing = {
                "imp": self.impersonate,
                "gen_ms": round((after_generate - started) * 1000, 1),
                "rec_ms": round((after_recognize - after_generate) * 1000, 1),
                "trk_ms": round((after_track - after_recognize) * 1000, 1),
                "chk_ms": round((finished - after_track) * 1000, 1),
                "total_ms": round((finished - started) * 1000, 1),
                "move_x": move_x,
            }
            return vid
        finally:
            await session.close()

    async def _generate(self, session):
        response = await session.post(URL_GEN, json={"type": "ROTATE"},
                                      timeout=self.timeout)
        response.raise_for_status()
        payload = response.json()
        if not isinstance(payload, dict):
            raise RuntimeError(f"验证码生成响应异常: {str(payload)[:180]}")
        if not payload.get("success", True):
            raise RuntimeError(f"验证码生成失败: {payload.get('msg', payload)}")
        if not isinstance(payload.get("captcha"), dict):
            raise RuntimeError(
                f"验证码数据异常: {payload.get('msg', '')} "
                f"captcha={str(payload.get('captcha'))[:100]}")
        if not payload.get("id"):
            raise RuntimeError(f"验证码缺少 id: {str(payload)[:180]}")
        return payload["id"], payload["captcha"]

    async def _check(self, session, cid, track, start, stop):
        payload = {
            "id": cid,
            "data": {
                "bgImageWidth": self.W, "bgImageHeight": self.H,
                "startTime": start.strftime("%Y-%m-%d %H:%M:%S"),
                "stopTime": stop.strftime("%Y-%m-%d %H:%M:%S"),
                "trackList": track,
            },
        }
        response = await session.post(URL_CHK, json=payload, timeout=self.timeout)
        response.raise_for_status()
        payload = response.json()
        if not payload.get("success"):
            raise RuntimeError(payload.get("msg", "验证码校验失败"))
        vid = payload.get("data")
        if not vid:
            raise RuntimeError("验证码通过但 data 为空")
        return vid

    def _recognize(self, captcha) -> int:
        background = self._prep_bg(self._decode(captcha["backgroundImage"]))
        template = self._prep_tpl(self._decode(captcha["templateImage"]))
        description = self._desc(self._gray(background))
        best = int(np.argmax(_BG_DESCS @ description))
        signature = self._sig(self._gray(template))
        correlation = np.fft.irfft(
            _REF_FFTS[best] * np.conj(np.fft.rfft(signature)), n=_ANGLE_BINS)
        index = int(np.argmax(correlation))
        if index >= _ANGLE_BINS // 2:
            index -= _ANGLE_BINS
        angle = (_DIR_SIGN * index * 360.0 / _ANGLE_BINS) % 360.0
        return int(angle / 360.0 * self.TRAVEL + 0.5)

    @staticmethod
    def _decode(uri):
        image = Image.open(io.BytesIO(base64.b64decode(uri.split(",", 1)[1])))
        image.load()
        return image

    def _prep_bg(self, image):
        image = image.convert("RGB")
        width = round(image.width * self.H / image.height)
        image = image.resize((width, self.H), Image.Resampling.LANCZOS)
        left = max(0, (width - self.W) // 2)
        return image.crop((left, 0, left + self.W, self.H)).convert("RGBA")

    def _prep_tpl(self, image):
        image = image.convert("RGBA")
        width = max(1, round(image.width * self.H / image.height))
        image = image.resize((width, self.H), Image.Resampling.LANCZOS)
        canvas = Image.new("RGBA", (self.H, self.H), (255, 255, 255, 0))
        canvas.alpha_composite(image, ((self.H - image.width) // 2, 0))
        return canvas

    @staticmethod
    def _gray(image):
        array = np.asarray(image)
        rgb = array[:, :, :3].astype(np.float32)
        if array.shape[2] == 4:
            alpha = array[:, :, 3:4].astype(np.float32) / 255.0
            rgb = rgb * alpha + 255.0 * (1 - alpha)
        return cv2.cvtColor(rgb.astype(np.uint8), cv2.COLOR_RGB2GRAY)

    def _desc(self, gray):
        small = cv2.resize(gray, (self.BG_W, self.BG_H),
                           interpolation=cv2.INTER_AREA)
        vector = small.astype(np.float32).ravel()
        vector -= vector.mean()
        norm = np.linalg.norm(vector)
        return vector / norm if norm > 1e-8 else vector

    @staticmethod
    def _sig(gray):
        height, width = gray.shape
        polar = cv2.warpPolar(
            gray.astype(np.float32), (_RADIAL_BINS, _ANGLE_BINS),
            (width / 2.0, height / 2.0), min(height, width) * 0.48,
            cv2.WARP_POLAR_LINEAR | cv2.INTER_LINEAR)
        r0, r1 = int(_RADIAL_BINS * 0.30), int(_RADIAL_BINS * 0.92)
        gradient = cv2.Sobel(polar[:, r0:r1], cv2.CV_32F, 1, 0, ksize=3)
        signature = np.mean(np.abs(gradient), axis=1)
        signature -= signature.mean()
        std = signature.std()
        return (signature / std).astype(np.float32) if std > 1e-6 else signature.astype(np.float32)

    @staticmethod
    def _make_track_sync(move_x, monotonic):
        import random as _random

        def elapsed():
            return int((time.monotonic() - monotonic) * 1000)

        out = [{"x": 0, "y": _random.randint(-2, 2), "type": "down", "t": elapsed()}]
        x = 0
        while x < move_x:
            x = min(x + (2 if _random.random() < 0.8 else 1), move_x)
            time.sleep(0.001)
            out.append({"x": x, "y": _random.randint(-2, 2),
                        "type": "move", "t": elapsed()})
        out.append({"x": move_x, "y": _random.randint(-2, 2),
                    "type": "up", "t": elapsed()})
        return out


async def get_vid_once(timeout: float = 2.0,
                       impersonate: str = "chrome") -> tuple[str, dict]:
    solver = _CaptchaSolver(timeout, impersonate)
    vid = await solver.solve()
    return vid, solver.timing
