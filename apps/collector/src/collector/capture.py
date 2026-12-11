"""采集端的捕获模块：托管 mitmdump 子进程，并接收它投递的凭证。

    对外只有 start 与 stop。内部负责：本地 HTTP 接收端（127.0.0.1:8765）、mitmdump
    进程及其输出转发、启动是否成功的判定，以及启动中途失败时释放已经创建的资源。

    本模块不保存凭证、不判断初始化状态、不管理刷新任务：投递体在这里校验并转换成
    两种采集事件（完整 Credential 或 TokenUpdate），然后交给 Collector.accept。
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import subprocess
import sys
import threading
from collections.abc import Awaitable, Callable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from time import monotonic

from protocol.messages import CredentialUpdate, ReservationSite, parse_credential_update

from collector.settings import INBOX_PATH, INBOX_TIMEOUT, MITM_READY

log = logging.getLogger("collector")

ADDON = Path(__file__).with_name("mitm_addon.py")
MITM_STARTUP_TIMEOUT = 32.0
MITM_SHUTDOWN_GRACE = 3.0


class Capture:
    """mitmdump 子进程与本地投递通道的完整生命周期。"""

    def __init__(self, settings, *, mitm: bool,
                 on_update: Callable[[CredentialUpdate], Awaitable[None]]) -> None:
        self.settings = settings
        self.mitm = mitm
        self.on_update = on_update
        self.loop: asyncio.AbstractEventLoop | None = None
        self.process: subprocess.Popen | None = None
        self.http_server: ThreadingHTTPServer | None = None
        self.http_thread: threading.Thread | None = None

    async def start(self) -> None:
        self.loop = asyncio.get_running_loop()
        try:
            self.start_http_receiver()
            if self.mitm:
                await self.start_mitmdump()
            else:
                log.warning("[capture] --no-mitm：未启动 mitmdump，不会捕获 Token")
        except BaseException:
            # 启动中途失败：已经创建的资源全部释放后再把原因交给上层。
            await self.stop()
            raise

    async def stop(self) -> None:
        self.stop_mitmdump()
        await self.stop_http_receiver()

    # ── 本地 HTTP 接收 ─────────────────────────────────────
    def start_http_receiver(self) -> None:
        """在守护线程里监听回环端口；每个 POST 交回事件循环处理。"""
        host, port = self.settings.inbox_host, self.settings.inbox_port
        try:
            server = _Receiver((host, port), _Handler)
        except OSError as exc:
            raise RuntimeError(f"凭证接收端无法监听 {host}:{port}：{exc}") from None
        server.receive = self.receive
        thread = threading.Thread(target=server.serve_forever, args=(0.1,),
                                  name="credential-inbox", daemon=True)
        thread.start()
        self.http_server = server
        self.http_thread = thread
        log.info("[capture] 凭证接收已就绪：http://%s:%d%s", host, port, INBOX_PATH)

    async def stop_http_receiver(self) -> None:
        server, thread = self.http_server, self.http_thread
        self.http_server = self.http_thread = None
        if server is None or thread is None:
            return
        # shutdown() 会等到 serve_forever 的下一个 poll 周期才返回：放到线程里执行，
        # 避免阻塞正在等待投递的事件循环。
        await asyncio.to_thread(server.shutdown)
        server.server_close()
        await asyncio.to_thread(thread.join, 2.0)

    def receive(self, body: bytes) -> None:
        """HTTP 线程调用：把投递交给事件循环，并等待 Collector 处理完成。"""
        update = parse_credential_update(json.loads(body))
        loop = self.loop
        if loop is None:
            raise RuntimeError("采集端尚未启动事件循环")
        future = asyncio.run_coroutine_threadsafe(self.on_update(update), loop)
        future.result(timeout=INBOX_TIMEOUT)

    # ── mitmdump 子进程 ────────────────────────────────────
    async def start_mitmdump(self) -> None:
        """等待 mitmproxy 完成 Local Capture 初始化。"""
        ready = threading.Event()
        try:
            process = self.process = _spawn()
        except OSError as exc:
            raise RuntimeError(f"mitmdump 启动失败：{exc}") from None
        threading.Thread(target=_forward, args=(process.stdout, ready),
                         name="mitm-log", daemon=True).start()

        deadline = monotonic() + MITM_STARTUP_TIMEOUT
        while True:
            code = process.poll()
            if code is not None:
                raise RuntimeError(f"mitmdump 提前退出（code={code}）；详见 collector.log")
            if ready.is_set():
                log.info("[mitm] Local Capture 已就绪")
                return
            if monotonic() >= deadline:
                raise RuntimeError("mitmdump 等待就绪超时，请检查 Windows 管理员授权与 collector.log")
            await asyncio.sleep(0.2)

    def stop_mitmdump(self) -> None:
        process, self.process = self.process, None
        if process is None or process.poll() is not None:
            return
        process.terminate()
        try:
            process.wait(timeout=MITM_SHUTDOWN_GRACE)
        except subprocess.TimeoutExpired:
            log.warning("[mitm] mitmdump 退出超时，强制结束子进程")
            process.kill()


def _spawn() -> subprocess.Popen:
    """按当前解释器所在目录找到 mitmdump，并以标准 -s 方式加载 mitm_addon。"""
    exe = Path(sys.executable).with_name("mitmdump.exe")
    if not exe.is_file():
        raise OSError(f"未找到 {exe}；请重新安装采集端依赖")
    command = [
        str(exe),
        "--mode", "local:WXWorkWeb.exe",
        "--allow-hosts", rf"^{re.escape(ReservationSite.host)}:443$",
        "--set", "flow_detail=0",
        "--set", "termlog_verbosity=warn",
        "-s", str(ADDON),
    ]
    return subprocess.Popen(
        command, cwd=str(ADDON.parent), stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, bufsize=0,
        creationflags=subprocess.CREATE_NO_WINDOW)


def _forward(pipe, ready: threading.Event) -> None:
    """消费插件的就绪信号，转发 mitmdump 告警和错误。"""
    try:
        for raw in iter(pipe.readline, b""):
            text = raw.decode("utf-8", errors="replace").strip()
            if text == MITM_READY:
                ready.set()
            elif text:
                log.warning("[mitm] %s", text)
    except (OSError, ValueError) as read_failed:
        log.warning("[mitm] 读取输出失败: %s", read_failed)
    finally:
        pipe.close()


class _Receiver(ThreadingHTTPServer):
    # 端口被占用时直接报错，不要悄悄复用别的进程的接收端。
    allow_reuse_address = False
    daemon_threads = True
    receive: Callable[[bytes], None]


class _Handler(BaseHTTPRequestHandler):
    def do_POST(self) -> None:  # noqa: N802
        # 凭证只接受本机插件的投递：监听端口之外的来源与路径一律拒绝。
        if self.path != INBOX_PATH:
            log.warning("[capture] 拒绝凭证投递：路径 %s", self.path)
            self.send_response(404)
            self.end_headers()
            return
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length) if length else b"{}"
        status = 204
        try:
            self.server.receive(body)
        except ValueError as invalid:
            log.warning("[capture] 投递数据无效：%s", invalid)
            status = 400
        except (RuntimeError, TimeoutError) as failed:
            log.warning("[capture] 投递未被接受：%s", failed)
            status = 400
        self.send_response(status)
        self.end_headers()

    def log_message(self, format: str, *args) -> None:
        pass
