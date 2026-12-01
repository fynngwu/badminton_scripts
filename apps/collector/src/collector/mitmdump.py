"""采集端托管的 mitmdump 进程。

    采集端自己负责子进程、端口与日志转发；主服务不感知 mitmproxy 的存在。
"""
from __future__ import annotations

import asyncio
import logging
import os
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path


log = logging.getLogger("collector")
ADDON = Path(__file__).with_name("mitm_addon.py")


class MitmProxy:
    def __init__(self, host: str, port: int, inbox_port: int, startup_timeout: float = 12.0,
                 shutdown_grace: float = 3.0, upstream: str = "") -> None:
        self.host = host
        self.port = port
        self.inbox_port = inbox_port
        self.startup_timeout = startup_timeout
        self.shutdown_grace = shutdown_grace
        self.upstream = upstream
        self._proc: subprocess.Popen | None = None
        self._lock = asyncio.Lock()

    def listening(self) -> bool:
        try:
            with socket.create_connection((self.host, self.port), timeout=0.2):
                return True
        except OSError:
            return False

    async def ensure(self) -> bool:
        async with self._lock:
            if self._proc is not None and self._proc.poll() is not None:
                log.warning("[mitm] 之前启动的 mitmdump 已退出 (code=%s)", self._proc.returncode)
                self._proc = None
            if self.listening():
                if self._proc is not None:
                    log.info("[mitm] mitmproxy 已就绪：%s:%d", self.host, self.port)
                    return True
                log.error("[mitm] 端口 %s:%d 已被占用；请先停止旧进程再启动", self.host, self.port)
                return False
            if self._proc is None:
                log.info("[mitm] 正在拉起 mitmdump（%s:%d，无窗口）…", self.host, self.port)
                self._proc = self._spawn()
                if self._proc is None:
                    return False
            deadline = time.monotonic() + self.startup_timeout
            while time.monotonic() < deadline:
                if self._proc.poll() is not None:
                    log.error("[mitm] mitmdump 提前退出 (code=%s)", self._proc.returncode)
                    self._proc = None
                    return False
                if self.listening():
                    log.info("[mitm] mitmproxy 已就绪：%s:%d", self.host, self.port)
                    return True
                await asyncio.sleep(0.2)
            log.error("[mitm] %.0fs 内未监听 %d，放弃", self.startup_timeout, self.port)
            return False

    def stop(self) -> None:
        proc = self._proc
        self._proc = None
        if proc is None or proc.poll() is not None:
            return
        log.info("[mitm] 关闭 mitmdump")
        proc.terminate()
        try:
            proc.wait(timeout=self.shutdown_grace)
        except subprocess.TimeoutExpired:
            proc.kill()

    def _command(self) -> list[str] | None:
        exe = Path(sys.executable).with_name("mitmdump.exe" if sys.platform == "win32" else "mitmdump")
        if not exe.is_file():
            log.error("[mitm] 未找到 %s；请重新安装采集端依赖", exe)
            return None
        args = ["--listen-host", self.host, "--listen-port", str(self.port), "-s", str(ADDON)]
        if self.upstream:
            args += ["--mode", f"upstream:{self.upstream}"]
        return [str(exe), *args]

    def _spawn(self) -> subprocess.Popen | None:
        cmd = self._command()
        if cmd is None:
            return None
        log.info("[mitm] 启动命令: %s", " ".join(cmd))
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if sys.platform == "win32" else 0
        try:
            proc = subprocess.Popen(
                cmd, cwd=str(ADDON.parent), stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                env={**os.environ, "COLLECTOR_INBOX": f"http://127.0.0.1:{self.inbox_port}/credential"},
                creationflags=flags, bufsize=0)
        except OSError as exc:
            log.error("[mitm] 启动失败: %s", exc)
            return None
        threading.Thread(target=self._forward, args=(proc.stdout,), daemon=True).start()
        return proc

    @staticmethod
    def _forward(pipe) -> None:
        try:
            for raw in iter(pipe.readline, b""):
                text = raw.decode("utf-8", errors="replace").rstrip()
                if "[TOKEN]" in text or "listening at" in text or "Error" in text or "WARNING" in text:
                    log.info("[mitm] %s", text)
        except OSError as read_failed:
            log.warning("[mitm] 读取输出失败: %s", read_failed)
        finally:
            pipe.close()
