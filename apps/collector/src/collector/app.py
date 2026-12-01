"""Windows 凭证采集端入口。

    采集端只负责本机 Windows 操作：托管 mitmdump、捕获签发凭证、响应主服务的刷新请求。
    它不读主服务的配置，也不保存凭证。
"""
from __future__ import annotations

import argparse
import asyncio
import logging
import os
import sys
import time
import tomllib
from dataclasses import dataclass
from logging.handlers import TimedRotatingFileHandler
from pathlib import Path
from threading import Thread

from protocol.messages import WINDOW_REFRESH_BUDGET_SEC, Credential

from collector.connection import ServerConnection
from collector.inbox import CredentialInbox
from collector.mitmdump import MitmProxy
if sys.platform == "win32":
    from collector.window import refresh as refresh_window


log = logging.getLogger("collector")

RESERVATION_HOST = "reservation.sustech.edu.cn"
NAV_TITLE = "场地预约"
SEARCH_TITLE = "请输入搜索的场馆"
OPERATION_BUDGET = 5.0
CONFIG_NAME = "collector.toml"
LOG_NAME = "collector.log"


def data_dir(explicit: Path | None) -> Path:
    chosen = explicit or os.environ.get("COLLECTOR_DATA_DIR") or Path.cwd()
    return Path(chosen).expanduser().resolve()


@dataclass(frozen=True)
class Settings:
    mitm_host: str = "127.0.0.1"
    mitm_port: int = 8080
    inbox_port: int = 8765
    server: str = ""
    device: str = "windows-collector"

    @classmethod
    def from_file(cls, path: Path) -> Settings:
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
        while self._thread.is_alive() and time.monotonic() - started < WINDOW_REFRESH_BUDGET_SEC:
            await asyncio.sleep(0.05)
        if self._thread.is_alive():
            log.warning("[refresh] 窗口操作超过 %.0fs 未返回", WINDOW_REFRESH_BUDGET_SEC)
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
                            wait: float, rounds: int) -> tuple[Credential | None, int]:
    for round_no in range(1, rounds + 1):
        log.info("[refresh] 第 %d/%d 轮：触发窗口刷新，最多等待 %.1fs", round_no, rounds, wait)
        await worker.run()
        credential = await inbox.wait_for_change(wait)
        if credential is not None:
            return credential, round_no
        log.warning("[refresh] 第 %d/%d 轮未捕获新凭证", round_no, rounds)
    return None, rounds


def server_websocket(settings: Settings) -> str:
    server = settings.server.strip()
    if not server:
        raise SystemExit("collector.toml 缺少 [device] server：请填写主服务的 Tailscale 地址与端口")
    if server.startswith(("ws://", "wss://")):
        return server.rstrip("/") + "/api/device/ws"
    return f"ws://{server}/api/device/ws"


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


async def run(settings: Settings) -> None:
    url = server_websocket(settings)
    inbox = CredentialInbox("127.0.0.1", settings.inbox_port)
    proxy = MitmProxy(settings.mitm_host, settings.mitm_port, settings.inbox_port)
    worker = WindowWorker()
    connection = ServerConnection(url, settings.device,
                                  lambda wait, rounds: refresh_credential(inbox, worker, wait, rounds),
                                  inbox.pending, inbox.mark_reported)
    try:
        if not await proxy.ensure():
            raise SystemExit("mitmdump 未就绪，采集端退出；请检查 collector.log")
        log.info("[collector] 本地就绪：mitm %s:%d，凭证接收 127.0.0.1:%d",
                 settings.mitm_host, settings.mitm_port, settings.inbox_port)
        await connection.run()
    finally:
        log.info("[collector] 正在停止：关闭凭证接收与 mitmdump")
        inbox.stop()
        proxy.stop()


def main() -> None:
    parser = argparse.ArgumentParser(prog="python -m collector.app",
                                     description="场馆预约助手采集端（仅 Windows）")
    parser.add_argument("--data-dir", default="",
                        help="数据目录，存放 collector.toml 与日志（默认当前目录）")
    args = parser.parse_args()
    folder = data_dir(Path(args.data_dir) if args.data_dir else None)
    setup_logging(folder)
    if sys.platform != "win32":
        log.error("[collector] 采集端只在 Windows 运行：窗口刷新依赖 pywin32/pywinauto")
        raise SystemExit(2)
    config_file = folder / CONFIG_NAME
    if not config_file.is_file():
        parser.error(f"{config_file} 不存在：请先复制 collector.example.toml 并填写")
    settings = Settings.from_file(config_file)
    try:
        asyncio.run(run(settings))
    except KeyboardInterrupt:
        log.info("[collector] 收到中断，退出")


if __name__ == "__main__":
    main()
