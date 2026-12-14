"""Windows 凭证采集端入口。

    采集端负责本机 Windows 操作：托管 mitmdump、转发采集事件，并在本机设备
    通道上响应主服务下发的刷新请求。连接由主服务发起；采集端不读主服务的配置，
    不保存凭证到磁盘，不主动连接任何主服务，也不需要知道自身或主服务的地址。
    设备通道监听所有网卡以便经 Tailscale 被拨号，访问控制由 Windows 防火墙与
    Tailscale ACL 负责。

    握手后重放每一类最近收到的事件，凭证状态由主服务管理。
"""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
from logging.handlers import TimedRotatingFileHandler
from pathlib import Path
from time import monotonic, time

from websockets.asyncio.server import ServerConnection, serve
from websockets.exceptions import ConnectionClosed

from protocol.messages import (
    PROTOCOL_VERSION, CredentialUpdate, Envelope, MessageType, credential_report, hello, refresh_result,
)

from collector.capture import Capture
from collector.settings import Settings, data_dir
from collector.window import refresh


log = logging.getLogger("collector")

LOG_NAME = "collector.log"
CLOSE_BUSY = 4409
CLOSE_PROTOCOL_MISMATCH = 4000
HANDSHAKE_TIMEOUT = 5.0
SEND_TIMEOUT = 5.0


class Collector:
    """采集端运行态：采集事件、Server 连接与窗口刷新入口。"""

    def __init__(self, settings: Settings, *, mitm: bool = True) -> None:
        self.settings = settings
        self.capture = Capture(settings, mitm=mitm, on_update=self.accept)
        self.refresh_window = refresh

        self.reports: dict[type, CredentialUpdate] = {}
        self.connection: ServerConnection | None = None
        self.ready = False
        self.send_lock = asyncio.Lock()

    async def run(self) -> None:
        try:
            await self.capture.start()

            async with serve(self.session, self.settings.device_host,
                             self.settings.device_port, ping_interval=20.0,
                             ping_timeout=20.0):
                log.info("[device] 监听 %s:%d，等待 Server 连接",
                         self.settings.device_host, self.settings.device_port)
                session = os.environ.get("COURT_SESSION")
                if not session:
                    await asyncio.Future()
                else:
                    folder = Path(session)
                    (folder / "collector.ready").touch()
                    while not (folder / "stop").exists():
                        await asyncio.sleep(0.5)
        except RuntimeError as exc:
            # 本地捕获无法就绪时采集端无从工作：明确报错并由进程退出。
            raise SystemExit(f"采集端未就绪：{exc}") from None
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
                for update in self.reports.values():
                    await send(ws, credential_report(update, replay=True))

            async for raw in ws:
                received_at = time()
                message = Envelope.from_dict(json.loads(raw))
                if message.type is not MessageType.REFRESH_REQUEST:
                    log.warning("[device] 收到主服务不处理的消息：%s", message.type)
                    continue
                await self.refresh_once(ws, message.id, received_at)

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

    async def refresh_once(self, ws: ServerConnection, request_id: str, received_at: float) -> None:
        """一次刷新请求只做一次窗口操作，并回答是否成功发出刷新快捷键。"""
        log.info("[device] 收到刷新请求 %s", request_id)
        started = monotonic()
        try:
            ok = await self.refresh_window()
        except Exception:
            # 窗口操作的未预期异常只影响这一次请求，不能把主服务连接一起断掉。
            log.exception("[device] 刷新请求 %s 执行异常", request_id)
            ok = False
        elapsed_ms = int((monotonic() - started) * 1000)
        log.log(logging.INFO if ok else logging.WARNING,
                "[device] 刷新请求 %s 结束：%s（%dms）", request_id,
                "已发送刷新快捷键" if ok else "窗口刷新失败", elapsed_ms)
        try:
            async with self.send_lock:
                await send(ws, refresh_result(request_id, ok,
                                              "" if ok else "窗口刷新失败", elapsed_ms,
                                              received_at=received_at))
        except (ConnectionClosed, OSError, TimeoutError) as exc:
            # 连接已不可用：关闭它，主服务重连后再发起新的刷新请求。
            log.warning("[device] 发送刷新结果失败：%s", exc)
            await ws.close()

    # ── 凭证 ───────────────────────────────────────────────
    async def accept(self, update: CredentialUpdate) -> None:
        """逐条转发采集事件，并保留各类最近收到的事件以供重连同步。"""
        async with self.send_lock:
            previous = next(reversed(self.reports.values()), None)
            self.reports.pop(type(update), None)
            self.reports[type(update)] = update
            log.info("[凭证] %s", "原 Token 仍然有效" if previous and previous.token == update.token else "获取新 Token")
            ws = self.connection
            if not self.ready or ws is None:
                return
            try:
                await send(ws, credential_report(update))
            except (ConnectionClosed, OSError, TimeoutError) as exc:
                log.warning("[device] 凭证上报失败：%s", exc)
                await ws.close()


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
                        help="数据目录，存放 collector.log（默认当前目录）")
    args = parser.parse_args()
    folder = data_dir(args.data_dir)
    setup_logging(folder)
    settings = Settings()
    log.info("[collector] 设备通道 %s:%d；凭证接收 %s:%d",
             settings.device_host, settings.device_port,
             settings.inbox_host, settings.inbox_port)
    try:
        asyncio.run(Collector(settings).run())
    except KeyboardInterrupt:
        log.info("[collector] 收到中断，退出")


if __name__ == "__main__":
    main()
