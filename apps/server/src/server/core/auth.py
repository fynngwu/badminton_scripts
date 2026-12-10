"""以完整凭证统一管理账号、有效期和刷新。"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
import math
import time
from collections.abc import Awaitable, Callable
from datetime import datetime

from protocol.messages import Credential, UserInfo
from server.core.device import Device, DeviceError


log = logging.getLogger("court")
TOKEN_LIFETIME = 600.0
REFRESH_MARGIN = 5.0


class AuthError(RuntimeError):
    pass


def _validity(credential: Credential) -> tuple[float, float]:
    try:
        issued = datetime.fromisoformat(credential.issued_at).timestamp()
    except (ValueError, OverflowError, OSError):
        raise AuthError("Token 签发时间无效") from None
    # 仅使用已从平台取得或核验过的凭证。声明只用于本地过期判断。
    parts = credential.token.split(".")
    if len(parts) == 3:
        try:
            payload = base64.urlsafe_b64decode(parts[1] + "=" * (-len(parts[1]) % 4))
            expiry = json.loads(payload).get("exp")
            if type(expiry) in (int, float) and math.isfinite(expiry):
                return issued, float(expiry)
        except (ValueError, AttributeError, OverflowError):
            pass
    return issued, issued + TOKEN_LIFETIME


class AuthManager:
    def __init__(self, device: Device, expected_user: Callable[[], UserInfo | None] | None = None):
        self._device = device
        self._device.on_credential = self.update
        self._expected_user = expected_user
        self.on_change: Callable[[], None] | None = None
        self._credential: Credential | None = None
        self._invalidated = False
        self._refresh_task: asyncio.Task[Credential] | None = None
        # 只保留摘要。即使旧 Token 重新上报时附带较新的签发时间，也不会重新生效。
        self._seen: set[bytes] = set()
        self._error = ""

    @property
    def user(self) -> UserInfo | None:
        return self._credential.user if self._credential else None

    def _account(self) -> UserInfo | None:
        configured = self._expected_user() if self._expected_user is not None else None
        return configured if configured and configured.id else self.user

    def _check_account(self, user: UserInfo) -> None:
        expected = self._account()
        if expected is not None and (user.id, user.customer_id) != (expected.id, expected.customer_id):
            raise AuthError("凭证账号与当前配置账号不一致，请使用原账号凭证")

    def _active(self) -> Credential | None:
        credential = self._credential
        if credential is not None and not self._invalidated:
            try:
                self._check_account(credential.user)
                if _validity(credential)[1] > time.time() + REFRESH_MARGIN:
                    return credential
            except AuthError:
                pass
        return None

    async def get(self) -> Credential:
        return self._active() or await self.refresh()

    async def refresh(self) -> Credential:
        if self._refresh_task is None or self._refresh_task.done():
            self._refresh_task = asyncio.create_task(self._refresh(), name="credential-refresh")
            self._refresh_task.add_done_callback(self._consume)
        return await asyncio.shield(self._refresh_task)

    @staticmethod
    def _consume(task: asyncio.Task) -> None:
        if not task.cancelled():
            task.exception()

    async def _refresh(self) -> Credential:
        previous = self._credential
        try:
            await self._device.refresh()
        except DeviceError as exc:
            current = self._active()
            if current is not None and current is not previous:
                return current
            raise AuthError(self._error or str(exc)) from exc
        current = self._active()
        if current is None:
            raise AuthError(self._error or "未取得有效 Token")
        return current

    async def close(self) -> None:
        if self._refresh_task is not None:
            self._refresh_task.cancel()
            await asyncio.gather(self._refresh_task, return_exceptions=True)

    def invalidate(self, token: str) -> None:
        if self._credential is not None and self._credential.token == token and not self._invalidated:
            self._invalidated = True
            self._changed()

    def _check_update(self, credential: Credential) -> bytes:
        self._check_account(credential.user)
        issued, expires = _validity(credential)
        if expires <= time.time() + REFRESH_MARGIN:
            raise AuthError("Token 已过期或即将过期")
        fingerprint = hashlib.sha256(credential.token.encode()).digest()
        if fingerprint in self._seen or (self._credential and issued < _validity(self._credential)[0]):
            raise AuthError("Token 已被更新的凭证替换")
        return fingerprint

    def update(self, credential: Credential) -> bool:
        if self._credential and self._credential.token == credential.token:
            return False
        try:
            fingerprint = self._check_update(credential)
        except AuthError as exc:
            if self._error != str(exc):
                self._error = str(exc)
                log.warning("[凭证] 拒绝更新：%s", exc)
                self._changed()
            return False

        self._seen.add(fingerprint)
        self._credential = credential
        self._invalidated = False
        self._error = ""
        log.info("[凭证] 已更新，签发 %s", credential.issued_at)
        self._changed()
        return True

    async def verify_manual(self, token: str, *, verify: Callable[[str, str], Awaitable[UserInfo]],
                            issued_at: str = "") -> Credential:
        expected = self._account()
        token = token.strip()
        if not token or expected is None:
            raise AuthError("请先通过采集端确认账号，再手动配置 Token" if token else "Token 为空")
        if self._credential and self._credential.token == token:
            if self._active() is None:
                raise AuthError("当前 Token 已失效或即将过期")
            return self._credential
        user = await verify(token, expected.id)
        if (user.id, user.customer_id) != (expected.id, expected.customer_id):
            raise AuthError("手动 Token 与当前配置账号不一致")
        if self._credential and self._credential.token == token and self._active() is not None:
            return self._credential
        credential = Credential(token, issued_at or datetime.now().astimezone().isoformat(), user)
        self._check_update(credential)
        return credential

    def snapshot(self) -> dict:
        credential = self._credential
        issued, expires = _validity(credential) if credential else (None, None)
        return {"token_set": credential is not None, "valid": self._active() is not None,
                "issued_at": credential.issued_at if credential else "",
                "issued_epoch": issued, "refresh_epoch": expires - REFRESH_MARGIN if expires else None,
                "error": self._error}

    def _changed(self) -> None:
        if self.on_change is not None:
            self.on_change()
