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

from server.structures import settings as config
from server.booking import Booking
from protocol.messages import Credential

from server.device import CollectorLink, CredentialStore
from server.utils.http import close_cffi_session, get_vid_once
from server.structures.state import Runtime
from server.tasks.auto import auto_state, start_auto, stop_auto
from server.tasks.leak import leak_state, start_leak, stop_leak
from server.tasks.refresh import RefreshTaskManager
from server.tasks.orders import OrdersTaskManager
from server.utils.timefmt import format_stamp, hm_minutes


log = logging.getLogger("court")
ROOT = config.ROOT


@dataclass
class Tuning:
    probe_backoff: float = 1.0
    probe_max_tries: int = 6
    token_refresh_lead_sec: int = 120
    token_refresh_wait_sec: float = 5.0

    leak_interval: float = 10.0
    leak_pause_start: str = "19:55"
    leak_pause_end: str = "20:05"
    auto_critical_window: float = 300.0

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

    async def stop(self):
        if self._stopping:
            return
        self._stopping = True
        try:
            async with self._lifecycle_lock:
                if not self.running:
                    return
                self.runtime.jobs.vid_running = False
                worker = self._worker_task
                self._worker_task = None
                if worker is not None:
                    worker.cancel()
                    await asyncio.gather(worker, return_exceptions=True)
        finally:
            self._stopping = False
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
        self.refresh = RefreshTaskManager(self.runtime, self.booking, self.tuning)
        self.orders = OrdersTaskManager(self.runtime, self.booking)
        self._settled_task: asyncio.Task | None = None
        self._token_fetch_lock = asyncio.Lock()
        self.credentials = CredentialStore()
        self.link = CollectorLink(self.credentials,
                                  default_wait=float(self.tuning.token_refresh_wait_sec))
        self.credentials._listeners.append(self._publish_credential)
        self.reload_config(force=True)
        log.info("[P6] 手动获取 Token 页面入口与按需鉴权恢复原则冲突："
                 "保留既有页面入口（性能相关行为不变），未保留两套独立恢复机制")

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
            parsed_config, parsed_venues = config.parse_config(data)
        except Exception as exc:
            self.config_error = f"config.toml 读取/解析失败: {exc}"
            log.warning("config.toml 读取/解析失败: %s", exc)
            return False
        config.assign_runtime(self.runtime, parsed_config, parsed_venues)
        file_token = str((data.get("order") or {}).get("token", "") or "")
        if file_token and file_token != self.credentials.token:
            self.credentials.update(Credential(file_token, ""), "配置文件")
        self.runtime.token = self.credentials.token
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
            "scheduler": {
                "registered": [
                    {"id": task.id, "priority": task.priority,
                     "selected": jobs.selected == task.id}
                    for task in jobs.registered.values()
                ],
                "selected": jobs.selected,
                "operation": {"owner": jobs.operation.owner,
                              "label": jobs.operation.label},
                "results": jobs.results,
            },
        }

    def venue_jobs(self, venue: str) -> dict:
        jobs = {"auto": auto_state(self.runtime, venue),
                "refresh": self.refresh.refresh_state(venue)}
        if self.runtime.venue(venue).supports_leak:
            jobs["leak"] = leak_state(self.runtime.jobs, self.tuning, venue)
        return jobs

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
        self.reload_config(force=True)
        await self.runtime.bus.publish("config.updated", self.public_config())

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
                                  self.fetch_token, venue)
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
    async def start(self):
        log.info("[系统] 服务已启动")
        self._watch_task = asyncio.create_task(self._watch_config(), name="watch-config")
        self._state_task = asyncio.create_task(self._publish_state_changes(), name="state-publisher")
        self._settled_task = asyncio.create_task(self._collect_order_settled(), name="order-settled")
        await self.runtime.jobs.start()

    async def stop(self):
        for task_id in list(self.runtime.jobs.registered):
            self.runtime.jobs.request_stop(task_id)
        deadline = asyncio.get_running_loop().time() + 10.0
        while self.runtime.jobs.registered and asyncio.get_running_loop().time() < deadline:
            await asyncio.sleep(0.05)
        await self.runtime.jobs.stop()
        for task in (self._watch_task, self._state_task, self._settled_task):
            if task is not None:
                task.cancel()
        await asyncio.gather(
            *(task for task in (self._watch_task, self._state_task, self._settled_task) if task is not None),
            return_exceptions=True)
        await self.vids.stop()
        await close_cffi_session()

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
                            f"{self.runtime.venue(key).name} {self.runtime.target_date(key)}"
                            for key in self.runtime.venues))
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
            result = await start_auto(self.runtime, self.booking, self.tuning,
                                      self.fetch_token, self.vids.start, venue)
            if not result.get("ok"):
                log.warning("[系统] %s 每日全自动启动失败: %s",
                            self.runtime.venue_label(venue), result.get("msg", ""))

    async def _collect_order_settled(self):
        """迟到订单核对结果按 link_id 写回任务历史，不写回新任务。"""
        queue = self.runtime.bus.subscribe()
        try:
            while True:
                event = await queue.get()
                if event is None or event.get("_topic") != "order.settled":
                    continue
                data = event["data"]
                link_id = data.get("link_id")
                if not link_id:
                    continue
                result = self.runtime.jobs.links.get(link_id)
                if result is None:
                    result = self.runtime.jobs.results.get(link_id)
                if not isinstance(result, dict):
                    continue
                result.update(
                    ok=data.get("result") == "ok",
                    kind=data.get("result"),
                    msg=data.get("msg", ""),
                    settled_at=format_stamp(),
                )
        finally:
            self.runtime.bus.unsubscribe(queue)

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
        log.info("凭证来源已切换：%s", self.credentials.preview())

    # ── token ───────────────────────────────────────────────
    async def fetch_token(self, wait: float | None = None,
                          rounds: int | None = None) -> dict:
        async with self._token_fetch_lock:
            result = await self.link.request_refresh(wait, rounds)
            if result["ok"]:
                await self.runtime.bus.publish("config.updated", self.public_config())
            return result


engine = Engine()
setup_logging()
