"""平台签发的验证凭证。"""
from __future__ import annotations

import asyncio
import logging
import time
from collections import deque
from datetime import datetime

log = logging.getLogger("court")


class VidPool:
    def __init__(self):
        self._owners: set[str] = set()
        self._available: dict[str, float] = {}
        self._used: dict[str, float] = {}
        self._wake = asyncio.Event()
        self._stats: deque[dict] = deque(maxlen=8)

    def start(self, owner: str) -> None:
        if not self._owners:
            log.info("VID 池已启动，等待平台签发的验证凭证")
        self._owners.add(owner)

    def stop(self, owner: str) -> None:
        self._owners.discard(owner)
        if not self._owners:
            self._available.clear()
            self._expire()

    def provide(self, vid: str, *, expires_at: float) -> bool:
        """仅由受支持的签发流程在平台验证成功后调用。"""
        self._expire()
        if (not self._owners or not vid or expires_at <= time.time()
                or vid in self._available or vid in self._used):
            return False
        self._available[vid] = expires_at
        self._stats.append({"ok": True, "ts": datetime.now().strftime("%H:%M:%S")})
        self._wake.set()
        return True

    async def acquire(self, stop: asyncio.Event | None) -> str | None:
        while stop is None or not stop.is_set():
            self._expire()
            if self._available:
                vid = next(iter(self._available))
                self._used[vid] = self._available.pop(vid)
                return vid
            self._wake.clear()
            if stop is None:
                await self._wake.wait()
                continue
            waiters = (asyncio.create_task(self._wake.wait()), asyncio.create_task(stop.wait()))
            try:
                await asyncio.wait(waiters, return_when=asyncio.FIRST_COMPLETED)
            finally:
                for waiter in waiters:
                    waiter.cancel()
                await asyncio.gather(*waiters, return_exceptions=True)
        return None

    def snapshot(self) -> dict:
        self._expire()
        return {"running": bool(self._owners), "count": len(self._available), "stats": list(self._stats)}

    def _expire(self) -> None:
        now = time.time()
        for entries in (self._available, self._used):
            for vid, expiry in tuple(entries.items()):
                if expiry <= now:
                    del entries[vid]
