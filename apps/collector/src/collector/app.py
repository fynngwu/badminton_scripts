"""Windows 凭证采集端入口。

    采集端只负责本机 Windows 操作：托管 mitmdump、捕获签发凭证、响应主服务的刷新请求。
    它不读主服务的配置，也不保存凭证。
"""
from __future__ import annotations

import asyncio
import logging
import sys
import time
from dataclasses import dataclass
from pathlib import Path

from protocol.messages import Credential

from collector.connection import ServerConnection
from collector.inbox import CredentialInbox
from collector.mitmdump import MitmProxy
from collector.window import refresh as refresh_window


log = logging.getLogger("collector")

RESERVATION_HOST = "reservation.sustech.edu.cn"
NAV_TITLE = "场地预约"
SEARCH_TITLE = "请输入搜索的场馆"
OPERATION_BUDGET = 5.0
PROCESS_TIMEOUT = 7.0


@dataclass(frozen=True)
class Settings:
    mitm_host: str = "127.0.0.1"
    mitm_port: int = 8080
    inbox_port: int = 8765
    server: str = ""
    device: str = "windows-collector"

    @classmethod
    def from_file(cls, path: Path) -> "Settings":
        import tomllib

        if not path.is_file():
            return cls()
        data = tomllib.loads(path.read_text(encoding="utf-8"))
        mitm = data.get("mitm") or {}
        device = data.get("device") or {}
        return cls(
            mitm_host=str(mitm.get("host") or "127.0.0.1"),
            mitm_port=int(mitm.get("port") or 8080),
            inbox_port=int(mitm.get("inbox_port") or 8765),
            server=str(device.get("server") or ""),
            device=str(device.get("name") or "windows-collector"),
        )


async def trigger_window_refresh() -> bool:
    started = time.monotonic()
    try:
        sent = await asyncio.wait_for(
            asyncio.to_thread(refresh_window, RESERVATION_HOST, NAV_TITLE,
                              SEARCH_TITLE, OPERATION_BUDGET),
            timeout=PROCESS_TIMEOUT)
    except asyncio.TimeoutError:
        log.warning("[refresh] 窗口操作超过 %.0fs 未返回", PROCESS_TIMEOUT)
        return False
    log.info("[refresh] 窗口操作完成 sent=%s (%.0fms)", sent, (time.monotonic() - started) * 1000)
    return sent


async def refresh_credential(inbox: CredentialInbox, wait: float, rounds: int) -> Credential | None:
    for round_no in range(1, rounds + 1):
        log.info("[refresh] 第 %d/%d 轮：触发窗口刷新，最多等待 %.1fs", round_no, rounds, wait)
        await trigger_window_refresh()
        credential = await inbox.wait_for_change(wait)
        if credential is not None:
            return credential
        log.warning("[refresh] 第 %d/%d 轮未捕获新凭证", round_no, rounds)
    return None


def server_websocket(settings: Settings) -> str:
    server = settings.server.strip()
    if not server:
        raise SystemExit("collector.toml 缺少 [device] server：请填写主服务的 Tailscale 地址与端口")
    if server.startswith(("ws://", "wss://")):
        return server.rstrip("/") + "/api/device/ws"
    return f"ws://{server}/api/device/ws"


def setup_logging() -> None:
    logging.basicConfig(level=logging.INFO, format="[%(asctime)s] [%(levelname)s] %(message)s",
                        datefmt="%H:%M:%S")


async def run(settings: Settings) -> None:
    inbox = CredentialInbox("127.0.0.1", settings.inbox_port)
    proxy = MitmProxy(settings.mitm_host, settings.mitm_port)
    connection = ServerConnection(server_websocket(settings), settings.device,
                                  inbox.wait_for_change)
    if not await proxy.ensure():
        log.error("[mitm] 未能就绪，凭证捕获不可用")
    log.info("[collector] 本地就绪：mitm %s:%d，凭证接收 127.0.0.1:%d",
             settings.mitm_host, settings.mitm_port, settings.inbox_port)
    connection.start()
    try:
        await asyncio.Event().wait()
    finally:
        await connection.stop()
        inbox.stop()
        proxy.stop()


def main() -> None:
    setup_logging()
    settings = Settings.from_file(Path(__file__).resolve().parents[2] / "collector.toml")
    try:
        asyncio.run(run(settings))
    except KeyboardInterrupt:
        log.info("[collector] 收到中断，退出")


if __name__ == "__main__":
    if sys.platform != "win32":
        print("采集端只在 Windows 运行：窗口刷新依赖 pywin32/pywinauto。", file=sys.stderr)
    main()
