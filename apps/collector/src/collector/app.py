"""Windows 凭证采集端入口。

    采集端只负责本机 Windows 操作：托管 mitmdump、保存捕获到的凭证，并在本机设备
    通道上响应主服务下发的刷新请求。连接由主服务发起；采集端不读主服务的配置，
    不保存凭证到磁盘，也不主动连接任何主服务。

    运行态只有一份：credential 是唯一的完整凭证，connection 是唯一的 Server 连接，
    ready 表示该连接已完成握手、可以（且只应）接收刷新请求。凭证与连接状态都只在
    本事件循环里修改，accept 是凭证的唯一更新入口。
"""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import tomllib
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from logging.handlers import TimedRotatingFileHandler
from pathlib import Path
from time import monotonic

from websockets.asyncio.server import ServerConnection, serve
from websockets.exceptions import ConnectionClosed

from protocol.messages import (
    PROTOCOL_VERSION, Credential, Envelope, MessageType, credential_report, hello, refresh_result,
)

from collector.capture import Capture, TokenUpdate


log = logging.getLogger("collector")

CONFIG_NAME = "collector.toml"
LOG_NAME = "collector.log"
CLOSE_BUSY = 4409
CLOSE_PROTOCOL_MISMATCH = 4000
HANDSHAKE_TIMEOUT = 5.0
SEND_TIMEOUT = 5.0


def data_dir(explicit: Path | None) -> Path:
    chosen = explicit or os.environ.get("COLLECTOR_DATA_DIR") or Path.cwd()
    return Path(chosen).expanduser().resolve()


@dataclass(frozen=True)
class Settings:
    mitm_host: str = "127.0.0.1"
    mitm_port: int = 8080
    inbox_port: int = 8765
    device_host: str = "0.0.0.0"
    device_port: int = 8766

    @classmethod
    def from_file(cls, path: Path) -> Settings:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
        mitm = data.get("mitm") or {}
        device = data.get("device") or {}
        try:
            settings = cls(
                mitm_host=str(mitm.get("host") or "127.0.0.1"),
                mitm_port=int(mitm.get("port") or 8080),
                inbox_port=int(mitm.get("inbox_port") or 8765),
                device_host=str(device.get("host") or "0.0.0.0"),
                device_port=int(device.get("port") or 8766),
            )
        except (TypeError, ValueError) as exc:
            raise SystemExit(f"collector.toml 端口配置无效（[mitm] / [device] port）：{exc}") from None
        if not 1 <= settings.device_port <= 65535:
            raise SystemExit(f"collector.toml [device] port 超出范围：{settings.device_port}")
        return settings


def _window_refresh() -> Callable[[], Awaitable[bool]]:
    from collector.window import refresh

    return refresh


class Collector:
    """采集端运行态：唯一的凭证、唯一的 Server 连接与唯一的窗口刷新入口。"""

    def __init__(self, settings: Settings, *, mitm: bool = True) -> None:
        self.settings = settings
        # 采集只提供两种凭证更新；初始化与否由本地的 credential 决定。
        self.capture = Capture(settings, mitm=mitm, on_update=self.accept)
        # 窗口操作依赖 Windows 库：在启动时确定入口，缺少依赖在启动阶段暴露。
        self.refresh_window: Callable[[], Awaitable[bool]] = _window_refresh()

        self.credential: Credential | None = None
        self.connection: ServerConnection | None = None
        self.ready = False
        self.send_lock = asyncio.Lock()

    async def run(self) -> None:
        try:
            await self.capture.start()

            async with serve(self.session, self.settings.device_host,
                             self.settings.device_port, ping_interval=20.0,
                             ping_timeout=20.0, max_queue=None):
                log.info("[device] 设备通道已就绪：ws://%s:%d/device（等待主服务连接）",
                         self.settings.device_host, self.settings.device_port)
                await asyncio.Future()
        finally:
            await self.capture.stop()

    # ── Server 连接 ────────────────────────────────────────
    async def session(self, ws: ServerConnection) -> None:
        """主服务唯一的连接：握手、同步当前凭证，然后响应刷新请求。"""
        peer = ws.remote_address[0]
        if self.connection is not None:
            log.warning("[device] 拒绝第二个主服务连接：%s", peer)
            await ws.close(CLOSE_BUSY, "Collector busy")
            return

        self.connection = ws
        self.ready = False
        try:
            if not await self.handshake(ws):
                await ws.close(CLOSE_PROTOCOL_MISMATCH, "protocol mismatch")
                return
            log.info("[device] 主服务已连接：%s", peer)

            async with self.send_lock:
                self.ready = True
                if self.credential is not None:
                    await send(ws, credential_report(self.credential))

            async for raw in ws:
                message = Envelope.from_dict(json.loads(raw))
                if message.type is not MessageType.REFRESH_REQUEST:
                    log.warning("[device] 收到主服务不处理的消息：%s", message.type)
                    continue
                await self.on_refresh_request(ws, message.id)

        except ConnectionClosed as exc:
            log.info("[device] 主服务连接已断开：%s", exc)
        except (OSError, TimeoutError, ValueError) as exc:
            log.warning("[device] 设备通道异常：%s", exc)
        finally:
            self.ready = False
            self.connection = None
            log.info("[device] 主服务已离线：%s", peer)

    async def handshake(self, ws: ServerConnection) -> bool:
        """交换 hello 并校验协议版本；等待对端的第一条消息有明确时限。"""
        async with asyncio.timeout(HANDSHAKE_TIMEOUT):
            await send(ws, hello(PROTOCOL_VERSION))
            reply = Envelope.from_dict(json.loads(await ws.recv()))

        if reply.type is not MessageType.HELLO:
            log.warning("[device] 握手失败：主服务首条消息为 %s", reply.type)
            return False
        version = reply.payload.get("protocol")
        if version != PROTOCOL_VERSION:
            log.error("[device] 协议版本不一致：采集端 %d，主服务 %r；请同时更新两端",
                      PROTOCOL_VERSION, version)
            return False
        return True

    async def on_refresh_request(self, ws: ServerConnection, request_id: str) -> None:
        """一次刷新请求只做一次窗口操作，并回答是否成功发出刷新快捷键。"""
        log.info("[device] 收到刷新请求 %s", request_id)
        started = monotonic()
        try:
            ok = await self.refresh_window()
        except Exception:
            # 窗口操作的未预期异常只影响这一次请求，不能把主服务连接一起断掉。
            log.exception("[device] 刷新请求 %s 执行异常", request_id)
            ok = False
        message = refresh_result(
            request_id, ok, "" if ok else "窗口刷新失败",
            elapsed_ms=int((monotonic() - started) * 1000),
        )
        log.log(logging.INFO if ok else logging.WARNING,
                "[device] 刷新请求 %s 结束：%s（%dms）", request_id,
                "已发送刷新快捷键" if ok else "窗口刷新失败", message.payload["elapsed_ms"])
        try:
            async with self.send_lock:
                await send(ws, message)
        except (ConnectionClosed, OSError, TimeoutError) as exc:
            # 连接已不可用：关闭它，主服务重连后再发起新的刷新请求。
            log.warning("[device] 发送刷新结果失败：%s", exc)
            await ws.close()

    # ── 凭证 ───────────────────────────────────────────────
    async def accept(self, update: Credential | TokenUpdate) -> None:
        """凭证的唯一更新入口：初始化只接受一次，之后只接受新 Token。

            记录成功就代表本地已经持有该凭证；改了才上报，上报失败不回滚本地状态，
            主服务重连时按当前完整凭证重新同步。
        """
        async with self.send_lock:
            if isinstance(update, Credential):
                if self.credential is not None:
                    return
                self.credential = update
            else:
                if self.credential is None:
                    log.warning("[TOKEN] 初始化尚未完成，忽略新 Token")
                    return
                if update.token == self.credential.token:
                    return
                self.credential = self.credential.with_token(update.token, update.issued_at)

            log.info("[TOKEN] 已更新凭证 @ %s", self.credential.issued_at)

            if not self.ready or self.connection is None:
                return
            try:
                await send(self.connection, credential_report(self.credential))
            except (ConnectionClosed, OSError, TimeoutError) as exc:
                # 本地凭证已保留：关闭连接，主服务重连后同步。
                log.warning("[device] 凭证上报失败：%s", exc)
                await self.connection.close()


async def send(ws: ServerConnection, message: Envelope) -> None:
    await asyncio.wait_for(ws.send(json.dumps(message.to_dict())), timeout=SEND_TIMEOUT)


def setup_logging(folder: Path) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    handlers: list[logging.Handler] = [logging.StreamHandler()]
    archive = TimedRotatingFileHandler(folder / LOG_NAME, when="midnight",
                                       backupCount=7, encoding="utf-8")
    archive.suffix = "%Y-%m-%d"
    handlers.append(archive)
    logging.basicConfig(level=logging.INFO, handlers=handlers,
                        format="[%(asctime)s] [%(levelname)s] %(message)s",
                        datefmt="%Y-%m-%d %H:%M:%S")


def main() -> None:
    parser = argparse.ArgumentParser(prog="python -m collector.app",
                                     description="场馆预约助手采集端（仅 Windows）")
    parser.add_argument("--data-dir", default="",
                        help="数据目录，存放 collector.toml 与日志（默认当前目录）")
    parser.add_argument("--no-mitm", action="store_true",
                        help="不起动 mitmdump，只提供设备通道（本机联调设备链路用）")
    args = parser.parse_args()
    folder = data_dir(Path(args.data_dir) if args.data_dir else None)
    setup_logging(folder)
    if not args.no_mitm and os.name != "nt":
        log.error("[collector] 采集端只在 Windows 运行：窗口刷新依赖 pywin32/pywinauto；"
                  "非 Windows 上仅 --no-mitm 可用于联调设备链路")
        raise SystemExit(2)
    config_file = folder / CONFIG_NAME
    if not config_file.is_file():
        parser.error(f"{config_file} 不存在：请先复制 collector.example.toml 并填写")
    settings = Settings.from_file(config_file)
    try:
        asyncio.run(Collector(settings, mitm=not args.no_mitm).run())
    except KeyboardInterrupt:
        log.info("[collector] 收到中断，退出")


if __name__ == "__main__":
    main()
