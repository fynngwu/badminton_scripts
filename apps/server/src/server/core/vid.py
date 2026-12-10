"""Lifetimes and ownership for verification proofs issued by the platform."""
from __future__ import annotations

import logging
import time
from collections import deque
from datetime import datetime

log = logging.getLogger("court")


class VidUnavailable(RuntimeError):
    pass


class VidPool:
    def __init__(self):
        self._owners: set[str] = set()
        self._entries: dict[str, tuple[float, bool]] = {}
        self._stats: deque[dict] = deque(maxlen=8)

    async def start(self, owner: str = "manual") -> None:
        if not self._owners:
            log.info("VID 池已启动，等待平台签发的验证凭证")
        self._owners.add(owner)

    async def stop(self, owner: str = "manual") -> None:
        if owner not in self._owners:
            return
        self._owners.remove(owner)
        if not self._owners:
            self._entries.clear()
            log.info("VID 池已停止")

    async def close(self) -> None:
        for owner in tuple(self._owners):
            await self.stop(owner)

    def provide(self, vid: str, *, expires_at: float) -> bool:
        """Accept a proof from a supported issuer after platform verification."""
        self._expire()
        if not self._owners or not vid or expires_at <= time.time() or vid in self._entries:
            return False
        fresh = [key for key, (_, used) in self._entries.items() if not used]
        if len(fresh) >= 6:
            # Retain the expiry of the discarded proof so it cannot be added again.
            key = fresh[0]
            self._entries[key] = (self._entries[key][0], True)
        self._entries[vid] = (min(expires_at, time.time() + 7.9), False)
        self._stats.append({"ok": True, "ts": datetime.now().strftime("%H:%M:%S")})
        return True

    async def acquire(self) -> str:
        self._expire()
        for vid, (expires_at, used) in self._entries.items():
            if not used:
                self._entries[vid] = (expires_at, True)
                return vid
        raise VidUnavailable("缺少平台签发的有效验证凭证，预约未提交")

    def snapshot(self) -> dict:
        self._expire()
        return {
            "running": bool(self._owners),
            "count": sum(not used for _, used in self._entries.values()),
            "stats": list(self._stats),
        }

    def _expire(self) -> None:
        now = time.time()
        for vid, (expires_at, _) in tuple(self._entries.items()):
            if expires_at <= now:
                del self._entries[vid]
