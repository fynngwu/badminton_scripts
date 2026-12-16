"""Shared HTTP session, request timing and platform request limits."""
from __future__ import annotations

import asyncio
import logging
import time
from collections import deque
from dataclasses import dataclass
from typing import get_args

from curl_cffi import CurlError, __version__ as curl_cffi_version
from curl_cffi import requests as curl_requests
from curl_cffi.requests.impersonate import BrowserTypeLiteral, resolve_latest_browser_type

log = logging.getLogger("court")

READ_LIMIT = 14
READ_WINDOW = 8.7
IMPERSONATE_OPTIONS = tuple(
    name for name in get_args(BrowserTypeLiteral)
    if name.startswith(("edge", "firefox", "safari"))
    and not any(part in name for part in ("_ios", "_android", "_macos"))
)
DEFAULT_IMPERSONATE = "edge101"


@dataclass(frozen=True)
class Response:
    status: int | None
    data: dict | None
    error: str | None
    sent_at: float
    returned_at: float
    connection_failed: bool = False


class HttpClient:
    def __init__(self, impersonate: str = DEFAULT_IMPERSONATE):
        if impersonate not in IMPERSONATE_OPTIONS:
            raise ValueError(f"不支持的浏览器配置：{impersonate}")
        self.impersonate = impersonate
        self._session: curl_requests.AsyncSession | None = None
        self._read_starts: deque[float] = deque()
        self._read_lock = asyncio.Lock()

    def configure(self, impersonate: str) -> None:
        if impersonate not in IMPERSONATE_OPTIONS:
            raise ValueError(f"不支持的浏览器配置：{impersonate}")
        self.impersonate = impersonate
        if self._session is not None:
            self._session.impersonate = impersonate

    def describe(self) -> dict:
        impersonate = self._session.impersonate if self._session is not None else self.impersonate
        return {
            "impersonate": impersonate,
            "version": resolve_latest_browser_type(impersonate) if impersonate else None,
            "library": curl_cffi_version,
            "options": list(IMPERSONATE_OPTIONS),
        }

    def session(self) -> curl_requests.AsyncSession:
        if self._session is None:
            self._session = curl_requests.AsyncSession(
                impersonate=self.impersonate, timeout=6.0, max_clients=20)
        return self._session

    async def close(self) -> None:
        if self._session is not None:
            await self._session.close()
            self._session = None

    async def request(
        self, method: str, url: str, params: dict | None = None, *,
        stop: asyncio.Event | None = None, **kwargs,
    ) -> Response:
        method = method.upper()
        endpoint = url.rsplit("/", 1)[-1]
        if method == "GET" or endpoint == "getAppGroundPageByGymId":
            await self._limit_reads(stop)
        if stop is not None and stop.is_set():
            return Response(None, None, "任务已停止，未发送请求", 0, time.time())
        session = self.session()

        sent_at = time.time()
        try:
            raw = await session.request(
                method, url, params=params, allow_redirects=False, **kwargs)
        except (CurlError, OSError) as exc:
            timed_out = isinstance(exc, TimeoutError) or getattr(exc, "code", None) == 28
            error = "请求超时" if timed_out else "网络连接异常"
            returned_at = time.time()
            log.warning("%s %s（%s，%.0fms）", endpoint, error,
                        type(exc).__name__, (returned_at - sent_at) * 1000)
            # DNS and connect errors occur before the platform could receive the order.
            connection_failed = getattr(exc, "code", None) in (5, 6, 7)
            return Response(None, None, error, 0 if connection_failed else sent_at,
                            returned_at, connection_failed)

        returned_at = time.time()
        status = raw.status_code
        try:
            payload = raw.json()
        except ValueError:
            payload = None
        if not isinstance(payload, dict):
            payload = None
        error = f"HTTP {status}" if status != 200 else None
        if payload is None and error is None:
            error = "响应格式异常"
        log.log(logging.WARNING if status >= 500 else logging.DEBUG,
                "%s HTTP %d（%.0fms）", endpoint, status,
                (returned_at - sent_at) * 1000)
        return Response(status, payload, error, sent_at, returned_at)

    async def _limit_reads(self, stop: asyncio.Event | None) -> None:
        async with self._read_lock:
            while stop is None or not stop.is_set():
                now = time.monotonic()
                while self._read_starts and now - self._read_starts[0] >= READ_WINDOW:
                    self._read_starts.popleft()
                if len(self._read_starts) < READ_LIMIT:
                    self._read_starts.append(now)
                    return
                delay = self._read_starts[0] + READ_WINDOW - now
                log.debug("查询限流，等待 %.0fms", delay * 1000)
                await self._delay(delay, stop)

    @staticmethod
    async def _delay(seconds: float, stop: asyncio.Event | None) -> None:
        if stop is None:
            await asyncio.sleep(seconds)
        else:
            try:
                await asyncio.wait_for(stop.wait(), timeout=seconds)
            except TimeoutError:
                pass
