"""平台签发的验证凭证（VID）：有效期、所有权与后台补充。

    VID 由服务端自行向平台求解（生成旋转验证码、识别角度、提交模拟轨迹），
    平台校验通过后返回。每个 VID 在平台侧有很短的有效期，因此池只在有所有者
    （即即将下单的任务）时后台补充，所有者全部注销后立即清空。

    acquire 在池空时直接现解一个：任务在临界时刻不能因为池没货而卡住。
"""
from __future__ import annotations

import asyncio
import logging
import random
import time
from collections import deque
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
# 有所有者时等待后台补充的上限：超过后现解，避免预约被补充失败拖住。
VID_WAIT_SECONDS = 1.5
IMPERSONATE_ROTATION = (
    "chrome", "safari17_0", "firefox133", "edge101",
    "safari15_5", "chrome124", "chrome152",
)


class VidUnavailable(RuntimeError):
    """无法取得平台签发的验证凭证：任务不能继续提交预约。"""


class VidPool:
    def __init__(self):
        self._owners: set[str] = set()
        self._available: dict[str, float] = {}
        self._used: dict[str, float] = {}
        self._wake = asyncio.Event()
        self._halt = asyncio.Event()
        self._stats: deque[dict] = deque(maxlen=8)
        self._solve_sem = asyncio.Semaphore(VID_SOLVE_CONCURRENCY)
        self._provider: asyncio.Task | None = None

    def start(self, owner: str) -> None:
        first = not self._owners
        self._owners.add(owner)
        if not first:
            return
        log.info("VID 池已启动，后台补充验证凭证")
        # 旧 provider 可能仍在退出过程中：统一取消后新建，避免 worker 越积越多。
        if self._provider is not None and not self._provider.done():
            self._provider.cancel()
        self._halt.clear()
        self._provider = asyncio.create_task(self._provide(), name="vid-provider")

    def stop(self, owner: str) -> None:
        self._owners.discard(owner)
        if not self._owners:
            # 最后一个所有者注销：清空凭证并唤醒补充 worker，让它们尽快退出。
            self._available.clear()
            self._halt.set()
            self._wake.set()

    async def close(self) -> None:
        self._owners.clear()
        self._available.clear()
        self._halt.set()
        provider, self._provider = self._provider, None
        if provider is not None:
            provider.cancel()
            await asyncio.gather(provider, return_exceptions=True)

    def provide(self, vid: str, *, expires_at: float) -> bool:
        """仅由受支持的签发流程在平台验证成功后调用。"""
        self._expire()
        if (not self._owners or not vid or expires_at <= time.time()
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
        """取一个有效 VID；任务停止时抛 VidUnavailable，签发失败时同样抛错。

            有所有者（预约入口已 start）时先等池中出现凭证；等待超过上限或没有
            所有者时现解一个。错误以异常交给调用方，任务立即结束并交还调度权，
            不会因为补充失败把整个调度器永久卡在等待上。
        """
        deadline = time.monotonic() + VID_WAIT_SECONDS
        while stop is None or not stop.is_set():
            self._expire()
            if self._available:
                return self._take()[0]
            if not self._owners or time.monotonic() >= deadline:
                break
            self._wake.clear()
            remain = deadline - time.monotonic()
            if stop is None:
                try:
                    await asyncio.wait_for(self._wake.wait(), timeout=remain)
                except TimeoutError:
                    break
                continue
            waiters = (asyncio.create_task(self._wake.wait()), asyncio.create_task(stop.wait()))
            try:
                done, _ = await asyncio.wait(
                    waiters, timeout=remain, return_when=asyncio.FIRST_COMPLETED)
                if not done:
                    break
            finally:
                for waiter in waiters:
                    waiter.cancel()
                await asyncio.gather(*waiters, return_exceptions=True)
        if stop is not None and stop.is_set():
            raise VidUnavailable("任务已停止，未发送预约请求")
        vid = await self._solve_inline()
        if vid is None:
            raise VidUnavailable("无法取得平台签发的有效验证凭证，预约未提交")
        return vid

    def _take(self) -> tuple[str, float]:
        """领取最早补入的凭证：先补的先到期，先取先过期。"""
        vid = next(iter(self._available))
        expires_at = self._available.pop(vid)
        self._used[vid] = expires_at
        return vid, expires_at

    async def _solve_inline(self) -> str | None:
        vid, _ = await self._solve(random.choice(IMPERSONATE_ROTATION))
        if vid is not None:
            self._used[vid] = time.time() + VID_MAX_AGE
        return vid

    async def _solve(self, impersonate: str) -> tuple[str | None, dict]:
        async with self._solve_sem:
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
        """所有者存在时持续补充：错峰启动，逐个求解后放回池中。"""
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
        if await self._pause(index * VID_STAGGER):
            return
        while self._owners:
            vid, _ = await self._solve(impersonate)
            if vid is not None:
                self.provide(vid, expires_at=time.time() + VID_MAX_AGE)
            if await self._pause(random.uniform(VID_INTERVAL_MIN, VID_INTERVAL_MAX)):
                return

    async def _pause(self, seconds: float) -> bool:
        """等待一个补充间隔；所有者全部注销时立即返回 True 让 worker 退出。"""
        if seconds > 0:
            try:
                await asyncio.wait_for(self._halt.wait(), timeout=seconds)
            except TimeoutError:
                return False
        return not self._owners

    def snapshot(self) -> dict:
        self._expire()
        return {"running": bool(self._owners), "count": len(self._available), "stats": list(self._stats)}

    def _expire(self) -> None:
        now = time.time()
        for entries in (self._available, self._used):
            for vid, expiry in tuple(entries.items()):
                if expiry <= now:
                    del entries[vid]
