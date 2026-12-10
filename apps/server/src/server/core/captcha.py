"""旋转验证码求解：生成验证码、识别旋转角度、提交模拟轨迹，返回平台签发的 VID。

    只负责一次求解，不做池化、缓存与调度；有效期与所有权由 server.core.vid 管理。
    求解与平台交互的接口地址来自预约站点，与业务请求使用同一个域名。
"""
from __future__ import annotations

import asyncio
import base64
import io
import time
from datetime import datetime
from pathlib import Path

import cv2
import numpy as np
from curl_cffi import requests as curl_requests
from PIL import Image

from protocol.messages import ReservationSite

ROOT = Path(__file__).parent
URL_GEN = f"https://{ReservationSite.host}/api/blade-base/captcha/generate/d"
URL_CHK = f"https://{ReservationSite.host}/api/blade-base/captcha/check/d"

_DB = np.load(ROOT / "fast_db.npz", allow_pickle=False)
_BG_DESCS = _DB["bg_descs"]
_REF_FFTS = _DB["ref_ffts"]
_ANGLE_BINS = int(_DB["angle_bins"][0])
_RADIAL_BINS = int(_DB["radial_bins"][0])
_DIR_SIGN = int(_DB["direction_sign"][0])


class CaptchaSolver:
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
    solver = CaptchaSolver(timeout, impersonate)
    vid = await solver.solve()
    return vid, solver.timing
