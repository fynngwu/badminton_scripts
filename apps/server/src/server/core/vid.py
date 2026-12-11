"""Server 共享的 VID Pool：管理后台补充、一次性领取和凭证有效期。"""
from __future__ import annotations

import asyncio
import logging
import random
import time
from collections import deque
from collections.abc import Callable
from datetime import datetime

from server.core.captcha import get_vid_once

log = logging.getLogger("court")
# 单个 VID 的最长存活时间：平台侧有效期比这更短，取用方按剩余时间自行判断。
VID_MAX_AGE = 7.9
# 队列上限与后台补充节奏：多个 worker 错峰求解，避免同时打到平台限流。
VID_WORKERS = 7
VID_QUEUE_SIZE = 6
VID_STAGGER = 1.3
VID_INTERVAL_MIN = 9.0
VID_INTERVAL_MAX = 11.0
VID_SOLVE_TIMEOUT = 2.0
VID_SOLVE_CONCURRENCY = 3
# 池开启时等待后台补充的上限：超过后按需请求一个 VID。
VID_WAIT_SECONDS = 1.5
IMPERSONATE_ROTATION = (
    "chrome", "safari17_0", "firefox133", "edge101",
    "safari15_5", "chrome124", "chrome152",
)


class VidUnavailable(RuntimeError):
    """无法取得平台签发的验证凭证：任务不能继续提交预约。"""


class VidPool:
    def __init__(self, can_replenish: Callable[[], bool]):
        self._can_replenish = can_replenish
        self._available: dict[str, float] = {}
        self._used: dict[str, float] = {}
        self._wake = asyncio.Event()
        self._lifecycle = asyncio.Lock()
        self._stats: deque[dict] = deque(maxlen=8)
        self._solve_sem = asyncio.Semaphore(VID_SOLVE_CONCURRENCY)
        self._provider: asyncio.Task | None = None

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
            self._wake.set()
            if provider is not None:
                provider.cancel()
                await asyncio.gather(provider, return_exceptions=True)

    def provide(self, vid: str, *, expires_at: float) -> bool:
        """仅由受支持的签发流程在平台验证成功后调用。"""
        self._expire()
        if (not self.running or not vid or expires_at <= time.time()
                or vid in self._available or vid in self._used):
            return False
        if len(self._available) >= VID_QUEUE_SIZE:
            # 队列已满：丢弃最早的一个，其余 worker 仍在持续补充。
            self._available.pop(next(iter(self._available)))
        self._available[vid] = min(expires_at, time.time() + VID_MAX_AGE)
        self._stats.append({"ok": True, "ts": datetime.now().strftime("%H:%M:%S")})
        self._wake.set()
        return True

    async def acquire(self, stop: asyncio.Event | None) -> str:
        """从开启的池领取 VID，空池等待超时后按需请求一个。"""
        provider = self._provider
        deadline = time.monotonic() + VID_WAIT_SECONDS
        while stop is None or not stop.is_set():
            self._require_running(provider)
            self._expire()
            if self._available:
                return self._take()[0]
            remain = deadline - time.monotonic()
            if remain <= 0 or not self._can_replenish():
                break
            self._wake.clear()
            waiters = [asyncio.create_task(self._wake.wait())]
            if stop is not None:
                waiters.append(asyncio.create_task(stop.wait()))
            try:
                done, _ = await asyncio.wait(
                    waiters, timeout=remain, return_when=asyncio.FIRST_COMPLETED)
                if not done:
                    break
            finally:
                for waiter in waiters:
                    waiter.cancel()
                await asyncio.gather(*waiters, return_exceptions=True)
        provider = self._require_running(provider)
        if stop is not None and stop.is_set():
            raise VidUnavailable("任务已停止，未发送预约请求")
        vid = await self._solve_inline(provider)
        if vid is None:
            raise VidUnavailable("无法取得平台签发的有效验证凭证，预约未提交")
        return vid

    def _take(self) -> tuple[str, float]:
        """领取最早补入的凭证：先补的先到期，先取先过期。"""
        vid = next(iter(self._available))
        expires_at = self._available.pop(vid)
        self._used[vid] = expires_at
        return vid, expires_at

    def _require_running(self, provider: asyncio.Task | None) -> asyncio.Task:
        if provider is None or provider is not self._provider or provider.done():
            raise VidUnavailable("VID 池已关闭，预约未提交")
        return provider

    async def _solve_inline(self, provider: asyncio.Task) -> str | None:
        request = asyncio.create_task(self._solve(random.choice(IMPERSONATE_ROTATION), provider))
        try:
            # 关闭后即使重新开启，本轮申请也不能使用新一轮池的状态。
            await asyncio.wait((request, provider), return_when=asyncio.FIRST_COMPLETED)
            self._require_running(provider)
            vid, _ = request.result()
        finally:
            if not request.done():
                request.cancel()
                await asyncio.gather(request, return_exceptions=True)
        if vid is not None:
            self._used[vid] = time.time() + VID_MAX_AGE
        return vid

    async def _solve(self, impersonate: str, provider: asyncio.Task | None, *,
                     replenish: bool = False) -> tuple[str | None, dict]:
        async with self._solve_sem:
            if provider is not self._provider or not self.running:
                return None, {}
            if replenish:
                self._expire()
                if not self._can_replenish() or len(self._available) >= VID_QUEUE_SIZE:
                    return None, {}
            try:
                vid, timing = await get_vid_once(
                    timeout=VID_SOLVE_TIMEOUT, impersonate=impersonate)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self._stats.append({"ok": False, "ts": datetime.now().strftime("%H:%M:%S"),
                                    "error": str(exc)[:200]})
                log.warning("VID 求解失败：%s", str(exc)[:120])
                return None, {}
        self._stats.append({"ok": True, "ts": datetime.now().strftime("%H:%M:%S"), **timing})
        return vid, timing

    async def _provide(self) -> None:
        """在当前池任务内错峰运行 worker，关闭时等待它们退出。"""
        workers = [
            asyncio.create_task(self._worker(index),
                                name=f"vid-provider-{index + 1}")
            for index in range(VID_WORKERS)
        ]
        try:
            await asyncio.gather(*workers)
        finally:
            for worker in workers:
                worker.cancel()
            await asyncio.gather(*workers, return_exceptions=True)

    async def _worker(self, index: int) -> None:
        impersonate = IMPERSONATE_ROTATION[index % len(IMPERSONATE_ROTATION)]
        await asyncio.sleep(index * VID_STAGGER)
        while True:
            vid, _ = await self._solve(impersonate, self._provider, replenish=True)
            if vid is not None:
                self.provide(vid, expires_at=time.time() + VID_MAX_AGE)
            await asyncio.sleep(random.uniform(VID_INTERVAL_MIN, VID_INTERVAL_MAX))

    def snapshot(self) -> dict:
        self._expire()
        return {"running": self.running, "count": len(self._available), "stats": list(self._stats)}

    def _expire(self) -> None:
        now = time.time()
        for entries in (self._available, self._used):
            for vid, expiry in tuple(entries.items()):
                if expiry <= now:
                    del entries[vid]
