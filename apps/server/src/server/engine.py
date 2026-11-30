"""Runtime, configuration reload, token/mitm lifecycle and task orchestration."""
from __future__ import annotations

import asyncio
import json
import logging
import os
import random
import subprocess
import sys
import threading
import time
from collections import deque
from dataclasses import asdict, dataclass
from datetime import datetime
from logging.handlers import TimedRotatingFileHandler
from pathlib import Path
from server.structures import config
from server.automation import Automation
from server.booking import Booking
from server.utils.http import (
    close_cffi_session, fetch_token_via_window, get_vid_once,
)
from server.structures.state import Runtime
from server.tasks.scheduler import TaskName, TaskRegistry, job_key
from server.utils.timefmt import hm_minutes


log = logging.getLogger("court")
ROOT = config.ROOT
MITM_HOST = "127.0.0.1"
MITM_PORT = 8080
MITM_UPSTREAM = os.environ.get("MITM_UPSTREAM", "")
RESERVATION_HOST = "reservation.sustech.edu.cn"


@dataclass
class Tuning:
    probe_backoff: float = 1.0
    probe_max_tries: int = 6
    token_refresh_lead_sec: int = 120
    token_refresh_wait_sec: float = 5.0

    leak_interval: float = 10.0
    leak_pause_start: str = "19:55"
    leak_pause_end: str = "20:05"

    vid_timeout: float = 2.0
    vid_max_age: float = 7.9
    vid_pool_size: int = 7
    vid_pool_stagger: float = 1.3
    vid_pool_interval_min: float = 9.0
    vid_pool_interval_max: float = 11.0
    vid_pool_lead_sec: int = 30

    mitm_startup_timeout: float = 12.0
    mitm_shutdown_grace: float = 3.0


TOKEN_ROUNDS = 3

_log_buf: deque = deque(maxlen=800)
_log_seq = 0
_log_lock = threading.Lock()


class _BufHandler(logging.Handler):
    def emit(self, record):
        global _log_seq
        with _log_lock:
            _log_seq += 1
            _log_buf.append({
                "seq": _log_seq,
                "ts": datetime.now().strftime("%H:%M:%S.%f")[:-3],
                "level": record.levelname,
                "msg": record.getMessage(),
            })


def setup_logging():
    if log.handlers:
        return
    log.setLevel(logging.DEBUG)
    display = _BufHandler()
    display.setLevel(logging.INFO)
    log.addHandler(display)
    console = logging.StreamHandler()
    console.setLevel(logging.INFO)
    log.addHandler(console)
    folder = ROOT / "logs"
    folder.mkdir(exist_ok=True)
    archive = TimedRotatingFileHandler(
        folder / "debug.log", when="midnight", backupCount=7, encoding="utf-8")
    archive.suffix = "%Y-%m-%d"
    archive.setLevel(logging.DEBUG)
    archive.setFormatter(logging.Formatter(
        "[%(asctime)s] [%(levelname)s] %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S"))
    log.addHandler(archive)


def get_logs(since: int = 0):
    with _log_lock:
        return [entry for entry in _log_buf if entry["seq"] > since]


class VidPool:
    IMPERSONATE_ROTATION = (
        "chrome", "safari17_0", "firefox133", "edge101",
        "safari15_5", "chrome124", "chrome152",
    )

    def __init__(self, runtime: Runtime, tuning: Tuning):
        self.runtime = runtime
        self.tuning = tuning
        self.queue: asyncio.Queue = asyncio.Queue(maxsize=6)
        self.stats: deque = deque(maxlen=30)
        self._solve_sem = asyncio.Semaphore(3)

    @property
    def running(self) -> bool:
        return self.runtime.jobs.running(TaskName.VID)

    def count(self) -> int:
        return self.queue.qsize()

    def state(self) -> dict:
        return {"running": self.running, "count": self.count(),
                "stats": list(self.stats)[-8:]}

    async def start(self) -> dict:
        if self.running:
            return {"ok": True, "started": False, "count": self.count()}
        size = max(1, int(self.tuning.vid_pool_size))
        stagger = max(0.0, float(self.tuning.vid_pool_stagger))
        interval_min = max(0.0, float(self.tuning.vid_pool_interval_min))
        interval_max = max(interval_min, float(self.tuning.vid_pool_interval_max))
        while not self.queue.empty():
            try:
                self.queue.get_nowait()
            except asyncio.QueueEmpty:
                break
        self.runtime.jobs.start(
            TaskName.VID, self._run(size, stagger, interval_min, interval_max))
        log.info(
            "VID 池启动: %d workers / 错峰 %.2fs / 间隔 %.1f-%.1fs / 有效期 %.1fs / 队列上限 %d",
            size, stagger, interval_min, interval_max,
            self.tuning.vid_max_age, self.queue.maxsize)
        return {"ok": True, "started": True, "count": self.count()}

    async def stop(self):
        await self.runtime.jobs.stop(TaskName.VID)
        log.info("VID 池已停止")

    async def _run(self, size, stagger, interval_min, interval_max):
        tasks = [
            asyncio.create_task(
                self._worker(i + 1, i * stagger, interval_min, interval_max),
                name=f"vid-worker-{i + 1}")
            for i in range(size)
        ]
        try:
            await asyncio.gather(*tasks)
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    async def _worker(self, tid: int, initial_delay: float,
                      interval_min: float, interval_max: float):
        impersonate = self.IMPERSONATE_ROTATION[
            (tid - 1) % len(self.IMPERSONATE_ROTATION)]
        if initial_delay > 0:
            await asyncio.sleep(initial_delay)
        attempt = 0
        while True:
            attempt += 1
            try:
                vid, timing = await get_vid_once(
                    timeout=self.tuning.vid_timeout, impersonate=impersonate)
                self.stats.append({
                    "ok": True, "tid": tid, "imp": impersonate,
                    "attempt": attempt, "ts": datetime.now().strftime("%H:%M:%S"),
                    **timing,
                })
                self._put(vid)
                if attempt > 1:
                    log.info("VID-OK [T%d/%s] 第 %d 次成功",
                             tid, impersonate, attempt)
                attempt = 0
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.stats.append({
                    "ok": False, "tid": tid, "imp": impersonate,
                    "attempt": attempt, "error": str(exc)[:200],
                    "ts": datetime.now().strftime("%H:%M:%S"),
                })
                log.warning("VID-RETRY [T%d/%s] 第 %d 次失败: %s",
                            tid, impersonate, attempt, str(exc)[:80])
            await asyncio.sleep(random.uniform(interval_min, interval_max))

    def _put(self, vid: str):
        item = (time.monotonic(), vid)
        try:
            self.queue.put_nowait(item)
        except asyncio.QueueFull:
            try:
                self.queue.get_nowait()
            except asyncio.QueueEmpty:
                pass
            try:
                self.queue.put_nowait(item)
            except asyncio.QueueFull:
                pass

    async def take(self, timeout: float = 5.0,
                   max_age: float | None = None) -> str | None:
        limit = self.tuning.vid_max_age if max_age is None else max_age
        deadline = time.monotonic() + timeout
        while True:
            remain = deadline - time.monotonic()
            if remain <= 0:
                return None
            try:
                timestamp, vid = await asyncio.wait_for(
                    self.queue.get(), timeout=remain)
            except asyncio.TimeoutError:
                return None
            age = time.monotonic() - timestamp
            if age <= limit:
                return vid
            log.warning("VID 过期丢弃 (存活 %.1fs > %.1fs)", age, limit)

    async def acquire(self) -> str:
        vid = await self.take(timeout=1.5) if self.running else None
        if vid:
            return vid
        if self.running:
            log.info("VID 池暂无货，现解一个…")
        async with self._solve_sem:
            vid, _ = await get_vid_once(
                timeout=self.tuning.vid_timeout, impersonate="chrome124")
        return vid


class Engine:
    def __init__(self):
        self.runtime = Runtime()
        self.tuning = Tuning()
        self.config_mtime = 0
        self.config_error = ""
        self.vids = VidPool(self.runtime, self.tuning)
        self.booking = Booking(
            self.runtime, self.vids, self.tuning, self.fetch_token)
        self.automation = Automation(
            self.runtime, self.booking, self.tuning, self.fetch_token,
            self.vids.start, self.vids.stop)
        self._mitm_proc: subprocess.Popen | None = None
        self._mitm_lock: asyncio.Lock | None = None
        self._token_fetch_lock = asyncio.Lock()
        self.reload_config(force=True)

        self.tasks = TaskRegistry()
        self.tasks.add_venue(TaskName.AUTO, self.automation.start_auto, self.automation.stop_auto)
        self.tasks.add_venue(TaskName.LEAK, self.automation.start_leak, self.automation.stop_leak)
        self.tasks.add_venue(TaskName.REFRESH, self.booking.start_refresh, self.booking.stop_refresh)
        self.tasks.add_global(TaskName.VID, self.vids.start, self.vids.stop)

    # ── configuration ──────────────────────────────────────
    def reload_config(self, force: bool = False) -> bool:
        try:
            mtime = config.CONFIG_PATH.stat().st_mtime
        except FileNotFoundError:
            return False
        if not force and mtime == self.config_mtime:
            return False
        try:
            text = config.read_config_dict_text()
            data = config.tomllib.loads(text)
            parsed = config.parse_config(data)
        except Exception as exc:
            self.config_error = f"config.toml 读取/解析失败: {exc}"
            log.warning("config.toml 读取/解析失败: %s", exc)
            return False
        self.runtime.config = parsed
        self.runtime.token = str(
            (data.get("order") or {}).get("token", "") or "")
        self.config_mtime = mtime
        self.config_error = ""
        return True

    def public_config(self) -> dict:
        venues = {}
        for key, gym in self.runtime.config.venues.items():
            venues[key] = {
                "category": key, "id": gym.id, "name": gym.name, "icon": gym.icon,
                "offset_days": gym.offset_days,
                "target_date": self.runtime.target_date(key),
                "supports_leak": gym.supports_leak,
                "courts": {court.no: court.name for court in gym.courts},
                "auto": asdict(gym.auto),
                "rules": self.runtime.rules(key).to_dict(),
                "rules_known": self.runtime.state(key).rules is not None,
            }
        return {
            "order": {"token_set": bool(self.runtime.token)},
            "venues": venues,
            "venue_order": [key for key in ("badminton", "tennis") if key in venues]
                           + [key for key in venues if key not in ("badminton", "tennis")],
            "default_venue": self.runtime.config.primary,
            "error": self.config_error,
        }

    def job_states(self):
        return {"venues": {key: self.venue_jobs(key)
                           for key in self.runtime.config.venues},
                "vid": self.vids.state()}

    def venue_jobs(self, venue: str) -> dict:
        jobs = {"auto": self.automation.auto_state(venue),
                "refresh": self.booking.refresh_state(venue)}
        if self.runtime.gym(venue).supports_leak:
            jobs["leak"] = self.automation.leak_state(venue)
        return jobs

    def snapshot(self):
        return {
            "config": self.public_config(),
            "jobs": self.job_states(),
            "courts": list(self.runtime.schedules.values()),
            "logs": get_logs(),
            "leak_found": {key: state.leak_found
                           for key, state in self.runtime.states.items()
                           if state.leak_found},
            "orders": self.booking.orders_state(),
            "order": self.booking.order_state(),
        }

    def update_offset_days(self, venue: str, offset: int) -> None:
        offset = max(0, min(2, int(offset)))
        config.write_config(config.ConfigWrite(f"venues.{venue}", "offset_days", offset))

    def update_token(self, token: str) -> None:
        token = token.strip()
        if token:
            config.write_string("order", "token", token)

    @staticmethod
    def _check_hms(text: str) -> bool:
        try:
            datetime.strptime(text, "%H:%M:%S.%f" if "." in text else "%H:%M:%S")
            return True
        except ValueError:
            return False

    async def update_auto_config(self, venue: str, slot_start: str, slot_end: str,
                                 save_order_at: str,
                                 court_no: str | None = None,
                                 daily_restart: bool | None = None) -> None:
        gym = self.runtime.gym(venue)
        if not self._check_hms(save_order_at.strip()):
            raise ValueError("触发时刻格式应为 HH:MM:SS")
        if court_no and court_no not in {court.no for court in gym.courts}:
            raise ValueError(f"[{gym.name}] 非法场地号 {court_no!r}，请选择一个已配置的场地")
        start, end = hm_minutes(slot_start.strip()), hm_minutes(slot_end.strip())
        if start is None or end is None or start >= end:
            raise ValueError("预约时段无效：结束时间必须晚于开始时间")
        section = f"venues.{venue}.auto"
        writes = [
            config.ConfigWrite(section, "slot_start", slot_start.strip()),
            config.ConfigWrite(section, "slot_end", slot_end.strip()),
            config.ConfigWrite(section, "save_order_at", save_order_at.strip()),
        ]
        if court_no is not None:
            writes.append(config.ConfigWrite(section, "court_no", court_no))
        if daily_restart is not None:
            writes.append(config.ConfigWrite(section, "daily_restart", daily_restart))
        config.write_config(*writes)

    async def apply_config_change(self):
        self.reload_config(force=True)
        await self.runtime.bus.publish("config.updated", self.public_config())

    # ── lifecycle ──────────────────────────────────────────
    async def start(self):
        log.info("[系统] 服务已启动")
        self.runtime.jobs.start(TaskName.BOOT, self._boot_mitm())
        self.runtime.jobs.start(TaskName.WATCH, self._watch_config())
        self.runtime.jobs.start(TaskName.STATE, self._publish_state_changes())

    async def stop(self):
        await self.runtime.jobs.stop(TaskName.WATCH)
        for venue in list(self.runtime.config.venues):
            await self.automation.stop_auto(venue)
        await self.runtime.jobs.stop_all()
        await self.vids.stop()
        await close_cffi_session()
        self._kill_mitm()

    async def _watch_config(self, poll: float = 1.0):
        log.info("配置监听已启动: %s", config.CONFIG_PATH)
        last_today = datetime.now().date()
        while True:
            try:
                changed = self.reload_config()
                today = datetime.now().date()
                day_changed = today != last_today
                if day_changed:
                    log.info(
                        "[系统] 本地日期跨天: %s → %s | %s", last_today, today,
                        " / ".join(
                            f"{self.runtime.gym(key).name} {self.runtime.target_date(key)}"
                            for key in self.runtime.config.venues))
                if changed or day_changed:
                    await self.runtime.bus.publish(
                        "config.updated", self.public_config())
                if day_changed:
                    await self._daily_restart()
                last_today = today
            except Exception as exc:
                log.warning("配置/日期监听异常: %s", exc)
            await asyncio.sleep(poll)

    async def _daily_restart(self):
        for venue, gym in self.runtime.config.venues.items():
            if not gym.auto.daily_restart:
                log.info("[系统] %s 跨天自动启动已关闭", gym.label)
                continue
            if self.runtime.jobs.running(job_key(venue, TaskName.AUTO)):
                log.info("[系统] %s 自动模式仍在运行，跨天不重复启动", gym.label)
                continue
            log.info("[系统] %s 日期已更新，自动启动新一天的全自动模式", gym.label)
            result = await self.automation.start_auto(venue)
            if not result.get("ok"):
                log.warning("[系统] %s 每日全自动启动失败: %s",
                            gym.label, result.get("msg", ""))

    async def _publish_state_changes(self):
        previous = None
        last_log = 0
        while True:
            jobs = self.job_states()
            current = json.dumps(jobs, sort_keys=True, ensure_ascii=False)
            if current != previous:
                previous = current
                await self.runtime.bus.publish("jobs", jobs)
            for entry in get_logs(last_log):
                last_log = entry["seq"]
                await self.runtime.bus.publish("log", entry)
            await asyncio.sleep(1)

    # ── mitm lifecycle ─────────────────────────────────────
    def _mitm_lock_get(self) -> asyncio.Lock:
        if self._mitm_lock is None:
            self._mitm_lock = asyncio.Lock()
        return self._mitm_lock

    async def _ensure_mitm(self) -> bool:
        async with self._mitm_lock_get():
            if self._mitm_proc is not None and self._mitm_proc.poll() is not None:
                log.warning("[mitm] 之前启动的 mitmdump 已退出 (code=%s)",
                            self._mitm_proc.returncode)
                self._mitm_proc = None
            if _port_listening():
                if self._mitm_proc is not None:
                    log.info("[mitm] ✅ mitmproxy 已就绪：%s:%d",
                             MITM_HOST, MITM_PORT)
                    return True
                log.error("[mitm] 端口 %s:%d 已被占用；请先停止旧进程再启动",
                          MITM_HOST, MITM_PORT)
                return False
            if self._mitm_proc is None:
                log.info("[mitm] 正在拉起 mitmdump（%s:%d，无窗口）…",
                         MITM_HOST, MITM_PORT)
                self._mitm_proc = await asyncio.to_thread(spawn_mitmdump)
                if self._mitm_proc is None:
                    return False
            deadline = time.monotonic() + self.tuning.mitm_startup_timeout
            while time.monotonic() < deadline:
                if self._mitm_proc.poll() is not None:
                    log.error("[mitm] mitmdump 提前退出 (code=%s)",
                              self._mitm_proc.returncode)
                    self._mitm_proc = None
                    return False
                if _port_listening():
                    log.info("[mitm] ✅ mitmproxy 已就绪：%s:%d",
                             MITM_HOST, MITM_PORT)
                    return True
                await asyncio.sleep(0.2)
            log.error("[mitm] %.0fs 内未监听 %d，放弃",
                      self.tuning.mitm_startup_timeout, MITM_PORT)
            return False

    def _kill_mitm(self):
        proc = self._mitm_proc
        self._mitm_proc = None
        if proc is None or proc.poll() is not None:
            return
        log.info("[mitm] 关闭 mitmdump")
        proc.terminate()
        try:
            proc.wait(timeout=self.tuning.mitm_shutdown_grace)
        except subprocess.TimeoutExpired:
            proc.kill()

    async def _boot_mitm(self):
        try:
            if not await self._ensure_mitm():
                log.warning("⚠ mitmdump 未能就绪；点击「自动获取 Token」时会重试")
        except Exception as exc:
            log.warning("mitmdump 预启动异常: %s", exc)

    def mitm_state(self) -> dict:
        proc = self._mitm_proc
        return {
            "host": MITM_HOST, "port": MITM_PORT,
            "port_listening": _port_listening(),
            "proc_alive": proc is not None and proc.poll() is None,
            "upstream": MITM_UPSTREAM or None,
        }

    # ── token ───────────────────────────────────────────────
    async def fetch_token(self) -> dict:
        self.reload_config(force=True)
        old = self.runtime.token
        async with self._token_fetch_lock:
            token = self.runtime.token
            if token and token != old:
                return {"ok": True, "msg": "Token 已更新",
                        "token_preview": token[:8] + "...", "attempts": 0}
            if not await self._ensure_mitm():
                return {"ok": False, "msg": "mitmdump 未就绪，请查看日志"}
            wait = max(0.5, float(self.tuning.token_refresh_wait_sec))
            try:
                token, rounds = await fetch_token_via_window(
                    wait=wait, rounds=TOKEN_ROUNDS)
            except RuntimeError as exc:
                self.reload_config(force=True)
                state = self.mitm_state()
                log.warning(
                    "Token 获取失败: %s；mitm 端口监听=%s，进程存活=%s；"
                    "请结合 [mitm]/[TOKEN] 日志确认刷新流量是否经过代理",
                    exc, state["port_listening"], state["proc_alive"])
                return {"ok": False, "msg": str(exc)}
            self.reload_config(force=True)
            await self.runtime.bus.publish(
                "config.updated", self.public_config())
            return {"ok": True, "msg": f"Token 已更新（第 {rounds} 轮）",
                    "token_preview": token[:8] + "...", "attempts": rounds}


# ── mitm process helpers ──────────────────────────────────
def _port_listening() -> bool:
    import socket
    try:
        with socket.create_connection((MITM_HOST, MITM_PORT), timeout=0.2):
            return True
    except OSError:
        return False


def _mitm_cmd() -> list[str] | None:
    exe = Path(sys.executable).with_name(
        "mitmdump.exe" if sys.platform == "win32" else "mitmdump")
    if not exe.is_file():
        log.error("[mitm] 未找到 %s；请重新安装 requirements.txt", exe)
        return None
    args = [
        "--listen-host", MITM_HOST,
        "--listen-port", str(MITM_PORT),
        "-s", str(ROOT / "mitm_addon.py"),
    ]
    if MITM_UPSTREAM:
        args += ["--mode", f"upstream:{MITM_UPSTREAM}"]
    return [str(exe), *args]


def _decode_mitm(raw: bytes) -> str:
    for encoding in ("utf-8", "gbk"):
        try:
            return raw.decode(encoding)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def _mitm_reader(pipe) -> None:
    try:
        for raw in iter(pipe.readline, b""):
            text = _decode_mitm(raw).rstrip()
            if not text:
                continue
            if "TLS handshake failed" in text or "does not trust the proxy" in text:
                continue
            if "[TOKEN]" in text or "listening at" in text or "Error" in text or "WARNING" in text:
                log.info("[mitm] %s", text)
    except Exception as exc:
        log.warning("[mitm] reader 异常: %s", exc)
    finally:
        try:
            pipe.close()
        except Exception:
            pass


def spawn_mitmdump() -> subprocess.Popen | None:
    cmd = _mitm_cmd()
    if cmd is None:
        return None
    log.info("[mitm] 启动命令: %s", cmd[0])
    log.info("[mitm] 参数: %s", " ".join(cmd[1:]))
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if sys.platform == "win32" else 0
    try:
        proc = subprocess.Popen(
            cmd, cwd=str(ROOT), stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            creationflags=creationflags, bufsize=0)
    except Exception as exc:
        log.error("[mitm] 启动失败: %s", exc)
        return None
    threading.Thread(target=_mitm_reader, args=(proc.stdout,), daemon=True).start()
    return proc


engine = Engine()
setup_logging()
