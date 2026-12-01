"""采集端的捕获模块：托管 mitmdump 子进程，并接收它投递的凭证。

    对外只有 start 与 stop。内部负责：本地 HTTP 接收端（127.0.0.1:8765）、mitmdump
    进程及其输出转发、启动是否成功的判定，以及启动中途失败时释放已经创建的资源。

    本模块不保存凭证、不判断初始化状态、不管理刷新任务：投递体在这里校验并转换成
    两种凭证更新（完整 Credential 或 TokenUpdate），然后交给 Collector.accept。
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import socket
import subprocess
import sys
import threading
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from time import monotonic

from protocol.messages import Credential

from collector.settings import INBOX_PATH, INBOX_TIMEOUT

log = logging.getLogger("collector")

ADDON = Path(__file__).with_name("mitm_addon.py")
LOOPBACK = "127.0.0.1"
KIND_CREDENTIAL = "credential"
KIND_TOKEN = "token"
MITM_STARTUP_TIMEOUT = 12.0
MITM_SHUTDOWN_GRACE = 3.0
# mitmdump 自身启停与健康检查的最大开销；mitmdump 的启动判定另由 MITM_STARTUP_TIMEOUT 限定。
MITM_OVERHEAD_SEC = 20.0


@dataclass(frozen=True)
class TokenUpdate:
    """平台重新签发 Token：只更新 token 与签发时间，用户资料由 Collector 沿用。"""

    token: str
    issued_at: str


CredentialUpdate = Credential | TokenUpdate


def parse_update(body: bytes) -> CredentialUpdate:
    """投递体 → 凭证更新。投递体来自另一个进程，在投递边界集中校验。"""
    payload = json.loads(body)
    if not isinstance(payload, dict):
        raise ValueError("投递内容不是 JSON 对象")
    kind = payload.get("kind")
    if kind == KIND_CREDENTIAL:
        return Credential.from_dict(payload)
    token = payload.get("token")
    issued_at = payload.get("issued_at")
    if kind != KIND_TOKEN or not isinstance(token, str) or not token \
            or not isinstance(issued_at, str):
        raise ValueError(f"未知投递类型或字段无效：kind={kind!r}")
    return TokenUpdate(token, issued_at)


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
        try:
            server = _Receiver((LOOPBACK, self.settings.inbox_port), _Handler)
        except OSError as exc:
            raise RuntimeError(
                f"凭证接收端无法监听 {LOOPBACK}:{self.settings.inbox_port}：{exc}") from None
        server.receive = self.receive
        thread = threading.Thread(target=server.serve_forever, args=(0.1,),
                                  name="credential-inbox", daemon=True)
        thread.start()
        self.http_server = server
        self.http_thread = thread
        log.info("[capture] 凭证接收已就绪：http://%s:%d%s", LOOPBACK,
                 self.settings.inbox_port, INBOX_PATH)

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
        log.info("[capture] 凭证接收已停止")

    def receive(self, body: bytes) -> None:
        """HTTP 线程调用：把投递交给事件循环，并等待 Collector 处理完成。"""
        update = parse_update(body)
        loop = self.loop
        if loop is None:
            raise RuntimeError("采集端尚未启动事件循环")
        future = asyncio.run_coroutine_threadsafe(self.on_update(update), loop)
        future.result(timeout=INBOX_TIMEOUT)

    # ── mitmdump 子进程 ────────────────────────────────────
    async def start_mitmdump(self) -> None:
        """拉起 mitmdump 并等到它开始监听；失败时抛 RuntimeError。"""
        host, port = self.settings.mitm_host, self.settings.mitm_port
        if _listening(host, port):
            raise RuntimeError(f"端口 {host}:{port} 已被占用；请先停止旧进程再启动采集端")

        log.info("[mitm] 正在拉起 mitmdump（%s:%d，无窗口）…", host, port)
        try:
            self.process = _spawn(self.settings)
        except OSError as exc:
            raise RuntimeError(f"mitmdump 启动失败：{exc}") from None
        threading.Thread(target=_forward, args=(self.process.stdout,),
                         name="mitm-log", daemon=True).start()

        # 启动预算要覆盖 mitmdump 自身的启停开销，否则采集中途失败会在关闭时被打断。
        started = monotonic()
        deadline = started + MITM_STARTUP_TIMEOUT + MITM_OVERHEAD_SEC
        while monotonic() < deadline:
            code = self.process.poll()
            if code is not None:
                raise RuntimeError(f"mitmdump 提前退出（code={code}）；详见 collector.log")
            if _listening(host, port):
                log.info("[mitm] mitmproxy 已就绪：%s:%d", host, port)
                return
            await asyncio.sleep(0.2)
        raise RuntimeError(
            f"mitmdump {monotonic() - started:.0f}s 内未监听 {host}:{port}")

    def stop_mitmdump(self) -> None:
        process, self.process = self.process, None
        if process is None or process.poll() is not None:
            return
        log.info("[mitm] 关闭 mitmdump")
        process.terminate()
        try:
            process.wait(timeout=MITM_SHUTDOWN_GRACE)
        except subprocess.TimeoutExpired:
            process.kill()


def _listening(host: str, port: int) -> bool:
    try:
        with socket.create_connection((host, port), timeout=0.2):
            return True
    except OSError:
        return False


def _spawn(settings) -> subprocess.Popen:
    """按当前解释器所在目录找到 mitmdump，加载 mitm_addon 并指定投递端口。

        mitmdump 只把它加载的脚本当作模块导入，工具函数不进入 mitmproxy 的插件机制；
        addon 入口是显式声明的，按原文件路径加载。
    """
    exe = Path(sys.executable).with_name("mitmdump.exe")
    if not exe.is_file():
        raise OSError(f"未找到 {exe}；请重新安装采集端依赖")
    command = [str(exe), "--listen-host", settings.mitm_host,
               "--listen-port", str(settings.mitm_port), "-s", str(ADDON),
               "--set", f"scripts={ADDON}"]
    log.info("[mitm] 启动命令: %s", " ".join(command))
    return subprocess.Popen(
        command, cwd=str(ADDON.parent), stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, bufsize=0,
        env=os.environ,
        creationflags=subprocess.CREATE_NO_WINDOW)


def _forward(pipe) -> None:
    """转发 mitmdump 的标准输出：插件状态（[TOKEN]）、监听状态、告警与错误。

        子进程的输出与日志都走这根管道；凭证与用户资料不进入日志，而是由插件
        投递到本地接收端，因此这里只按行过滤状态与问题信息。
    """
    try:
        for raw in iter(pipe.readline, b""):
            text = raw.decode("utf-8", errors="replace").rstrip()
            if (
                "[TOKEN]" in text
                or "listening at" in text
                or "Error" in text
                or "WARNING" in text
            ):
                log.info("[mitm] %s", text)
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
        if self.path != INBOX_PATH or self.client_address[0] != LOOPBACK:
            log.warning("[capture] 拒绝凭证投递：来源 %s，路径 %s",
                        self.client_address[0], self.path)
            self.send_response(404 if self.client_address[0] == LOOPBACK else 403)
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
