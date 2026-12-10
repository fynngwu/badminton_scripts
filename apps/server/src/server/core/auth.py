"""共享凭证存储、刷新与鉴权失败恢复。"""
from __future__ import annotations

import asyncio
import base64
import json
import logging
import math
from collections.abc import Awaitable, Callable
from dataclasses import replace
from datetime import datetime

from protocol.messages import Credential, UserInfo
from server.core.device import Device, DeviceError
from server.data.models import Result, ResultStatus

log = logging.getLogger("court")


class AuthError(RuntimeError):
    pass


def _display_times(credential: Credential) -> tuple[float | None, float | None]:
    try:
        issued = datetime.fromisoformat(credential.issued_at).timestamp()
    except (ValueError, OverflowError, OSError):
        issued = None
    parts = credential.token.split(".")
    if len(parts) == 3:
        try:
            expiry = json.loads(base64.urlsafe_b64decode(parts[1] + "=" * (-len(parts[1]) % 4))).get("exp")
            if type(expiry) in (int, float) and math.isfinite(expiry):
                return issued, float(expiry)
        except (ValueError, AttributeError, OverflowError):
            pass
    return issued, issued + 600 if issued is not None else None


def _observe_refresh(task: asyncio.Task) -> None:
    # 查询结束可以取消自己的等待，采集端刷新仍有其他请求可复用。
    if not task.cancelled():
        task.exception()


class AuthManager:
    def __init__(self, device: Device, expected_user: Callable[[], UserInfo | None]):
        self._device = device
        device.on_credential = self.update
        self._expected_user = expected_user
        self.on_change: Callable[[], None] | None = None
        self._credential: Credential | None = None
        self._rejected_token = ""
        self._refresh_task: asyncio.Task[Credential] | None = None

    @property
    def user(self) -> UserInfo | None:
        return self._credential.user if self._credential else None

    def update(self, credential: Credential) -> bool:
        expected = self._expected_user() or self.user
        user = credential.user
        if expected and expected.id and (user.id, user.customer_id) != (expected.id, expected.customer_id):
            log.warning("[凭证] 拒绝更新：凭证账号与当前配置账号不一致")
            return False
        if credential.token == self._rejected_token or (self._credential and self._credential.token == credential.token):
            return False
        self._credential = credential
        self._changed()
        return True

    async def get(self) -> Credential:
        if self._credential is not None:
            return self._credential
        if self._refresh_task is None or self._refresh_task.done():
            self._refresh_task = asyncio.create_task(self._device.refresh(), name="credential-refresh")
            self._refresh_task.add_done_callback(_observe_refresh)
        try:
            return await asyncio.shield(self._refresh_task)
        except DeviceError as exc:
            raise AuthError(str(exc)) from exc

    async def request(self, send: Callable[[Credential], Awaitable[Result]]) -> Result:
        failure = None
        for _ in range(2):
            try:
                credential = await self.get()
            except AuthError as exc:
                return (replace(failure, message=f"{failure.message}；凭证恢复失败：{exc}") if failure
                        else Result(ResultStatus.AUTH_FAILED, str(exc)))
            failure = await send(credential)
            if failure.status != ResultStatus.AUTH_FAILED:
                return failure
            if self._credential is credential:
                self._rejected_token = credential.token
                self._credential = None
                self._changed()
        return failure

    async def verify_manual(self, token: str, *, verify: Callable[[str, str], Awaitable[UserInfo]],
                            issued_at: str = "") -> Credential:
        if token == self._rejected_token:
            raise AuthError("平台已拒绝该 Token，请使用新凭证")
        expected = self._expected_user() or self.user
        if not expected or not expected.id:
            raise AuthError("请先通过采集端确认账号，再手动配置 Token")
        if self._credential and self._credential.token == token:
            return self._credential
        user = await verify(token, expected.id)
        if (user.id, user.customer_id) != (expected.id, expected.customer_id):
            raise AuthError("手动 Token 与当前配置账号不一致")
        return Credential(token, issued_at or datetime.now().astimezone().isoformat(), user)

    def snapshot(self) -> dict:
        credential = self._credential
        issued, expires = _display_times(credential) if credential else (None, None)
        return {"token_set": credential is not None, "issued_at": credential.issued_at if credential else "",
                "issued_epoch": issued, "expires_epoch": expires}

    async def close(self) -> None:
        if self._refresh_task is not None:
            self._refresh_task.cancel()
            await asyncio.gather(self._refresh_task, return_exceptions=True)

    def _changed(self) -> None:
        if self.on_change is not None:
            self.on_change()
