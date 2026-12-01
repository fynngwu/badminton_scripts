"""运行态装配：配置、凭证、日志、周期调度器与任务入口。"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import random
import threading
import time
from collections import deque
from dataclasses import dataclass
from datetime import datetime
from logging.handlers import TimedRotatingFileHandler

from server import paths, setup
from server.structures import settings as config
from server.structures.settings import DeviceConfig
from server.booking import Booking
from server.setup import SetupError
from protocol.messages import Credential

from server.device import REFRESH_BUSY, CollectorLink, CredentialStore, RefreshOutcome
from server.utils.http import AuthRejected, close_cffi_session, get_vid_once
from server.structures.state import Runtime
from server.tasks.auto import auto_state, start_auto, stop_auto
from server.tasks.leak import leak_state, start_leak, stop_leak
from server.tasks.refresh import RefreshTaskManager
from server.tasks.orders import OrdersTaskManager
from server.utils.timefmt import hm_minutes


log = logging.getLogger("court")


@dataclass
class Tuning:
    probe_backoff: float = 1.0
    probe_max_tries: int = 6
    token_refresh_lead_sec: int = 120
    token_refresh_timeout_sec: float = 5.0

    leak_interval: float = 10.0

    vid_timeout: float = 2.0
    vid_max_age: float = 7.9
    vid_pool_size: int = 7
    vid_pool_stagger: float = 1.3
    vid_pool_interval_min: float = 9.0
    vid_pool_interval_max: float = 11.0
    vid_pool_lead_sec: int = 30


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
    log_file = paths.log_path(paths.data_dir())
    log_file.parent.mkdir(parents=True, exist_ok=True)
    archive = TimedRotatingFileHandler(
        log_file, when="midnight", backupCount=7, encoding="utf-8")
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
        self._worker_task: asyncio.Task | None = None
        self._lifecycle_lock = asyncio.Lock()
        self._stopping = False

    @property
    def running(self) -> bool:
        return self.runtime.jobs.vid_running

    def count(self) -> int:
        return self.queue.qsize()

    def state(self) -> dict:
        return {"running": self.running, "count": self.count(),
                "stats": list(self.stats)[-8:]}

    async def start(self) -> dict:
        if self._stopping:
            return {"ok": True, "started": False, "count": self.count()}
        async with self._lifecycle_lock:
            if self.running or self._stopping:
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
            self.runtime.jobs.vid_running = True
            self._worker_task = asyncio.create_task(
                self._run(size, stagger, interval_min, interval_max), name="vid-pool")
            log.info(
                "VID 池启动: %d workers / 错峰 %.2fs / 间隔 %.1f-%.1fs / 有效期 %.1fs / 队列上限 %d",
                size, stagger, interval_min, interval_max,
                self.tuning.vid_max_age, self.queue.maxsize)
            return {"ok": True, "started": True, "count": self.count()}

    async def stop(self) -> dict:
        if self._stopping:
            return {"ok": True, "msg": "VID 池正在停止"}
        self._stopping = True
        try:
            async with self._lifecycle_lock:
                if not self.running:
                    return {"ok": True, "msg": "VID 池已停止"}
                self.runtime.jobs.vid_running = False
                worker = self._worker_task
                self._worker_task = None
                if worker is not None:
                    worker.cancel()
                    await asyncio.gather(worker, return_exceptions=True)
        finally:
            self._stopping = False
        log.info("VID 池已停止")
        return {"ok": True, "msg": "VID 池已停止"}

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
            self.runtime, self.vids, self.tuning, self.recover_auth)
        self.refresh = RefreshTaskManager(self.runtime, self.booking, self.tuning)
        self.orders = OrdersTaskManager(self.runtime, self.booking)
        self._token_fetch_lock = asyncio.Lock()
        self.credentials = CredentialStore()
        self.link = CollectorLink(
            DeviceConfig(), self.credentials, self.runtime.bus,
            self.tuning.token_refresh_timeout_sec)
        self.credentials._listeners.append(self._publish_credential)
        self._link_task: asyncio.Task | None = None
        self._config_task: asyncio.Task | None = None
        self._init_task: asyncio.Task | None = None
        self._sync_requested = False
        # 正在查询业务数据并生成配置；只由同步任务改动。
        self.syncing = False
        self.setup_error = ""
        self._last_sync: dict = {"ok": False, "msg": ""}

    # ── configuration ──────────────────────────────────────
    @property
    def ready(self) -> bool:
        """已加载完整业务配置：用户资料与场馆/场地都来自当前凭证账号。"""
        user = self.credentials.user
        if user is None or self.runtime.config.user.id != user.id:
            return False
        return bool(self.runtime.venues) and all(
            venue.courts for venue in self.runtime.venues.values())

    def reload_config(self, force: bool = False) -> bool:
        try:
            mtime = paths.config_path(paths.data_dir()).stat().st_mtime
        except FileNotFoundError:
            # 首次启动可以没有配置文件：以空配置运行页面、设备通道与凭证获取。
            config.assign_runtime(self.runtime, config.Config(), {})
            self.config_mtime = 0
            self.config_error = ""
            return False
        if not force and mtime == self.config_mtime:
            return False
        try:
            data = config.tomllib.loads(config.read_config_dict_text())
            config.validate_config(data)
        except Exception as exc:
            self.config_error = f"config.toml 读取/校验失败: {exc}"
            log.warning("config.toml 读取/校验失败: %s", exc)
            return False
        try:
            device = config.parse_device(data.get("device"))
        except ValueError as exc:
            self.config_error = str(exc)
            log.warning("%s", exc)
            return False
        if data.get("venues"):
            parsed_config, parsed_venues = config.parse_config(data)
        else:
            # 尚未生成业务配置（或只有 [device]）：只加载设备地址，按空业务配置运行。
            parsed_config, parsed_venues = config.Config(), {}
        config.assign_runtime(self.runtime, parsed_config, parsed_venues)
        if device != self.link.config:
            # 采集端地址在建立连接时读取一次；修改后需要重启主服务才会生效。
            log.info("采集端地址已变更：%s（重启主服务后重新连接）",
                     device.url if device.configured else "未配置")
            self.link.config = device
        file_token = str((data.get("order") or {}).get("token", "") or "")
        if file_token and file_token != self.credentials.token:
            # 只更新内存中的 token：手工粘贴的 Token 无法确认账号身份，不能变成
            # 带用户资料的完整凭证；已有配置时现有业务仍可用它查询与下单。
            self.runtime.token = file_token
            log.info("已从 config.toml 载入手工配置的 Token（不含账号资料）")
        self.config_mtime = mtime
        self.config_error = ""
        return True

    def public_config(self) -> dict:
        venues = {}
        runtime = self.runtime
        for key, gym in runtime.venues.items():
            auto = runtime.config.auto(key)
            venues[key] = {
                "category": key, "id": gym.id, "name": gym.name, "icon": gym.icon,
                "offset_days": runtime.config.offset(key),
                "target_date": runtime.target_date(key),
                "supports_leak": gym.supports_leak,
                "courts": {no: court.name for no, court in gym.courts.items()},
                "auto": self._auto_json(gym, auto),
                "rules": gym.booking_rules().to_dict(),
                "rules_known": gym.rules is not None,
            }
        return {
            "order": {"token_set": bool(self.runtime.token)},
            "venues": venues,
            "venue_order": [key for key in ("badminton", "tennis") if key in venues]
                           + [key for key in venues if key not in ("badminton", "tennis")],
            "default_venue": runtime.config.primary,
            "ready": self.ready,
            "syncing": self.syncing,
            "error": self.config_error,
        }

    @staticmethod
    def _auto_json(gym, auto) -> dict:
        if not auto.target.selected:
            return {"slot_start": auto.target.start, "slot_end": auto.target.end,
                    "save_order_at": auto.trigger_at, "court_no": "",
                    "daily_restart": auto.daily_restart}
        court_no = gym.no_by_id(auto.target.court_id)
        return {"slot_start": auto.target.start,
                "slot_end": auto.target.end,
                "save_order_at": auto.trigger_at,
                "court_no": court_no,
                "daily_restart": auto.daily_restart}

    def job_states(self):
        jobs = self.runtime.jobs
        return {
            "venues": {key: self.venue_jobs(key) for key in self.runtime.venues},
            "vid": self.vids.state(),
            "scheduler": self.scheduler_state(),
        }

    def scheduler_state(self) -> dict:
        """当前注册任务与执行权快照；前端任务调度面板直接使用，按优先级降序排列。"""
        jobs = self.runtime.jobs
        operation = jobs.operation
        tasks = []
        for task in jobs.registered.values():
            info = task.describe()
            if operation.owner == task.id:
                state = "executing"
            elif task.stop_requested:
                state = "stopping"
            elif task.priority > task.normal_priority:
                state = "critical"
            elif task.priority > 0:
                state = "ready"
            else:
                state = "waiting"
            tasks.append({
                "id": task.id, "name": task.name, "priority": task.priority,
                "normal_priority": task.normal_priority, "state": state,
                "selected": jobs.selected == task.id,
                "description": info.get("description", ""),
            })
        tasks.sort(key=lambda item: (-item["priority"], item["id"]))
        return {
            "registered": tasks,
            "selected": jobs.selected,
            "operation": {"owner": operation.owner, "label": operation.label},
            "results": jobs.results,
        }

    def venue_jobs(self, venue: str) -> dict:
        jobs = {"auto": auto_state(self.runtime, venue),
                "refresh": self.refresh.refresh_state(venue)}
        if self.runtime.venue(venue).supports_leak:
            jobs["leak"] = leak_state(self.runtime.jobs, venue)
        return jobs

    def _system(self) -> dict:
        return {"needs_sync": self.sync_required(), "setup_error": self.setup_error,
                "config_error": self.config_error, "ready": self.ready,
                "syncing": self.syncing}

    def snapshot(self):
        return {
            "config": self.public_config(),
            "jobs": self.job_states(),
            "courts": self.court_events(),
            "logs": get_logs(),
            "leak_found": {key: state.leak.found
                           for key, state in self.runtime.jobs.venue_states().items()
                           if state.leak.found},
            "orders": self.booking.orders_state(),
            "order": self.booking.order_state(),
            "device": self.link.state(),
            "system": self._system(),
        }

    def court_events(self) -> list[dict]:
        events = []
        for key, gym in self.runtime.venues.items():
            for court in gym.courts.values():
                for date in court.availability:
                    events.append(court.to_event(key, gym.name, date))
        return events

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
        gym = self.runtime.venue(venue)
        if not self._check_hms(save_order_at.strip()):
            raise ValueError("触发时刻格式应为 HH:MM:SS")
        if court_no and court_no not in gym.courts:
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
        token = self.runtime.token
        self.reload_config(force=True)
        await self.runtime.bus.publish("config.updated", self.public_config())
        await self.runtime.bus.publish("system.updated", self._system())
        if token != self.runtime.token:
            await self.link.publish_state()

    # ── task entry points (used by app.py) ─────────────────
    async def control_job(self, name: str, venue: str, running: bool, **options):
        """统一任务入口：按名称分派到各任务模块。"""
        if name == "auto":
            if running:
                return start_auto(self.runtime, self.booking, self.tuning,
                                  self.fetch_token, self.vids.start, venue)
            return stop_auto(self.runtime, venue)
        if name == "leak":
            if running:
                return start_leak(self.runtime, self.booking, self.tuning,
                                  self.recover_auth, venue)
            return await stop_leak(self.runtime, venue)
        if name == "refresh":
            if running:
                return await self.refresh.start_refresh(venue, **options)
            return await self.refresh.stop_refresh(venue)
        if name == "vid":
            if running:
                return await self.vids.start()
            return await self.vids.stop()
        raise ValueError(f"未知任务 {name!r}")

    # ── lifecycle ──────────────────────────────────────────
    async def _stop_all_jobs(self, timeout: float = 10.0) -> bool:
        """请求所有任务停止并等待其安全结束（退出与账号切换共用）。

            返回是否在期限内全部结束；超时时仍有任务处于运行中。
        """
        for task_id in list(self.runtime.jobs.registered):
            self.runtime.jobs.request_stop(task_id)
        deadline = asyncio.get_running_loop().time() + timeout
        while self.runtime.jobs.registered and asyncio.get_running_loop().time() < deadline:
            await asyncio.sleep(0.05)
        return not self.runtime.jobs.registered

    async def start(self):
        setup_logging()
        if not self.reload_config(force=True) and self.config_error:
            # 配置存在但无法解析时才拒绝启动；首次启动时 config.toml 可以不存在或只有 [device]。
            raise RuntimeError(self.config_error)
        if not self.runtime.venues:
            log.info("[系统] 尚无完整业务配置：采集端连接成功后由 Server 自动获取 Token、"
                     "查询场馆并生成配置；此期间只提供设备管理、凭证获取与配置同步")
        log.info("[系统] 服务已启动")
        self._watch_task = asyncio.create_task(self._watch_config(), name="watch-config")
        self._state_task = asyncio.create_task(self._publish_state_changes(), name="state-publisher")
        self._link_task = asyncio.create_task(self.link.run(), name="collector-link")
        self.link.on_connected = self._start_initialization
        await self.runtime.jobs.start()

    async def stop(self):
        await self._stop_all_jobs()
        await self.runtime.jobs.stop()
        self.link.on_connected = None
        tasks = [task for task in (self._watch_task, self._state_task, self._link_task,
                                   self._config_task, self._init_task)
                 if task is not None]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self._init_task = None
        self._config_task = None
        await self.vids.stop()
        await close_cffi_session()

    async def _watch_config(self, poll: float = 1.0):
        log.info("配置监听已启动: %s", paths.config_path(paths.data_dir()))
        last_today = datetime.now().date()
        while True:
            try:
                token = self.runtime.token
                before = self._system()
                changed = self.reload_config()
                if self._system() != before:
                    await self.runtime.bus.publish("system.updated", self._system())
                if token != self.runtime.token:
                    await self.link.publish_state()
                today = datetime.now().date()
                day_changed = today != last_today
                if day_changed:
                    log.info(
                        "[系统] 本地日期跨天: %s → %s | %s", last_today, today,
                        " / ".join(
                            f"{self.runtime.venue(key).name} {self.runtime.target_date(key)}"
                            for key in self.runtime.venues))
                if changed or day_changed:
                    await self.runtime.bus.publish(
                        "config.updated", self.public_config())
                if day_changed:
                    self._daily_restart()
                last_today = today
            except Exception as exc:
                log.warning("配置/日期监听异常: %s", exc)
            await asyncio.sleep(poll)

    def _daily_restart(self) -> None:
        for venue in self.runtime.venues:
            auto = self.runtime.config.auto(venue)
            if not auto.daily_restart:
                log.info("[系统] %s 跨天自动启动已关闭",
                         self.runtime.venue_label(venue))
                continue
            if f"auto:{venue}" in self.runtime.jobs.registered:
                log.info("[系统] %s 自动任务仍在运行，跨天不重复启动",
                         self.runtime.venue_label(venue))
                continue
            log.info("[系统] %s 日期已更新，自动启动新一天的全自动模式",
                     self.runtime.venue_label(venue))
            result = start_auto(self.runtime, self.booking, self.tuning,
                                self.fetch_token, self.vids.start, venue)
            if not result.get("ok"):
                log.warning("[系统] %s 每日全自动启动失败: %s",
                            self.runtime.venue_label(venue), result.get("msg", ""))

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

    def _publish_credential(self) -> None:
        self.runtime.token = self.credentials.token

        if not self.sync_required():
            return

        if self._config_task is not None and not self._config_task.done():
            return

        self._sync_requested = True
        self._config_task = asyncio.create_task(
            self._sync_loop(), name="config-sync")

    # ── first initialization ────────────────────────────────
    def _start_initialization(self) -> None:
        """采集端握手成功后启动首次初始化；同一时间只保留一个初始化任务。

            初始化在后台执行，不阻塞 WebSocket 消息接收循环。采集端重连时旧的初始化
            任务可能仍在等待其离线结果或重试，这里不重复启动：它结束前不会触发刷新。
        """
        if self.ready:
            return
        if self._init_task is not None and not self._init_task.done():
            return
        self._init_task = asyncio.create_task(self._initialize(), name="initialization")

    async def _initialize(self) -> None:
        """首次初始化：已有完整凭证时直接生成配置，否则自动获取 Token 后再生成。"""
        if self.ready:
            return
        if self.credentials.credential is not None:
            log.info("[初始化] 已有完整凭证，直接生成业务配置")
            outcome = await self.request_sync(automatic=True)
            if not outcome.get("ok"):
                log.warning("[初始化] 自动生成业务配置失败：%s；"
                            "可在页面点击「同步配置」重试", outcome.get("msg", ""))
            return
        log.info("[初始化] 尚无业务配置，自动获取 Token")
        # 只发起一次刷新：采集端窗口操作不会因为 Server 重连而重来，失败原因已在
        # 刷新结果中说明，用户可以在页面点击「自动获取 Token」重试。
        result = await self.fetch_token(only_if_idle=True)
        if not result.get("ok"):
            log.warning("[初始化] 自动获取 Token 失败：%s；"
                        "请在页面点击「自动获取 Token」重试", result.get("msg", ""))

    # ── token ───────────────────────────────────────────────
    async def fetch_token(self, *, only_if_idle: bool = False) -> RefreshOutcome:
        """请求一次平台 Token 刷新；重试由调用方按需要再次发起。"""
        if not self.link.config.configured:
            return {"ok": False, "msg": "config.toml 未配置采集端（[device] host）"}
        if only_if_idle and self._token_fetch_lock.locked():
            return {"ok": False, "msg": REFRESH_BUSY}
        async with self._token_fetch_lock:
            result = await self._refresh_token_once()
        await self._after_token_refresh()
        return result

    async def recover_auth(self, failed_token: str, *, action: str) -> dict:
        """业务接口鉴权失败后的统一恢复入口。

        调用方在锁外调用；锁内先比较 Token：同一批并发请求因同一个旧 Token 失败时，
        只有一个请求真正刷新，其余等待者直接复用恢复结果（包括失败）。
        刷新只更新内存凭证；凭证仍未变化时强制读取一次配置，以便拿到采集端随后补报的
        Token。整次恢复只获取一次 _token_fetch_lock。
        """
        async with self._token_fetch_lock:
            if self.runtime.token and self.runtime.token != failed_token:
                log.info("[鉴权] %s鉴权失败，Token 已被其他请求恢复", action)
                return {"ok": True, "msg": "Token 已由其他请求恢复"}
            log.info("[鉴权] %s鉴权失败，正在自动获取 Token", action)
            result = await self._refresh_token_once()
            if not result.get("ok") or self.runtime.token == failed_token:
                self.reload_config(force=True)
        if self.ready:
            # 同一账号的 Token 刷新只更新内存凭证；需要业务配置时才自动生成。
            await self.request_sync(automatic=True)
        await self.runtime.bus.publish("config.updated", self.public_config())
        if self.runtime.token and self.runtime.token != failed_token:
            log.info("[鉴权] Token 恢复成功")
            return {**result, "ok": True}
        reason = result.get("msg") or "采集端没有返回新 Token"
        log.warning("[鉴权] Token 恢复失败：%s", reason)
        return {**result, "ok": False, "msg": reason}

    async def _refresh_token_once(self) -> RefreshOutcome:
        """在持有 _token_fetch_lock 时执行一次采集端刷新；调用方不得再获取该锁。"""
        if not self.link.config.configured:
            return {"ok": False, "msg": "config.toml 未配置采集端（[device] host）"}
        return await self.link.request_refresh()

    async def _after_token_refresh(self) -> None:
        if self.ready:
            # 同一账号的 Token 刷新只更新内存凭证；需要业务配置时才自动生成。
            await self.request_sync(automatic=True)
        await self.runtime.bus.publish("config.updated", self.public_config())

    async def system_state(self) -> dict:
        return self._system()

    # ── configuration sync ─────────────────────────────────
    def sync_required(self) -> bool:
        """是否需要生成业务配置：还没有完整配置，或配置不属于当前凭证账号。"""
        return self.credentials.credential is not None and not self.ready

    async def request_sync(self, automatic: bool = False) -> dict:
        """请求同步配置；同步在 Engine 唯一的配置任务里执行，不阻塞消息接收循环。

            已有同步在运行时不再启动第二个任务：用户请求会等待当前任务结束；
            首次初始化触发的自动请求只做当前状态检查。
        """
        running = self._config_task
        if running is not None and not running.done():
            if automatic:
                # 首次初始化的自动触发不追加请求：正在进行的同步已经是它需要的。
                if not self.ready:
                    self._sync_requested = True
                return {"ok": True, "msg": "正在同步配置，请稍候"}
            self._sync_requested = True
            await asyncio.wait({running})
            return self._last_sync
        if automatic and not self.sync_required():
            return {"ok": True, "msg": "配置已是最新"}
        outcome: dict = {"ok": False, "msg": "配置同步失败"}

        async def run() -> None:
            nonlocal outcome
            outcome = await self._sync_loop()

        self._config_task = asyncio.create_task(run(), name="config-sync")
        await asyncio.wait({self._config_task})
        return outcome

    async def _sync_loop(self) -> dict:
        """执行一次同步；同步期间再收到的请求在本轮结束后再执行一次。"""
        while True:
            self._sync_requested = False
            outcome = await self.sync_config()
            if not self._sync_requested:
                return outcome

    async def sync_config(self) -> dict:
        """唯一的配置同步入口：用完整凭证查询场馆与场地，生成 config.toml 并重新加载。

            首次初始化与用户主动同步都调用它；同一账号刷新 Token 不触发同步。
        """
        credential = self.credentials.credential
        if credential is None:
            self._last_sync = {"ok": False, "msg": "尚未取得完整凭证：请先自动获取 Token"}
            return self._last_sync
        self.syncing = True
        self.setup_error = ""
        try:
            await self.runtime.bus.publish("config.updated", self.public_config())
            await self.runtime.bus.publish("system.updated", self._system())
            outcome = await self._collect_config(credential)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            outcome = self._setup_failed(f"配置同步异常：{exc!r}")
        finally:
            self.syncing = False
        self._last_sync = outcome
        if outcome["ok"]:
            self.reload_config(force=True)
            await self.runtime.bus.publish("config.updated", self.public_config())
        await self.runtime.bus.publish("system.updated", self._system())
        return outcome

    async def _collect_config(self, credential: Credential) -> dict:
        user_id = credential.user.id
        if self.runtime.venues and self.runtime.config.user.id != user_id:
            # 身份已经变化：先停掉旧账号的任务，避免旧场馆继续预约。正在下单的
            # Operation 尚未安全结束时不能换成新账号的配置，本次同步失败并保留旧配置。
            log.warning("[配置] 登录账号已变化，暂停旧账号的场馆配置与任务")
            if not await self._stop_all_jobs():
                operation = self.runtime.jobs.operation
                return self._setup_failed(
                    f"旧账号的{operation.label or '业务操作'}尚未结束"
                    f"（{operation.owner}），请稍后重新同步配置")
        path = paths.config_path(paths.data_dir())
        try:
            try:
                await setup.sync_config(credential, path)
            except AuthRejected:
                # 缓存凭证可能已过期：走统一恢复入口，再用最新完整凭证重新查询。
                result = await self.recover_auth(credential.token, action="配置同步")
                if not result["ok"]:
                    return self._setup_failed(result["msg"])
                new_credential = self.credentials.credential
                if new_credential is None:
                    return self._setup_failed("刷新后仍没有完整凭证")
                if new_credential.user.id != credential.user.id:
                    return self._setup_failed("刷新期间账号发生变化")
                await setup.sync_config(new_credential, path)
        except AuthRejected as exc:
            return self._setup_failed(f"Token 已失效，请重新获取：{exc}")
        except SetupError as exc:
            return self._setup_failed(str(exc))
        except RuntimeError as exc:
            return self._setup_failed(f"配置查询失败：{exc}")
        except (OSError, ValueError) as exc:
            return self._setup_failed(f"写入 config.toml 失败：{exc}")
        self.setup_error = ""
        log.info("[配置] 已根据账号 %s 生成 config.toml", user_id)
        return {"ok": True, "msg": "配置同步成功"}

    def _setup_failed(self, message: str) -> dict:
        self.setup_error = message
        log.warning("[配置] 配置同步失败，已保留现有配置：%s", message)
        return {"ok": False, "msg": message}


engine = Engine()
