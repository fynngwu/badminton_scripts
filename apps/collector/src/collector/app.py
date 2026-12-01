"""Windows 凭证采集端入口。

    采集端只负责本机 Windows 操作：托管 mitmdump、捕获签发凭证、响应主服务的刷新请求。
    它不读主服务的配置，也不保存凭证。
"""
from __future__ import annotations

import asyncio
import logging
import os
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from threading import Thread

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
CONFIG_PATH = Path(os.environ.get("COLLECTOR_CONFIG") or Path.cwd() / "collector.toml")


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


class WindowWorker:
    """串行执行本机窗口操作。

        window.refresh 自带操作预算并负责释放输入独占；这里只再加一道进程级超时。
        线程必须是守护线程：超时后采集端仍能立即退出，而不是被卡住的窗口操作拖住。
    """

    def __init__(self) -> None:
        self._thread: Thread | None = None

    @property
    def busy(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    async def run(self) -> bool:
        if self.busy:
            log.warning("[refresh] 上一次窗口操作仍在进行，跳过本次刷新")
            return False
        outcome: dict = {}
        self._thread = Thread(target=self._work, args=(outcome,),
                              name="window-refresh", daemon=True)
        started = time.monotonic()
        self._thread.start()
        while self._thread.is_alive() and time.monotonic() - started < PROCESS_TIMEOUT:
            await asyncio.sleep(0.05)
        if self._thread.is_alive():
            log.warning("[refresh] 窗口操作超过 %.0fs 未返回", PROCESS_TIMEOUT)
            return False
        sent = bool(outcome.get("sent"))
        log.info("[refresh] 窗口操作完成 sent=%s (%.0fms)",
                 sent, (time.monotonic() - started) * 1000)
        return sent

    def _work(self, outcome: dict) -> None:
        try:
            outcome["sent"] = refresh_window(RESERVATION_HOST, NAV_TITLE,
                                             SEARCH_TITLE, OPERATION_BUDGET)
        except Exception as exc:
            log.error("[refresh] 窗口操作异常：%r", exc)
            outcome["sent"] = False


async def refresh_credential(inbox: CredentialInbox, worker: WindowWorker,
                            wait: float, rounds: int) -> Credential | None:
    for round_no in range(1, rounds + 1):
        log.info("[refresh] 第 %d/%d 轮：触发窗口刷新，最多等待 %.1fs", round_no, rounds, wait)
        await worker.run()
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
    url = server_websocket(settings)
    inbox = CredentialInbox("127.0.0.1", settings.inbox_port)
    proxy = MitmProxy(settings.mitm_host, settings.mitm_port)
    worker = WindowWorker()
    connection = ServerConnection(url, settings.device,
                                  lambda wait, rounds: refresh_credential(inbox, worker, wait, rounds),
                                  inbox.pending, inbox.mark_reported)
    if not await proxy.ensure():
        log.error("[mitm] 未能就绪，凭证捕获不可用")
    log.info("[collector] 本地就绪：mitm %s:%d，凭证接收 127.0.0.1:%d",
             settings.mitm_host, settings.mitm_port, settings.inbox_port)
    connection.start()
    try:
        await asyncio.Event().wait()
    finally:
        log.info("[collector] 正在停止：关闭设备连接、凭证接收与 mitmdump")
        await connection.stop()
        inbox.stop()
        proxy.stop()


def main() -> None:
    setup_logging()
    settings = Settings.from_file(CONFIG_PATH)
    try:
        asyncio.run(run(settings))
    except KeyboardInterrupt:
        log.info("[collector] 收到中断，退出")


if __name__ == "__main__":
    if sys.platform != "win32":
        print("采集端只在 Windows 运行：窗口刷新依赖 pywin32/pywinauto。", file=sys.stderr)
    main()
