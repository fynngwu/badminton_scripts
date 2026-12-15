"""Server 共享的 VID Pool：管理后台补充、一次性领取和凭证有效期。"""
from __future__ import annotations

import asyncio
import logging
import time
from collections import deque
from collections.abc import Callable
from datetime import datetime

from server.core.captcha import get_vid_once

log = logging.getLogger("court")
# 单个 VID 的最长存活时间：平台侧有效期比这更短，取用方按剩余时间自行判断。
VID_MAX_AGE = 7.9
VID_CAPACITY = 3
VID_SOLVE_TIMEOUT = 2.0
VID_SOLVE_INTERVAL = 3.0
# 池开启时等待库存的上限：超过后本次预约不提交。
VID_WAIT_SECONDS = 1.5


class VidUnavailable(RuntimeError):
    """无法取得平台签发的验证凭证：任务不能继续提交预约。"""


class VidPool:
    def __init__(self, http, can_replenish: Callable[[], bool]):
        self._http = http
        self._can_replenish = can_replenish
        self._available: deque[tuple[str, float]] = deque(maxlen=VID_CAPACITY)
        self._used: dict[str, float] = {}
        self._lifecycle = asyncio.Lock()
        self._state_changed = asyncio.Event()
        self._stock_changed = asyncio.Event()
        self._stats: deque[dict] = deque(maxlen=8)
        self._provider: asyncio.Task | None = None
        self._generation = 0

    @property
    def running(self) -> bool:
        return self._provider is not None and not self._provider.done()

    async def start(self) -> None:
        async with self._lifecycle:
            if not self.running:
                self._provider = asyncio.create_task(self._provide(), name="vid-provider")
                log.info("VID 池已开启")

    async def close(self) -> None:
        async with self._lifecycle:
            provider, self._provider = self._provider, None
            self._available.clear()
            self._used.clear()
            self._state_changed.set()
            self._stock_changed.set()
            if provider is not None:
                provider.cancel()
                await asyncio.gather(provider, return_exceptions=True)

    def invalidate(self) -> None:
        self._generation += 1
        self._available.clear()
        self._used.clear()
        self._state_changed.set()
        self._stock_changed.set()

    def wake(self) -> None:
        self._state_changed.set()

    def _expire(self, now: float) -> None:
        while self._available and self._available[0][1] <= now:
            self._available.popleft()
        self._used = {vid: expiry for vid, expiry in self._used.items() if expiry > now}

    def provide(self, vid: str, *, expires_at: float, generation: int) -> bool:
        """仅由受支持的签发流程在平台验证成功后调用。"""
        now = time.time()
        self._expire(now)
        if (generation != self._generation or not self.running or not vid
                or expires_at <= now
                or self._used.get(vid, now) > now
                or any(vid == queued for queued, _ in self._available)):
            return False
        self._available.append((vid, min(expires_at, now + VID_MAX_AGE)))
        self._stock_changed.set()
        return True

    async def acquire(self, stop: asyncio.Event | None) -> str:
        """消费一张有效 VID；池开启时最多等待后台补充 1.5 秒。"""
        provider = self._provider
        deadline = time.monotonic() + VID_WAIT_SECONDS
        while True:
            if not self.running or provider is not self._provider:
                raise VidUnavailable("VID 池已关闭，预约未提交")
            if stop is not None and stop.is_set():
                raise VidUnavailable("任务已停止，未发送预约请求")
            if not self._can_replenish():
                raise VidUnavailable("凭证或配置无效，预约未提交")
            now = time.time()
            self._expire(now)
            while self._available:
                vid, expires_at = self._available.popleft()
                if expires_at > now:
                    self._used[vid] = expires_at
                    return vid
            remain = deadline - time.monotonic()
            if remain <= 0:
                raise VidUnavailable("无法取得平台签发的有效验证凭证，预约未提交")
            self._stock_changed.clear()
            waiters = [asyncio.create_task(self._stock_changed.wait())]
            if stop is not None:
                waiters.append(asyncio.create_task(stop.wait()))
            try:
                done, _ = await asyncio.wait(
                    waiters, timeout=remain, return_when=asyncio.FIRST_COMPLETED)
            finally:
                for waiter in waiters:
                    waiter.cancel()
                await asyncio.gather(*waiters, return_exceptions=True)
            if not done:
                raise VidUnavailable("无法取得平台签发的有效验证凭证，预约未提交")

    async def _provide(self) -> None:
        next_at: float | None = None
        while True:
            if not self._can_replenish():
                self._state_changed.clear()
                if not self._can_replenish():
                    await self._state_changed.wait()
                continue
            now = time.monotonic()
            if next_at is not None:
                if now < next_at:
                    self._state_changed.clear()
                    if not self._can_replenish():
                        continue
                    try:
                        await asyncio.wait_for(self._state_changed.wait(), next_at - now)
                    except TimeoutError:
                        pass
                    else:
                        continue
                    if time.monotonic() < next_at:
                        continue
                elif now > next_at:
                    next_at += (int((now - next_at) // VID_SOLVE_INTERVAL) + 1) * VID_SOLVE_INTERVAL
                    continue
            generation = self._generation
            next_at = time.monotonic() + VID_SOLVE_INTERVAL
            try:
                vid, timing = await get_vid_once(self._http, timeout=VID_SOLVE_TIMEOUT)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self._stats.append({"ok": False, "ts": datetime.now().strftime("%H:%M:%S"),
                                    "error": str(exc)[:200]})
                log.warning("VID 求解失败：%s", str(exc)[:120])
                continue
            if generation != self._generation or not self._can_replenish():
                continue
            self._stats.append({"ok": True, "ts": datetime.now().strftime("%H:%M:%S"), **timing})
            if vid:
                self.provide(vid, expires_at=time.time() + VID_MAX_AGE, generation=generation)

    def snapshot(self) -> dict:
        self._expire(time.time())
        return {"running": self.running, "count": len(self._available), "stats": list(self._stats)}
