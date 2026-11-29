"""utils.py — 稳定原子能力层

    Engine 决定何时调用、调几次、调用后状态怎么变。

依赖：
    pip install pywinauto curl_cffi opencv-python-headless pillow numpy
"""
from __future__ import annotations

import asyncio
import base64
import io
import logging
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
from collections import deque
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

import cv2
import numpy as np
from PIL import Image
from curl_cffi import requests as curl_requests

try:
    import tomllib
except ImportError:
    import tomli as tomllib  # type: ignore


log = logging.getLogger("court")


# ══════════════════════════════════════════════════════
# 路径 / 常量
# ══════════════════════════════════════════════════════
ROOT        = Path(__file__).parent
CONFIG_PATH = ROOT / "config.toml"

BASE_URL  = "https://reservation.sustech.edu.cn"
URL_GEN   = BASE_URL + "/api/blade-base/captcha/generate/d"
URL_CHK   = BASE_URL + "/api/blade-base/captcha/check/d"
URL_SAVE  = BASE_URL + "/api/blade-app/qywx/saveOrder"
URL_QUERY = BASE_URL + "/api/blade-app/qywx/getOrderTimeConfigList"

MITM_HOST     = "127.0.0.1"
MITM_PORT     = 8080
MITM_UPSTREAM = os.environ.get("MITM_UPSTREAM", "")
# mitmdump 启动横幅上的规则摘要，诊断报告据此判断抓不到 Token 的方向问题。
MITM_HINT = "规则模式/Allow（Go 不会向非规则流量提供 /__mitmproxy__/hint）"

RESERVATION_HOST = "reservation.sustech.edu.cn"




# 场馆类别：决定检漏、跨天自动启动等场馆级行为；场馆 id 与场地映射来自配置。
VENUE_CATEGORIES = ("badminton", "tennis")


@dataclass(frozen=True)
class Court:
    """某场馆下的一块运动场地。编号是字符串，显示名称独立保存。"""

    no: str       # 场地编号："1"…"10"、"A"、"B"
    id: str       # 服务端 groundId，必须保持字符串
    name: str     # 显示名称："3号场"、"练习场A场"


# ══════════════════════════════════════════════════════
# 配置文件读写（原子操作）
# ══════════════════════════════════════════════════════
def read_config_dict(path: Path | None = None) -> dict:
    return tomllib.loads(_config_path(path).read_text(encoding="utf-8"))


def read_config_dict_text(path: Path | None = None) -> str:
    return _config_path(path).read_text(encoding="utf-8")


def _config_path(path: Path | None = None) -> Path:
    # 每次调用都读模块属性：mitm 插件与服务端必须看同一个 CONFIG_PATH。
    return path or CONFIG_PATH


def tomllib_loads(text: str) -> dict:
    try:
        return tomllib.loads(text)
    except tomllib.TOMLDecodeError:
        # 旧版 frontend 曾把 JSON 数组写进 TOML，这一现象本身不构成结构变更信号。
        cleaned = re.sub(r"(?m)^\s*court_order\s*=.*\r?\n?", "", text)
        if cleaned == text:
            raise
        return tomllib.loads(cleaned)


def is_legacy_config(text: str) -> bool:
    """旧版单场馆结构：有平铺的 [courts]，或缺少 [venues.badminton]。

    以 tomllib 解析结果为准，注释里出现 [venues.*] 之类的文字不会误判。
    无法解析的文件算"没法用"，按旧结构处理：只读展示，拒绝写入与迁移。
    """
    try:
        data = tomllib_loads(text)
    except tomllib.TOMLDecodeError:
        return True
    return "courts" in data or "badminton" not in (data.get("venues") or {})


def _duplicate_tables(text: str) -> list[str]:
    seen: set[str] = set()
    duplicated: list[str] = []
    for line in text.splitlines():
        match = re.match(r"^\s*\[([^\[\]]+)\]\s*(#.*)?$", line)
        if not match:
            continue
        name = match.group(1).strip()
        if name in seen:
            duplicated.append(name)
        seen.add(name)
    return duplicated


def _section_bounds(lines: list[str], header: str) -> tuple[int, int]:
    """返回 section 主体所在的行区间 [start, end)，end 是下一个表头或 EOF。"""
    match = re.compile(rf"^\s*\[{re.escape(header)}\]\s*(#.*)?$")
    for start, line in enumerate(lines):
        if match.match(line):
            end = start + 1
            while end < len(lines) and not re.match(r"^\s*\[", lines[end]):
                end += 1
            return start + 1, end
    raise RuntimeError(f"config.toml 缺少 [{header}]")


def _quote(value: str) -> str:
    return '"' + str(value).replace("\\", "\\\\").replace('"', '\\"') + '"'


# ══════════════════════════════════════════════════════
# 配置文件读写（读改写，原子替换）
#
#   热重载读的是文件本身，所以写入必须走"读 → 改 → 校验 → 原子替换 + 保留 mtime"，
#   否则两次写会互相覆盖，且会触发一次多余的"用户改了配置"重载。
# ══════════════════════════════════════════════════════
def _update_config(apply, path: Path | None = None) -> None:
    """apply(lines) -> lines：对文件内容的全部修改一次性执行。"""
    from state import LEGACY_MIGRATION_ERROR

    path = _config_path(path)
    previous = path.stat()
    text = path.read_text(encoding="utf-8")
    duplicates = _duplicate_tables(text)
    if duplicates:
        # 重复表头只会在读取失败时才出现：配置因此不可用，宁可拒绝写入。
        raise RuntimeError(f"config.toml 存在重复的表头（{', '.join(duplicates)}），"
                           f"请先修复后再保存")
    if is_legacy_config(text):
        raise RuntimeError(LEGACY_MIGRATION_ERROR)
    new_text = "\n".join(apply(text.splitlines())) + "\n"
    if new_text != text:
        replace_config_file(path, new_text, previous)


def replace_config_file(path: Path, text: str, previous, *,
                        preserve_mtime: bool = True) -> None:
    probe = tomllib_loads(text)
    if not probe:
        raise RuntimeError("config.toml 写入内容无法解析，已放弃写入")
    tmp = path.with_name(path.name + f".tmp-{os.getpid()}")
    try:
        tmp.write_text(text, encoding="utf-8")
        for attempt in range(5):
            try:
                os.replace(tmp, path)
                break
            except PermissionError:
                if attempt == 4:
                    raise RuntimeError(
                        "config.toml 正被其他程序占用，请关闭正在编辑它的程序后重试")
                time.sleep(0.1)
        if preserve_mtime:
            os.utime(path, ns=(previous.st_atime_ns, previous.st_mtime_ns))
    finally:
        tmp.unlink(missing_ok=True)


class ConfigWrite:
    """一次 config.toml 修改：在哪张表、写哪个键、值是什么。"""

    def __init__(self, section: str, key: str, value):
        self.section, self.key, self.value = section, key, value

    def apply(self, lines: list[str]) -> list[str]:
        """把这次修改应用到 lines，返回新的行列表（不原地修改）。"""
        if isinstance(self.value, bool):
            rendered = f"{self.key} = {'true' if self.value else 'false'}"
        elif isinstance(self.value, int):
            rendered = f"{self.key} = {self.value}"
        else:
            rendered = f"{self.key} = {_quote(self.value)}"
        try:
            start, end = _section_bounds(lines, self.section)
        except RuntimeError:
            # 缺少目标表时追加到文件末尾，不破坏既有内容。
            return lines + ["", f"[{self.section}]", rendered]
        for i in range(start, end):
            if re.match(rf"^\s*{re.escape(self.key)}\s*=", lines[i]):
                lines[i] = rendered
                return lines
        # 插到段内最后一个非空行之后，避免粘在表头注释或下个段头下面。
        pos = start
        for i in range(start, end):
            if lines[i].strip() and not lines[i].lstrip().startswith("#"):
                pos = i + 1
        lines.insert(pos, rendered)
        return lines


def write_string(section: str, key: str, value: str, path: Path | None = None) -> None:
    _update_config(ConfigWrite(section, key, value).apply, path)


def write_config(*writes: ConfigWrite, path: Path | None = None) -> None:
    """一次读改写写入多处修改：全部生效，或者文件完全不变。"""
    def apply(lines: list[str]) -> list[str]:
        for write in writes:
            lines = write.apply(lines)
        return lines

    _update_config(apply, path)


def write_int(section: str, key: str, value: int, path: Path | None = None) -> None:
    _update_config(ConfigWrite(section, key, int(value)).apply, path)


def write_bool(section: str, key: str, value: bool, path: Path | None = None) -> None:
    _update_config(ConfigWrite(section, key, bool(value)).apply, path)


def refresh_user(token: str, profile: dict, path: Path | None = None) -> None:
    """用户资料 + Token 的一次原子写入：字段值没变就不碰文件。

    旧版此处在顶层写入任何名字叫 token 的字段；新版只写 [order].token，
    且在其它字段都没变化时完全不写文件，mtime 不变，不会触发一次配置重载。
    """
    try:
        data = read_config_dict(path)
        same = str(data.get("order", {}).get("token", "") or "") == token
        if same and all(str((data.get("user") or {}).get(k) or "") == v
                        for k, v in profile.items()):
            return
    except (OSError, tomllib.TOMLDecodeError, ValueError):
        pass

    def mutate(lines: list[str]) -> list[str]:
        for section, key in (("user", "id"), ("user", "customer_id"),
                             ("user", "name"), ("user", "tel")):
            lines = ConfigWrite(section, key, profile[key]).apply(lines)
        return ConfigWrite("order", "token", token).apply(lines)

    _update_config(mutate, path)


# ══════════════════════════════════════════════════════
# Token 自检与自动获取（服务端已进入迁移窗口的旧结构无法配置网球场）
# ══════════════════════════════════════════════════════
def resolve_token() -> str:
    """读取当前 Token。

    返回文件里 [order].token 的实际值；空串说明 Token 还没有写入配置
    （Windows 上写入失败时文件里仍是旧值或空值），由调用方判断。
    """
    from state import LEGACY_MIGRATION_ERROR

    text = read_config_dict_text()
    if is_legacy_config(text):
        raise RuntimeError(LEGACY_MIGRATION_ERROR)
    return str((tomllib_loads(text).get("order") or {}).get("token") or "")


async def fetch_token_via_window(*, wait: float, rounds: int,
                                 log: logging.Logger) -> tuple[str, int]:
    """反复刷新窗口直到拿到新 Token。

    返回 (token, 实际刷新轮数)；失败抛 RuntimeError。
    """
    from state import LEGACY_MIGRATION_ERROR

    if is_legacy_config(read_config_dict_text()):
        raise RuntimeError(LEGACY_MIGRATION_ERROR)
    old = str(read_config_dict().get("order", {}).get("token", "") or "")
    for round_no in range(1, rounds + 1):
        log.info("会话刷新 %d/%d：触发窗口刷新，最多等待 %.1fs 捕获新凭证",
                 round_no, rounds, wait)
        started = time.monotonic()
        try:
            sent = await asyncio.to_thread(refresh_window)
        except Exception as exc:
            # 窗口线程异常时无法判断页面是否已被操作，按可能产生凭证处理。
            sent = True
            log.warning("预约窗口刷新异常: %s", exc)
        refresh_ms = (time.monotonic() - started) * 1000
        if not sent:
            log.warning("预约窗口未确认发送 Ctrl+R，仍检查本轮是否捕获新凭证")

        capture_started = time.monotonic()
        deadline = time.monotonic() + wait
        while True:
            # 同一轮内的多次观察（A、A、A、B）只有不同于原值的 B 算成功。
            try:
                token = str(read_config_dict().get("order", {}).get("token", "") or "")
            except (OSError, tomllib.TOMLDecodeError):
                token = ""
            if token and token != old:
                log.info("✅ Token 已更新（第 %d 轮）: %s...（窗口操作 %.0fms，"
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


# ══════════════════════════════════════════════════════
# HTTP 客户端（curl_cffi AsyncSession 全局单例）
#
#   * 默认 HTTP/2（curl_cffi 文档明确）
#   * impersonate="chrome"：与 VID 池 worker-1 同源指纹
#   * 全局单例 → getOrder / saveOrder 复用同一条 TCP+TLS+H2 连接
# ══════════════════════════════════════════════════════
_cffi_session: curl_requests.AsyncSession | None = None


def get_cffi_session() -> curl_requests.AsyncSession:
    global _cffi_session
    if _cffi_session is None:
        _cffi_session = curl_requests.AsyncSession(
            impersonate="chrome",
            timeout=6.0,
            max_clients=20,
        )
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
    """同进程所有 GET 共用限流：任意 8.7 秒内最多 14 次起发。"""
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
        r = await get_cffi_session().get(url, **kwargs)
        if not quiet:
            info = ""
            try:
                j = r.json()
                data = j.get("data") or {}
                if name == "getGroundDetailByParam":
                    info = f"maxDay={data.get('canOrderMaxDay')}"
                elif name != "getOrderTimeConfigList":
                    info = f"success={j.get('success')}"
                if j.get("success") is False:
                    info += f" code={j.get('code')} msg={str(j.get('msg') or '')[:60]}"
            except (ValueError, TypeError, AttributeError, KeyError):
                info = "non-json/字段异常"
            log.debug("[GET %s] ← 返回 @ %s (+%.0fms) HTTP %d %s",
                     tag, datetime.now().strftime("%H:%M:%S.%f")[:-3],
                     (time.monotonic() - start) * 1000, r.status_code, info)
        return r
    except Exception as e:
        log.warning("[GET %s] ✗ 异常 @ %s (+%.0fms): %s",
                    name, datetime.now().strftime("%H:%M:%S.%f")[:-3],
                    (time.monotonic() - start) * 1000, e)
        raise


# ══════════════════════════════════════════════════════
# 纯函数小工具
# ══════════════════════════════════════════════════════
def format_stamp(dt: datetime | None = None) -> str:
    """本地时间字符串，精确到毫秒。"""
    return (dt or datetime.now()).strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]


def norm_hm(t: str) -> str:
    if not t or ":" not in t:
        return t
    h, m = t.split(":", 1)
    return f"{h.zfill(2)}:{m}" if h.isdigit() else t


def is_auth_fail(j: dict) -> bool:
    msg = str(j.get("msg", "") or "")
    if "鉴权失败" in msg:
        return True
    low = msg.lower()
    if "token" in low and ("失效" in msg or "无效" in msg or "过期" in msg):
        return True
    if j.get("code") in (401, 403):
        return True
    return False


def classify_order_reply(r: dict) -> tuple[str, str]:
    """saveOrder 返回分类：ok / busy / uncertain / error"""
    if r.get("success"):
        return "ok", "✅ 预约成功"
    if r.get("uncertain"):
        return "uncertain", "⚠ 结果不明确，正在核对订单"
    msg = str(r.get("msg", "") or "")
    for kw in ("繁忙", "稍后", "系统忙", "请求过于", "频繁",
               "frequent", "too many", "try again", "busy"):
        if kw in msg.lower() or kw in msg:
            return "busy", "⚠ 系统繁忙"
    if not msg or msg == "non-json":
        return "error", "❌ 响应异常"
    return "error", "❌ 下单失败"


# ══════════════════════════════════════════════════════
# 验证码 ROTATE 求解（curl_cffi，默认 HTTP/2）
# ══════════════════════════════════════════════════════
_DB = np.load(ROOT / "fast_db.npz", allow_pickle=False)
_BG_DESCS    = _DB["bg_descs"]
_REF_FFTS    = _DB["ref_ffts"]
_ANGLE_BINS  = int(_DB["angle_bins"][0])
_RADIAL_BINS = int(_DB["radial_bins"][0])
_DIR_SIGN    = int(_DB["direction_sign"][0])


class _CaptchaSolver:
    W, H, TRAVEL = 242, 180, 242
    BG_W, BG_H   = 48, 36

    def __init__(self, timeout: float = 2.0, impersonate: str = "chrome"):
        self.timeout = timeout
        self.impersonate = impersonate
        self.timing: dict = {}

    async def solve(self) -> str:
        t0 = time.perf_counter()
        session = curl_requests.AsyncSession(
            impersonate=self.impersonate,
            timeout=self.timeout,
        )
        try:
            cid, cap = await self._generate(session)
            t1 = time.perf_counter()

            start, mono = datetime.now(), time.monotonic()
            move_x = await asyncio.to_thread(self._recognize, cap)
            t2 = time.perf_counter()

            track = await asyncio.to_thread(self._make_track_sync, move_x, mono)
            t3 = time.perf_counter()

            stop = datetime.now()
            vid = await self._check(session, cid, track, start, stop)
            t4 = time.perf_counter()

            self.timing = {
                "imp":      self.impersonate,
                "gen_ms":   round((t1 - t0) * 1000, 1),
                "rec_ms":   round((t2 - t1) * 1000, 1),
                "trk_ms":   round((t3 - t2) * 1000, 1),
                "chk_ms":   round((t4 - t3) * 1000, 1),
                "total_ms": round((t4 - t0) * 1000, 1),
                "move_x":   move_x,
            }
            return vid
        finally:
            await session.close()

    async def _generate(self, session):
        r = await session.post(URL_GEN, json={"type": "ROTATE"},
                               timeout=self.timeout)
        r.raise_for_status()
        j = r.json()
        if not isinstance(j, dict):
            raise RuntimeError(f"验证码生成响应异常: {str(j)[:180]}")
        if not j.get("success", True):
            raise RuntimeError(f"验证码生成失败: {j.get('msg', j)}")
        if not isinstance(j.get("captcha"), dict):
            raise RuntimeError(
                f"验证码数据异常: {j.get('msg', '')} "
                f"captcha={str(j.get('captcha'))[:100]}")
        if not j.get("id"):
            raise RuntimeError(f"验证码缺少 id: {str(j)[:180]}")
        return j["id"], j["captcha"]

    async def _check(self, session, cid, track, start, stop):
        payload = {
            "id": cid,
            "data": {
                "bgImageWidth":  self.W,
                "bgImageHeight": self.H,
                "startTime": start.strftime("%Y-%m-%d %H:%M:%S"),
                "stopTime":  stop.strftime("%Y-%m-%d %H:%M:%S"),
                "trackList": track,
            },
        }
        r = await session.post(URL_CHK, json=payload, timeout=self.timeout)
        r.raise_for_status()
        j = r.json()
        if not j.get("success"):
            raise RuntimeError(j.get("msg", "验证码校验失败"))
        vid = j.get("data")
        if not vid:
            raise RuntimeError("验证码通过但 data 为空")
        return vid

    def _recognize(self, cap) -> int:
        bg   = self._prep_bg(self._decode(cap["backgroundImage"]))
        tpl  = self._prep_tpl(self._decode(cap["templateImage"]))
        desc = self._desc(self._gray(bg))
        best = int(np.argmax(_BG_DESCS @ desc))
        sig  = self._sig(self._gray(tpl))
        corr = np.fft.irfft(_REF_FFTS[best] * np.conj(np.fft.rfft(sig)),
                            n=_ANGLE_BINS)
        idx  = int(np.argmax(corr))
        if idx >= _ANGLE_BINS // 2:
            idx -= _ANGLE_BINS
        angle = (_DIR_SIGN * idx * 360.0 / _ANGLE_BINS) % 360.0
        return int(angle / 360.0 * self.TRAVEL + 0.5)

    @staticmethod
    def _decode(uri):
        im = Image.open(io.BytesIO(base64.b64decode(uri.split(",", 1)[1])))
        im.load()
        return im

    def _prep_bg(self, im):
        im = im.convert("RGB")
        w = round(im.width * self.H / im.height)
        im = im.resize((w, self.H), Image.Resampling.LANCZOS)
        left = max(0, (w - self.W) // 2)
        return im.crop((left, 0, left + self.W, self.H)).convert("RGBA")

    def _prep_tpl(self, im):
        im = im.convert("RGBA")
        w = max(1, round(im.width * self.H / im.height))
        im = im.resize((w, self.H), Image.Resampling.LANCZOS)
        canvas = Image.new("RGBA", (self.H, self.H), (255, 255, 255, 0))
        canvas.alpha_composite(im, ((self.H - im.width) // 2, 0))
        return canvas

    @staticmethod
    def _gray(im):
        arr = np.asarray(im)
        rgb = arr[:, :, :3].astype(np.float32)
        if arr.shape[2] == 4:
            a = arr[:, :, 3:4].astype(np.float32) / 255.0
            rgb = rgb * a + 255.0 * (1 - a)
        return cv2.cvtColor(rgb.astype(np.uint8), cv2.COLOR_RGB2GRAY)

    def _desc(self, gray):
        small = cv2.resize(gray, (self.BG_W, self.BG_H),
                           interpolation=cv2.INTER_AREA)
        x = small.astype(np.float32).ravel()
        x -= x.mean()
        n = np.linalg.norm(x)
        return x / n if n > 1e-8 else x

    @staticmethod
    def _sig(gray):
        h, w = gray.shape
        polar = cv2.warpPolar(
            gray.astype(np.float32), (_RADIAL_BINS, _ANGLE_BINS),
            (w / 2.0, h / 2.0), min(h, w) * 0.48,
            cv2.WARP_POLAR_LINEAR | cv2.INTER_LINEAR,
        )
        r0, r1 = int(_RADIAL_BINS * 0.30), int(_RADIAL_BINS * 0.92)
        grad = cv2.Sobel(polar[:, r0:r1], cv2.CV_32F, 1, 0, ksize=3)
        sig = np.mean(np.abs(grad), axis=1)
        sig -= sig.mean()
        std = sig.std()
        return (sig / std).astype(np.float32) if std > 1e-6 else sig.astype(np.float32)

    @staticmethod
    def _make_track_sync(move_x, mono):
        import random as _random
        def t(): return int((time.monotonic() - mono) * 1000)
        out = [{"x": 0, "y": _random.randint(-2, 2), "type": "down", "t": t()}]
        x = 0
        while x < move_x:
            x = min(x + (2 if _random.random() < 0.8 else 1), move_x)
            time.sleep(0.001)
            out.append({"x": x, "y": _random.randint(-2, 2), "type": "move", "t": t()})
        out.append({"x": move_x, "y": _random.randint(-2, 2), "type": "up", "t": t()})
        return out


async def get_vid_once(timeout: float = 2.0,
                       impersonate: str = "chrome") -> tuple[str, dict]:
    """单次：generate → recognize → track → check，返回 (vid, timing)。"""
    solver = _CaptchaSolver(timeout, impersonate)
    vid = await solver.solve()
    return vid, solver.timing


# ══════════════════════════════════════════════════════
# 预约 API（走 cffi 全局 session，HTTP/2 + 连接复用）
# ══════════════════════════════════════════════════════
async def get_order_once(venue_id: str, venue_name: str, court: Court, date: str,
                         token: str, user_id: str, timeout: float = 4.0, *,
                         quiet: bool = False) -> dict:
    """单次查询某场馆某块场地的时段配置；quiet 仅关闭常规 DEBUG 日志。

    成功时附带该场地当天的预约规则（rules），供界面与下单校验使用。
    """
    try:
        r = await limited_get(URL_QUERY, court_name=f"[{venue_name}] {court.name}",
                              quiet=quiet, params={
            "groundId": court.id, "startDate": date, "endDate": date,
            "userid": user_id, "token": token,
        }, timeout=timeout)
    except Exception as e:
        return {"ok": False, "auth_fail": False, "error": f"网络异常: {e}"}

    if r.status_code != 200:
        return {"ok": False, "auth_fail": False, "error": f"HTTP {r.status_code}"}

    try:
        j = r.json()
    except Exception:
        return {"ok": False, "auth_fail": False, "error": "non-json"}

    if not j.get("success"):
        msg = str(j.get("msg", "") or "")
        auth = is_auth_fail(j)
        return {"ok": False, "auth_fail": auth,
                "error": msg or f"success=false (code={j.get('code')})"}

    avail: dict[str, str] = {}
    blocks: list[dict] = []
    for cfg in j.get("data", {}).get("configList", []):
        if cfg.get("date") != date:
            continue
        for blk in cfg.get("timeBlockList", []):
            t = norm_hm(blk.get("time", ""))
            e = norm_hm(blk.get("endTime", ""))
            avail[t] = blk.get("status")
            blocks.append({
                "time": t, "endTime": e,
                "status": blk.get("status"),
                "customerName": blk.get("customerName"),
                "customerCode": blk.get("customerCode"),
                "customerTel":  blk.get("customerTel"),
                "type":         blk.get("type"),
            })
    blocks.sort(key=lambda b: b["time"])
    return {"ok": True, "auth_fail": False, "avail": avail, "blocks": blocks,
            "rules": BookingRules.from_query(j.get("data"))}


@dataclass(frozen=True)
class BookingRules:
    """服务端查询接口给出的预约规则：时间网格、最小单位、最大时长、运营时段。

    没有查询结果之前用场馆级默认值；拿到任一场地结果后以服务端为准。
    """

    block: int = 30                      # 最小预约单位（分钟）
    max_minutes: int = 120               # 单笔最长预约时长
    grid: tuple[int, ...] = tuple(range(8 * 60, 23 * 60 + 1, 30))
    closed: frozenset[int] = frozenset()  # 当天固定不可预约的网格点

    @classmethod
    def from_query(cls, data) -> "BookingRules":
        data = data if isinstance(data, dict) else {}
        block = _positive(data.get("blockMinTime"), 30)
        longest = _positive(data.get("maxOrderTime"), 120)
        columns = data.get("blockColumnList")
        grid: list[int] = []
        for col in columns if isinstance(columns, list) else []:
            minute = hm_minutes(str(col))
            if minute is not None and (not grid or minute > grid[-1]):
                grid.append(minute)
        if len(grid) < 2:
            return cls(block=block, max_minutes=longest)

        closed = set()
        seen: dict[str, set] = {}
        for cfg in data.get("configList") or []:
            for blk in (cfg or {}).get("timeBlockList") or []:
                start = hm_minutes(norm_hm(blk.get("time", "")))
                if start is None:
                    continue
                seen.setdefault(str(blk.get("status")), set()).add(start)
        # 所有日期该网格点都是"停止开放"：不进入可预约范围。
        if "3" in seen:
            closed = {t for t in seen["3"] if not any(t in v for k, v in seen.items() if k != "3")}
        return cls(block=block, max_minutes=longest,
                   grid=tuple(grid), closed=frozenset(closed))

    def to_dict(self) -> dict:
        return {"block": self.block, "max_minutes": self.max_minutes,
                "open": self.open_hhmm(), "closed": sorted(hhmm(t) for t in self.closed)}

    def open_minutes(self) -> tuple[int, int]:
        """首个可预约起点与最后一个可预约终点（自 00:00 起的分钟数）。"""
        points = [t for t in self.grid if t not in self.closed]
        if len(points) < 2:
            return 0, 0
        return points[0], points[-1]

    def open_hhmm(self) -> tuple[str, str]:
        return tuple(hhmm(m) for m in self.open_minutes())


def _positive(value, default: int) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError):
        return default
    return number if number > 0 else default


def hm_minutes(text: str) -> int | None:
    text = norm_hm(text.strip()) if text else ""
    if ":" not in text:
        return None
    hour, _, minute = text.partition(":")
    if not (hour.isdigit() and minute.isdigit()):
        return None
    return int(hour) * 60 + int(minute)


def hhmm(minutes: int) -> str:
    return f"{minutes // 60:02d}:{minutes % 60:02d}"


async def save_order_once(
    *,
    vid: str, venue_id: str, venue_name: str, court: Court, date: str,
    start: str, end: str, token: str,
    user_id: str, customer_id: str, customer_name: str, customer_tel: str,
) -> dict:
    """单次 POST saveOrder。只返回原始响应 dict，不发事件、不落盘。"""
    st = f"{date} {start}:00"
    et = f"{date} {end}:00"
    now = datetime.now()
    order_dt = datetime.strptime(st, "%Y-%m-%d %H:%M:%S").replace(
        hour=now.hour, minute=now.minute, second=0, microsecond=0)
    order_time = order_dt.strftime("%Y-%m-%d %H:%M:%S")

    payload = {
        "customerEmail": "", "customerId": customer_id,
        "customerName": customer_name, "customerTel": customer_tel,
        "endTime": et, "groundId": court.id, "groundName": court.name,
        # 下单 body 的 groundType 恒为字符串 "0"，与场地详情接口的数值 groundType 无关。
        "groundType": "0", "gymId": venue_id, "gymName": venue_name,
        "id": vid, "isIllegal": "0", "messagePushType": "0",
        "orderDate": order_time, "startTime": st,
        "tmpEndTime": et, "tmpOrderDate": order_time, "tmpStartTime": st,
        "userNum": "1",
    }

    sent_at = format_stamp()
    t0 = time.monotonic()
    tag = f"[{venue_name}] {court.name}"
    log.info("→ 下单 %s 发送 @ %s (vid=%s…)", tag, sent_at[11:], vid[:8])

    try:
        r = await get_cffi_session().post(
            URL_SAVE, params={"userid": user_id, "token": token},
            json=payload, timeout=6.0,
        )
        dt_ms = int((time.monotonic() - t0) * 1000)
        returned_at = format_stamp()
        log.info("← 下单 %s 返回 @ %s (+%dms): HTTP %d | %s",
                 tag, returned_at[11:], dt_ms, r.status_code, r.text[:180])
        try:
            result = r.json()
        except Exception:
            result = {"success": False, "msg": "non-json", "uncertain": True}
    except Exception as e:
        dt_ms = int((time.monotonic() - t0) * 1000)
        returned_at = format_stamp()
        log.warning("✗ 下单 %s 异常 (+%dms): %s", tag, dt_ms, e)
        result = {"success": False, "msg": str(e), "uncertain": True}

    if not isinstance(result, dict):
        result = {"success": False, "msg": "响应格式异常", "uncertain": True}
    result.setdefault("sent_at", sent_at)
    result.setdefault("returned_at", returned_at)
    result.setdefault("elapsed_ms", dt_ms)
    return result


# ══════════════════════════════════════════════════════
# Windows 窗口操作（refresh reservation 窗口）
# ══════════════════════════════════════════════════════
def refresh_window() -> bool:
    """进入场馆列表并刷新，随后最小化；True 表示已发送 Ctrl+R。

    每个阶段都以 "[refresh] 阶段耗时 Nms" 记入日志，实机验证时据此定位卡在哪一步。
    """
    com_initialized = False
    native = None
    stage = "初始化"
    started = time.monotonic()
    stage_started = started

    def mark(name: str) -> None:
        nonlocal stage_started
        now = time.monotonic()
        log.info("[refresh] %s耗时 %.0fms（累计 %.0fms）",
                 name, (now - stage_started) * 1000, (now - started) * 1000)
        stage_started = now

    def stop(reason: str) -> bool:
        """结束本次刷新，把失败原因作为独立日志行，供实机诊断与报告筛选。"""
        log.warning("[refresh] 中止于「%s」：%s（累计 %.0fms）",
                    stage, reason, (time.monotonic() - started) * 1000)
        return False

    try:
        from pywinauto import Desktop, keyboard
        from pywinauto.uia_defines import NoPatternInterfaceError
        import comtypes
        import win32gui

        comtypes.CoInitializeEx()
        com_initialized = True

        stage = "枚举原生窗口"
        windows = [w for w in Desktop(backend="win32").windows(visible_only=False)
                   if w.window_text().startswith((RESERVATION_HOST, f"https://{RESERVATION_HOST}"))]
        if len(windows) != 1:
            return stop(f"Win32 匹配预约窗口数量={len(windows)}，需要唯一窗口")
        mark("窗口查找")

        native = windows[0]
        hwnd = native.handle
        log.info("[refresh] Win32 找到预约窗口: HWND=%d, 最小化=%s", hwnd, native.is_minimized())
        stage = "恢复窗口"
        if native.is_minimized():
            native.restore()
            deadline = time.monotonic() + 3.0
            while native.is_minimized():
                if time.monotonic() >= deadline:
                    return stop("窗口恢复超时")
                time.sleep(0.05)
            log.info("[refresh] 最小化窗口已恢复")
        mark("窗口恢复")

        desktop = Desktop(backend="uia")

        def controls():
            return desktop.window(handle=hwnd).wrapper_object().descendants()

        def on_gym_page(items):
            return (any(c.element_info.control_type == "Edit"
                        and c.element_info.name == "请输入搜索的场馆" for c in items)
                    and any(c.element_info.control_type == "Text"
                            and c.element_info.name == "场地预约" for c in items))

        def navigation(items):
            targets = []
            for ctrl in items:
                if (ctrl.element_info.control_type != "Text"
                        or ctrl.element_info.name != "场地预约"
                        or not ctrl.is_enabled() or not ctrl.is_visible()):
                    continue
                try:
                    if ctrl.iface_invoke is not None:
                        targets.append(ctrl)
                except NoPatternInterfaceError:
                    continue
            return targets

        def ensure_foreground(action: str) -> bool:
            if win32gui.GetForegroundWindow() == hwnd:
                return True
            log.info("[refresh] %s前窗口失焦: 目标 HWND=%d, 前台 HWND=%d，尝试置前",
                     action, hwnd, win32gui.GetForegroundWindow())
            deadline = time.monotonic() + 2.0
            while True:
                try:
                    native.set_focus()
                except Exception as exc:
                    log.debug("[refresh] 置前尝试失败: %r", exc)
                if win32gui.GetForegroundWindow() == hwnd:
                    return True
                if time.monotonic() >= deadline:
                    return stop(f"{action}前置前失败: 目标 HWND={hwnd}, "
                                f"前台 HWND={win32gui.GetForegroundWindow()}")
                time.sleep(0.05)

        stage = "置前窗口"
        if not ensure_foreground("点击"):
            return False
        mark("窗口聚焦")

        # 即使已在场馆列表，也点击导航，让网页获得键盘焦点。
        stage = "点击场地预约"
        deadline = time.monotonic() + 5.0
        while True:
            targets = navigation(controls())
            if len(targets) == 1:
                break
            if time.monotonic() >= deadline:
                return stop(f"导航控件数量={len(targets)}，无法唯一定位")
            time.sleep(0.05)
        if win32gui.GetForegroundWindow() != hwnd:
            return stop("点击前预约窗口失焦，取消点击")
        targets[0].click_input()
        log.info("[refresh] 已点击「场地预约」导航控件")
        mark("点击")

        stage = "确认场馆列表"
        deadline = time.monotonic() + 5.0
        while not on_gym_page(controls()):
            if time.monotonic() >= deadline:
                return stop("点击后未返回场馆列表")
            time.sleep(0.05)
        mark("页面确认")

        stage = "发送 Ctrl+R"
        # 只有发生失焦、需要重新激活时，才重新读取网页控件。
        if win32gui.GetForegroundWindow() != hwnd:
            if not ensure_foreground("刷新"):
                return False
            if not on_gym_page(controls()):
                return stop("刷新前场馆列表已变化")
        if win32gui.GetForegroundWindow() != hwnd:
            return stop("发送 Ctrl+R 前再次失焦，取消发送")
        keyboard.send_keys("^r", pause=0.02, turn_off_numlock=False, vk_packet=False)
        log.info("[refresh] 已发送 Ctrl+R")
        mark("发送快捷键")
        return True
    except Exception as exc:
        log.exception("[refresh] 中止于「%s」：%s: %r", stage, type(exc).__name__, exc)
        return False
    finally:
        if native is not None:
            try:
                if not native.is_minimized():
                    native.minimize()
                    log.info("[refresh] 预约窗口已最小化")
            except Exception as exc:
                log.warning("[refresh] 预约窗口最小化失败: %r", exc)
        log.info("[refresh] 窗口操作总耗时 %.0fms（最后阶段=%s）",
                 (time.monotonic() - started) * 1000, stage)
        if com_initialized:
            comtypes.CoUninitialize()


def kill_port_holder(host: str, port: int) -> list[int]:
    """强杀所有监听 host:port 的进程，返回被杀的 PID 列表。"""
    pids: set[int] = set()

    if sys.platform == "win32":
        try:
            out = subprocess.run(
                ["netstat", "-ano", "-p", "TCP"],
                capture_output=True, text=True, timeout=5,
            ).stdout
        except Exception as e:
            log.warning("[kill-port] netstat 失败: %s", e)
            return []
        needle = f":{port}"
        for line in out.splitlines():
            parts = line.split()
            if len(parts) < 5 or parts[3] != "LISTENING":
                continue
            if not parts[1].endswith(needle):
                continue
            try:
                pids.add(int(parts[4]))
            except ValueError:
                pass
    else:
        try:
            out = subprocess.run(
                ["lsof", "-ti", f"tcp:{port}"],
                capture_output=True, text=True, timeout=5,
            ).stdout
            for tok in out.split():
                try:
                    pids.add(int(tok))
                except ValueError:
                    pass
        except Exception as e:
            log.warning("[kill-port] lsof 失败: %s", e)
            return []

    killed: list[int] = []
    for pid in pids:
        try:
            if sys.platform == "win32":
                subprocess.run(
                    ["taskkill", "/F", "/PID", str(pid)],
                    capture_output=True, timeout=5,
                )
            else:
                os.kill(pid, signal.SIGKILL)
            killed.append(pid)
        except Exception as e:
            log.warning("[kill-port] 结束 PID %d 失败: %s", pid, e)
    return killed


# ══════════════════════════════════════════════════════
# mitmdump 底层封装
# ══════════════════════════════════════════════════════
def port_listening(host: str, port: int, timeout: float = 0.4) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def build_mitm_cmd() -> list[str] | None:
    script = str(ROOT / "mitm_addon.py")
    args: list[str] = [
        "--listen-host", MITM_HOST,
        "--listen-port", str(MITM_PORT),
        "-s", script,
    ]
    if MITM_UPSTREAM:
        args += ["--mode", f"upstream:{MITM_UPSTREAM}"]

    exe_name = "mitmdump.exe" if sys.platform == "win32" else "mitmdump"

    local = Path(sys.executable).with_name(exe_name)
    if local.exists():
        return [str(local)] + args

    exe = shutil.which("mitmdump")
    if exe:
        return [exe] + args

    try:
        import mitmproxy  # noqa: F401
    except Exception:
        return None
    return [sys.executable, "-m", "mitmproxy.tools.main", "dump"] + args


_KEEP_RE = re.compile(
    r"\[TOKEN\]"
    r"|listening at|Proxy server"
    r"|error|Error|ERROR"
    r"|warn|Warn|WARNING|WARN"
    r"|Traceback|Exception"
)

_DROP_RE = re.compile(
    r"TLS handshake failed"
    r"|Client TLS"
    r"|unknown ca"
    r"|does not trust the proxy"
)


def _decode_mitm(raw: bytes) -> str:
    for enc in ("utf-8", "gbk"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def _mitm_reader(pipe) -> None:
    try:
        for raw in iter(pipe.readline, b""):
            if not raw:
                break
            txt = _decode_mitm(raw).rstrip()
            if not txt:
                continue
            if _DROP_RE.search(txt):
                continue
            if _KEEP_RE.search(txt):
                log.info("[mitm] %s", txt)
    except Exception as e:
        log.warning("[mitm] reader 异常: %s", e)
    finally:
        try:
            pipe.close()
        except Exception:
            pass


def spawn_mitmdump() -> subprocess.Popen | None:
    cmd = build_mitm_cmd()
    if cmd is None:
        log.error("[mitm] 未找到 mitmdump —— 请先 `pip install mitmproxy`")
        return None

    log.info("[mitm] 启动命令: %s", cmd[0])
    log.info("[mitm] 参数: %s", " ".join(cmd[1:]))

    creationflags = 0
    if sys.platform == "win32":
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)

    try:
        proc = subprocess.Popen(
            cmd, cwd=str(ROOT),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            creationflags=creationflags, bufsize=0,
        )
    except FileNotFoundError as e:
        log.error("[mitm] 可执行文件不存在: %s", e)
        return None
    except Exception as e:
        log.error("[mitm] 启动失败: %s", e)
        return None

    threading.Thread(target=_mitm_reader, args=(proc.stdout,), daemon=True).start()
    return proc