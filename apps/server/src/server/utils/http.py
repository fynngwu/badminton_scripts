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
from datetime import datetime
from pathlib import Path

import cv2
import numpy as np
from PIL import Image
from curl_cffi import requests as curl_requests

from server.structures import config
from server.structures.court import BookingRules, Court
from server.utils.timefmt import format_stamp, norm_hm


log = logging.getLogger("court")
ROOT = Path(__file__).parent

BASE_URL = "https://reservation.sustech.edu.cn"
RESERVATION_HOST = "reservation.sustech.edu.cn"
URL_GEN = BASE_URL + "/api/blade-base/captcha/generate/d"
URL_CHK = BASE_URL + "/api/blade-base/captcha/check/d"
URL_SAVE = BASE_URL + "/api/blade-app/qywx/saveOrder"
URL_QUERY = BASE_URL + "/api/blade-app/qywx/getOrderTimeConfigList"

_REFRESH_OPERATION_BUDGET = 5.0
_REFRESH_PROCESS_TIMEOUT = 7.0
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


async def limited_get(url, *, court_name="", quiet: bool = False, **kwargs):
    """All GETs in this process share a 14 requests / 8.7 s budget."""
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
        response = await get_cffi_session().get(url, **kwargs)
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


def is_auth_fail(payload: dict) -> bool:
    message = str(payload.get("msg", "") or "")
    if "鉴权失败" in message:
        return True
    low = message.lower()
    if "token" in low and ("失效" in message or "无效" in message or "过期" in message):
        return True
    return payload.get("code") in (401, 403)


def classify_order_reply(reply: dict) -> tuple[str, str]:
    if reply.get("success"):
        return "ok", "✅ 预约成功"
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


async def get_order_once(venue_id: str, venue_name: str, court: Court, date: str,
                         token: str, user_id: str, timeout: float = 4.0, *,
                         quiet: bool = False) -> dict:
    """Query one court's time blocks and the venue booking rules."""
    try:
        response = await limited_get(
            URL_QUERY, court_name=f"[{venue_name}] {court.name}", quiet=quiet,
            params={"groundId": court.id, "startDate": date, "endDate": date,
                    "userid": user_id, "token": token},
            timeout=timeout)
    except Exception as exc:
        return {"ok": False, "auth_fail": False, "error": f"网络异常: {exc}"}

    if response.status_code != 200:
        return {"ok": False, "auth_fail": False, "error": f"HTTP {response.status_code}"}
    try:
        payload = response.json()
    except Exception:
        return {"ok": False, "auth_fail": False, "error": "non-json"}
    if not payload.get("success"):
        message = str(payload.get("msg", "") or "")
        return {"ok": False, "auth_fail": is_auth_fail(payload),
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
                "customerCode": block.get("customerCode"),
                "customerTel": block.get("customerTel"),
                "type": block.get("type"),
            })
    blocks.sort(key=lambda block: block["time"])
    return {"ok": True, "auth_fail": False, "avail": avail, "blocks": blocks,
            "rules": BookingRules.from_query(payload.get("data"))}


async def save_order_once(
    *, vid: str, venue_id: str, venue_name: str, court: Court, date: str,
    start: str, end: str, token: str,
    user_id: str, customer_id: str, customer_name: str, customer_tel: str,
) -> dict:
    """One POST saveOrder. Return the raw response dict; no events, no retry."""
    start_at = f"{date} {start}:00"
    end_at = f"{date} {end}:00"
    now = datetime.now()
    order_at = datetime.strptime(start_at, "%Y-%m-%d %H:%M:%S").replace(
        hour=now.hour, minute=now.minute, second=0, microsecond=0)
    order_time = order_at.strftime("%Y-%m-%d %H:%M:%S")
    payload = {
        "customerEmail": "", "customerId": customer_id,
        "customerName": customer_name, "customerTel": customer_tel,
        "endTime": end_at, "groundId": court.id, "groundName": court.name,
        "groundType": "0", "gymId": venue_id, "gymName": venue_name,
        "id": vid, "isIllegal": "0", "messagePushType": "0",
        "orderDate": order_time, "startTime": start_at,
        "tmpEndTime": end_at, "tmpOrderDate": order_time, "tmpStartTime": start_at,
        "userNum": "1",
    }
    sent_at = format_stamp()
    started = time.monotonic()
    tag = f"[{venue_name}] {court.name}"
    log.info("→ 下单 %s 发送 @ %s (vid=%s…)", tag, sent_at[11:], vid[:8])
    try:
        response = await get_cffi_session().post(
            URL_SAVE, params={"userid": user_id, "token": token},
            json=payload, timeout=6.0)
        elapsed_ms = int((time.monotonic() - started) * 1000)
        returned_at = format_stamp()
        log.info("← 下单 %s 返回 @ %s (+%dms): HTTP %d | %s",
                 tag, returned_at[11:], elapsed_ms, response.status_code,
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
    if not isinstance(result, dict):
        result = {"success": False, "msg": "响应格式异常", "uncertain": True}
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



def _forward_worker_log(stream) -> None:
    for line in stream:
        level, separator, message = line.partition("\t")
        if separator and level in {"DEBUG", "INFO", "WARNING", "CRITICAL"}:
            log.log(getattr(logging, level), message.rstrip("\r\n"))
        elif line.strip():
            log.info("[refresh-worker] %s", line.rstrip("\r\n"))


def refresh_window() -> bool:
    cmd = [sys.executable, "-u", str(ROOT / "refresh_window.py"),
           RESERVATION_HOST, _NAV_TITLE, _SEARCH_TITLE,
           f"{_REFRESH_OPERATION_BUDGET:g}"]
    env = {**os.environ, "PYTHONIOENCODING": "utf-8"}
    try:
        proc = subprocess.Popen(
            cmd, cwd=ROOT, env=env, stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
            text=True, encoding="utf-8", errors="replace",
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except Exception:
        log.exception("[refresh] 启动窗口刷新子进程失败")
        return False
    reader = threading.Thread(
        target=_forward_worker_log, args=(proc.stderr,), daemon=True)
    timed_out = False
    try:
        reader.start()
        proc.wait(timeout=_REFRESH_PROCESS_TIMEOUT)
    except subprocess.TimeoutExpired:
        timed_out = True
    finally:
        if proc.poll() is None:
            proc.kill()
            try:
                proc.wait(timeout=5.0)
            except subprocess.TimeoutExpired:
                log.critical("[refresh] 子进程 PID=%d 终止后仍未退出", proc.pid)
        if reader.is_alive():
            reader.join(timeout=2.0)
        try:
            proc.stderr.close()
        except Exception:
            pass
    if timed_out:
        log.critical(
            "[refresh] 子进程超过 %.1fs 未退出（窗口操作预算 %.1fs），已请求终止",
            _REFRESH_PROCESS_TIMEOUT, _REFRESH_OPERATION_BUDGET)
        return False
    if proc.returncode != 0:
        log.warning("[refresh] 子进程未确认发送 Ctrl+R（exit=%s）", proc.returncode)
        return False
    return True


async def fetch_token_via_window(*, wait: float, rounds: int) -> tuple[str, int]:
    old = str(config.read_config_dict().get("order", {}).get("token", "") or "")
    for round_no in range(1, rounds + 1):
        log.info("会话刷新 %d/%d：触发窗口刷新，最多等待 %.1fs 捕获新凭证",
                 round_no, rounds, wait)
        started = time.monotonic()
        try:
            sent = await asyncio.to_thread(refresh_window)
        except Exception as exc:
            sent = True
            log.warning("预约窗口刷新异常: %s", exc)
        refresh_ms = (time.monotonic() - started) * 1000
        if not sent:
            log.warning("预约窗口未确认发送 Ctrl+R，仍检查本轮是否捕获新凭证")
        capture_started = time.monotonic()
        deadline = time.monotonic() + wait
        while True:
            try:
                token = str(
                    config.read_config_dict().get("order", {}).get("token", "") or "")
            except Exception:
                token = ""
            if token and token != old:
                log.info(
                    "✅ Token 已更新（第 %d 轮）: %s...（窗口操作 %.0fms，"
                    "刷新后捕获 %.0fms，合计 %.0fms）",
                    round_no, token[:8], refresh_ms,
                    (time.monotonic() - capture_started) * 1000,
                    refresh_ms + (time.monotonic() - capture_started) * 1000)
                return token, round_no
            if time.monotonic() >= deadline:
                break
            await asyncio.sleep(0.1)
        log.warning("第 %d/%d 轮未获得新 Token（等待 %.1fs）", round_no, rounds, wait)
    raise RuntimeError(f"{rounds} 轮会话刷新均未获得新 Token（每轮最多等待 {wait:.1f}s）")
