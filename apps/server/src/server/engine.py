"""Engine：运行态装配、用户请求入口与配置/凭证的生命周期。

    Engine 根据用户请求创建任务并注册到 Scheduler；业务操作本身由 Operations 提供。
"""
from __future__ import annotations

import asyncio
import json
import logging
import random
import threading
import time
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timedelta
from logging.handlers import TimedRotatingFileHandler

from protocol.messages import Credential

from server import paths, setup
from server.device import CollectorLink, CredentialStore, RefreshOutcome
from server.operations import SKIPPED, Operations
from server.setup import SetupError
from server.structures import settings as config
from server.structures.common import ReservationTarget
from server.structures.order import Order
from server.structures.job import AutoPlan, LeakRound
from server.structures.settings import DeviceConfig
from server.structures.state import Runtime
from server.tasks.action import ActionTask
from server.tasks.auto import AutoTask
from server.tasks.watch import WatchTask
from server.utils.http import close_cffi_session, get_vid_once
from server.utils.timefmt import hm_minutes


log = logging.getLogger("court")

# 每类 ActionTask 最多保留的未结束任务数（同一操作只保留最近一次请求）。
ACTION_BACKLOG = 3


@dataclass
class Tuning:
    token_refresh_timeout_sec: float = 5.0

    vid_timeout: float = 2.0
    vid_max_age: float = 7.9
    vid_pool_size: int = 7
    vid_pool_stagger: float = 1.3
    vid_pool_interval_min: float = 9.0
    vid_pool_interval_max: float = 11.0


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
        # 唯一的运行状态：worker 存在即在运行。
        self._worker_task: asyncio.Task | None = None

    @property
    def running(self) -> bool:
        return self._worker_task is not None

    def count(self) -> int:
        return self.queue.qsize()

    def state(self) -> dict:
        return {"running": self.running, "count": self.count(),
                "stats": list(self.stats)[-8:]}

    async def start(self) -> dict:
        if self._worker_task is not None:
            return {"ok": True, "started": False, "count": self.count()}
        size = max(1, int(self.tuning.vid_pool_size))
        stagger = max(0.0, float(self.tuning.vid_pool_stagger))
        interval_min = max(0.0, float(self.tuning.vid_pool_interval_min))
        interval_max = max(interval_min, float(self.tuning.vid_pool_interval_max))
        while not self.queue.empty():
            self.queue.get_nowait()
        self._worker_task = asyncio.create_task(
            self._run(size, stagger, interval_min, interval_max), name="vid-pool")
        log.info(
            "VID 池启动: %d workers / 错峰 %.2fs / 间隔 %.1f-%.1fs / 有效期 %.1fs / 队列上限 %d",
            size, stagger, interval_min, interval_max,
            self.tuning.vid_max_age, self.queue.maxsize)
        return {"ok": True, "started": True, "count": self.count()}

    async def stop(self) -> dict:
        worker = self._worker_task
        if worker is None:
            return {"ok": True, "msg": "VID 池已停止"}
        self._worker_task = None
        worker.cancel()
        await asyncio.gather(worker, return_exceptions=True)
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
        # 队列已满时丢弃最旧的 VID：其余 worker 仍在持续补充。
        if self.queue.full():
            self.queue.get_nowait()
        self.queue.put_nowait((time.monotonic(), vid))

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
        self.runtime.vids = self.vids
        self.ops = Operations(self.runtime)
        self._action_seq = 0
        self.credentials = CredentialStore()
        self.link = CollectorLink(
            DeviceConfig(), self.credentials, self.runtime.bus,
            self.tuning.token_refresh_timeout_sec)
        self.credentials._listeners.append(self._publish_credential)
        self.ops.bind(fetch_token=self._refresh_token_once,
                      start_vid_pool=self.vids.start,
                      stop_vid_pool=self.vids.stop,
                      reload_token=lambda: self.reload_config(force=True),
                      account=self._account_id)
        # 任务注册、执行权切换与注销时立即发布一次调度快照。
        self.runtime.scheduler.on_change = self.publish_jobs
        # 最近一次快照发布任务：持有引用，避免未完成的发布被回收。
        self._jobs_publish_task: asyncio.Task | None = None
        self._watch_task: asyncio.Task | None = None
        self._state_task: asyncio.Task | None = None
        self._link_task: asyncio.Task | None = None
        self._config_task: asyncio.Task | None = None
        self._init_task: asyncio.Task | None = None
        # 正在查询业务数据并生成配置；只由同步任务改动。
        self.syncing = False
        self.setup_error = ""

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
                "watch": self._watch_json(runtime.config.watch(key)),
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

    def job_states(self) -> dict:
        return {
            "venues": {key: self._venue_jobs(key) for key in self.runtime.venues},
            "vid": self.vids.state(),
            "scheduler": self.runtime.scheduler.snapshot(),
        }

    def publish_jobs(self) -> None:
        """立即发布一次调度快照：Scheduler 在注册、切换执行权与注销时调用。"""
        self._jobs_publish_task = asyncio.ensure_future(
            self.runtime.bus.publish("jobs", self.job_states()))

    def _account_id(self) -> str:
        """当前凭证账号；没有完整凭证时退回配置中的账号。"""
        user = self.credentials.user
        return user.id if user is not None else self.runtime.config.user.id

    def _venue_jobs(self, venue: str) -> dict:
        state = self.runtime.state(venue)
        jobs = {"auto": self._auto_state(venue), "refresh": self._refresh_state(venue)}
        if self.runtime.venue(venue).supports_leak:
            # 运行期间取任务冻结的配置与目标日期；未运行时取下一次启动将使用的配置。
            task = self.runtime.scheduler.get(f"watch:{venue}")
            task = task if isinstance(task, WatchTask) else None
            watch = task.config if task else self.runtime.config.watch(venue)
            jobs["leak"] = {
                "running": task is not None,
                "scanning": state.leak.scanning,
                "msg": state.leak.msg,
                "dates": task.target_dates() if task else [],
                "config": self._watch_json(watch),
                # 等待间隔与剩余秒数由本任务的计划时刻算出，前端不重复计时。
                "next_in": max(0, round(state.leak.next_scan_at - time.time()))
                if task and state.leak.next_scan_at else 0,
                **self._round_json(state.leak.round),
            }
        return jobs

    @staticmethod
    def _watch_json(watch) -> dict:
        return {"weekdays": list(watch.weekdays), "courts": list(watch.courts),
                "start": watch.start, "end": watch.end,
                "duration": watch.duration, "interval": watch.interval}

    def _auto_state(self, venue: str) -> dict:
        state = self.runtime.state(venue).auto
        plan = state.plan
        return {
            "running": self.runtime.scheduler.registered(f"auto:{venue}"),
            "phase": state.phase, "msg": state.msg, "applied": state.applied,
            # 计划是 AutoTask 启动时冻结的快照：任务结束、配置热更新后都保持不变。
            "plan": {
                "venue": plan.venue,
                "venue_name": plan.venue_name,
                "date": plan.date,
                "court_no": plan.court_no,
                "court_name": plan.court_name,
                "start": plan.target.start,
                "end": plan.target.end,
                "trigger_at": plan.trigger_at,
            } if plan else None,
        }

    def _refresh_state(self, venue: str) -> dict:
        return {"running": any(task.id.startswith(f"refresh:{venue}:")
                               for task in self.runtime.scheduler.tasks.values())}

    @staticmethod
    def _round_json(round_: LeakRound) -> dict:
        return {"date": round_.date, "total": round_.total, "done": round_.done,
                "ok": round_.ok, "failed": round_.failed}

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
                           for key, state in self.runtime.job_states.items()
                           if state.leak.found},
            "orders": self.ops.orders_state(),
            "order": self.ops.order_state(),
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

    def update_watch_config(self, venue: str, watch) -> None:
        """整段重写 [venues.key.watch]；watch 已由调用方按场馆规则校验。"""
        config.write_config(config.ConfigWrite(f"venues.{venue}", "watch", watch))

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

    # ── task entry points ──────────────────────────────────
    async def control_job(self, name: str, venue: str, running: bool, **options):
        """统一任务入口：按名称创建或停止任务。"""
        if name == "auto":
            return await self._control_auto(venue, running)
        if name == "leak":
            return await self._control_watch(venue, running)
        if name == "refresh":
            return await self._control_refresh(venue, running, **options)
        if name == "vid":
            return await self._control_vid(running)
        raise ValueError(f"未知任务 {name!r}")

    async def _control_vid(self, running: bool) -> dict:
        """VID 池启停作为普通 ActionTask，与自动模式共享 Operation 时间戳。"""
        operation = self.ops.start_vid_pool if running else self.ops.stop_vid_pool
        task = self._action(operation, f"vid:{'start' if running else 'stop'}",
                            "启动 VID 池" if running else "停止 VID 池")
        result = await task.wait()
        return result or {"ok": False, "msg": "操作已跳过"}

    async def _control_auto(self, venue: str, running: bool) -> dict:
        if running:
            return await self.start_auto(venue)
        task = self.runtime.scheduler.get(f"auto:{venue}")
        state = self.runtime.state(venue).auto
        if task is None or task.completed:
            return {"ok": True, "msg": "自动模式已停止"}
        self.runtime.scheduler.stop(task.id)
        state.phase = "stopped"
        state.msg = "已手动停止"
        return {"ok": True, "msg": state.msg}

    async def _control_watch(self, venue: str, running: bool) -> dict:
        gym = self.runtime.venue(venue)
        task_id = f"watch:{venue}"
        if not running:
            if self.runtime.scheduler.stop(task_id):
                self.runtime.state(venue).leak.msg = "已停止"
            return {"ok": True, "msg": "检漏模式已停止"}
        if not gym.supports_leak:
            return {"ok": False, "msg": f"{gym.label} 不支持检漏模式"}
        existing = self.runtime.scheduler.get(task_id)
        if existing is not None:
            if existing.stop_requested:
                # 旧任务尚未安全结束：不启动第二个任务，也不回报启动成功。
                return {"ok": False, "msg": "检漏模式正在停止，请稍候"}
            return {"ok": True}
        if not gym.courts:
            return {"ok": False, "msg": f"请先配置 {gym.name} 的场地"}
        watch = self.runtime.config.watch(venue)
        if not watch.slots(gym, gym.booking_rules()):
            return {"ok": False, "msg": f"检漏配置在 {gym.label} 中没有任何合法时段，"
                                        f"请检查开始/结束时间与预约时长"}
        state = self.runtime.state(venue).leak
        state.msg = "等待检查"
        state.found = None
        state.scanning = False
        state.round = LeakRound()
        state.next_scan_at = 0.0
        self.runtime.scheduler.register(WatchTask(self.runtime, self.ops, venue, watch))
        log.info("%s 检漏模式已启动：星期 %s · 场地 %s · %s-%s 起 %d 分钟 · 间隔 %gs",
                 gym.label, ",".join(map(str, watch.weekdays)), ",".join(watch.courts),
                 watch.start, watch.end, watch.duration, watch.interval)
        return {"ok": True}

    async def _control_refresh(self, venue: str, running: bool, **options) -> dict:
        ids = [task.id for task in self.runtime.scheduler.tasks.values()
               if task.id.startswith(f"refresh:{venue}:")]
        if not running:
            for task_id in ids:
                self.runtime.scheduler.stop(task_id)
            return {"ok": True, "msg": "场地刷新已停止"}
        gym = self.runtime.venue(venue)
        if not self.runtime.token:
            return {"ok": False, "msg": "未配置 token"}
        if not gym.courts:
            return {"ok": False, "msg": f"config.toml 未配置 {gym.name} 的场地"}
        date = options.get("date") or self.runtime.target_date(venue)
        # 刷新队列只保留最近一次请求，避免连续点击堆积。
        for task_id in ids[ACTION_BACKLOG - 1:]:
            self.runtime.scheduler.stop(task_id)
        self._action(self.ops.refresh_courts, f"refresh:{venue}:{date}",
                     f"刷新 {gym.label}", venue, date)
        return {"ok": True, "total": len(gym.courts)}

    def _action(self, operation, key: str, name: str, *args,
                sequence: bool = True, **kwargs) -> ActionTask:
        """创建并注册一次性操作任务；key 标识这类操作。

            手动预约按预约目标唯一注册（sequence=False），其余操作追加序号。
        """
        if sequence:
            self._action_seq += 1
            task_id = f"{key}:{self._action_seq}"
        else:
            task_id = key
        task = ActionTask(task_id, name, self.ops, operation, *args, **kwargs)
        self.runtime.scheduler.register(task)
        return task

    # ── user actions ───────────────────────────────────────
    async def refresh_token_action(self) -> dict:
        """页面「自动获取 Token」：注册为 ActionTask，由调度器执行。"""
        result = await self._action(self.ops.refresh_token, "token", "获取 Token").wait()
        return result or {"ok": False, "msg": "操作已跳过"}

    def reserve(self, venue: str, court_no: str, start: str, end: str,
                date: str | None = None) -> dict:
        """点击空闲场地提交预约：校验后注册一个优先级 100 的 ActionTask。"""
        if not self.runtime.venues:
            return {"accepted": False, "kind": "setup",
                    "msg": "尚未生成配置：请先自动获取 Token"}
        gym = self.runtime.venue(venue)
        date = date or self.runtime.target_date(venue)
        if not self.runtime.token:
            return {"accepted": False, "kind": "err",
                    "label": "❌ 未配置 Token", "msg": "请先保存或获取 Token"}
        court = gym.court(court_no)
        invalid = self._check_slot(gym, date, court_no, start, end)
        if invalid:
            return {"accepted": False, "kind": "err",
                    "label": "❌ 无法预约", "msg": invalid}
        target = ReservationTarget(gym.id, court.id, start, end)
        task_id = f"reserve:{venue}:{court.no}:{date}:{start}-{end}"
        if self.runtime.scheduler.registered(task_id):
            return {"accepted": False, "kind": "warn",
                    "label": "⏳ 该时段已在提交", "msg": "同一时段已有请求在飞"}
        self._action(self.ops.reserve, task_id,
                     f"手动预约 {court.name} {start}-{end}",
                     target, sequence=False, venue=venue, date=date, scope="manual")
        return {"accepted": True, "venue": venue, "gym": gym.name,
                "court": court.no, "name": court.name,
                "start": start, "end": end, "date": date}

    @staticmethod
    def _check_slot(gym, date: str, court_no: str, start: str, end: str) -> str | None:
        if gym.court(court_no) is None:
            return f"{gym.label} 没有场地 {court_no!r}"
        invalid = gym.validate_slot(start, end)
        if invalid:
            return invalid
        if date < datetime.now().strftime("%Y-%m-%d"):
            return "不能预约过去的日期"
        return None

    async def refresh_orders(self) -> dict:
        if not self.runtime.venues:
            return {"ok": False, "msg": "尚未生成配置：请先自动获取 Token", "kind": "setup",
                    "orders": []}
        result = await self._action(self.ops.refresh_orders, "orders", "刷新订单").wait()
        if result and result.get("ok"):
            self._sync_auto_cancel()
        return result or {"ok": False, "kind": "skipped", "msg": "操作已跳过",
                          "orders": []}

    def _sync_auto_cancel(self) -> None:
        """按刚刷新的订单列表对齐计划：已失效的清理，尚未注册且未到期的补上注册。"""
        active = {order.id: order for order in self.ops.orders}
        now = time.time()
        for order_id, cancel_at in dict(self.runtime.config.auto_cancel).items():
            order = active.get(order_id)
            if order is None or cancel_at <= now:
                log.info("[退订] 订单 %s %s，清理自动退订计划", order_id,
                         "已不在有效预约中" if order is None else "已过计划时间")
                self._auto_cancel_remove(order_id)
            elif not self.runtime.scheduler.registered(f"auto_cancel:{order_id}"):
                self._auto_cancel_register(order, cancel_at)

    async def cancel_order(self, order_id: str) -> dict:
        if not self.runtime.venues:
            return {"ok": False, "msg": "尚未生成配置：请先自动获取 Token", "kind": "setup"}
        result = await self._action(self.ops.cancel_order, "cancel", "取消订单",
                                    order_id).wait()
        if result and result.get("ok"):
            # 订单已取消：同一订单的自动退订计划不再有意义。
            self._auto_cancel_remove(order_id)
        return result or {"ok": False, "kind": "skipped", "msg": "操作已跳过"}

    # ── auto cancel ────────────────────────────────────────
    # 开场前多久自动退订；只由服务端计算，浏览器不参与计时。
    CANCEL_LEAD = timedelta(minutes=15)

    def _auto_cancel_at(self, order: Order) -> float:
        """订单开场前 15 分钟的绝对时间戳；与服务端同一时区。"""
        return (datetime.fromisoformat(f"{order.date}T{order.target.start}")
                - self.CANCEL_LEAD).timestamp()

    async def control_auto_cancel(self, order_id: str, running: bool) -> dict:
        """开启或关闭一笔订单的定时自动退订；关闭只注销计划，不取消真实预约。"""
        if not running:
            self._auto_cancel_remove(order_id)
            return {"ok": True, "msg": "已关闭自动退订"}
        order = next((row for row in self.ops.orders if row.id == order_id), None)
        if order is None:
            return {"ok": False, "msg": "订单列表中找不到该订单，请先刷新订单"}
        cancel_at = self._auto_cancel_at(order)
        if cancel_at <= time.time():
            return {"ok": False, "msg": "已过自动退订时间，请使用「立即取消」"}
        if self.runtime.scheduler.registered(f"auto_cancel:{order_id}"):
            return {"ok": True, "msg": "自动退订已在计划中"}
        self._auto_cancel_register(order, cancel_at)
        config.write_config(config.ConfigWrite(config.AUTO_CANCEL_SECTION, order_id,
                                               cancel_at))
        log.info("[退订] %s %s %s %s-%s 计划于 %s 自动退订", order.venue_name,
                 order.court_name, order.date, order.target.start, order.target.end,
                 datetime.fromtimestamp(cancel_at).strftime("%m-%d %H:%M"))
        return {"ok": True, "msg": "已计划开场前 15 分钟自动退订"}

    def _auto_cancel_register(self, order: Order, cancel_at: float) -> None:
        self.runtime.scheduler.register(ActionTask(
            f"auto_cancel:{order.id}", f"{order.court_name} 自动退订", self.ops,
            self._execute_auto_cancel, order.id,
            run_at=cancel_at, active_priority=30))

    def _auto_cancel_remove(self, order_id: str) -> None:
        """注销计划并删除持久化记录；真实订单保持不变。"""
        self.runtime.scheduler.stop(f"auto_cancel:{order_id}")
        config.write_config(config.ConfigWrite(
            config.AUTO_CANCEL_SECTION, order_id, None))

    async def _execute_auto_cancel(self, due_at: float, order_id: str) -> dict:
        """定时任务入口：执行原有的取消 Operation，并清理本次一次性计划。"""
        result = await self.ops.cancel_order(due_at, order_id)
        if result is SKIPPED:
            return result
        config.write_config(config.ConfigWrite(config.AUTO_CANCEL_SECTION, order_id, None))
        log.log(logging.INFO if result.get("ok") else logging.WARNING,
                "[退订] 订单 %s 自动退订%s：%s", order_id,
                "成功" if result.get("ok") else "失败", result.get("msg", ""))
        return result

    async def _restore_auto_cancel(self) -> None:
        """启动恢复：用真实订单列表对齐计划；过期或已失效的清理，不补发取消请求。"""
        if not self.runtime.config.auto_cancel or not self.runtime.venues:
            return
        try:
            await self.ops._read_orders()
        except Exception as exc:
            # 订单未知不等于已取消：保留计划，用户刷新订单后由 _sync_auto_cancel 补齐。
            log.warning("[退订] 启动时订单查询失败，保留自动退订计划：%s", exc)
            return
        self._sync_auto_cancel()
        log.info("[退订] 已恢复 %d 条自动退订计划",
                 sum(1 for order_id in self.runtime.config.auto_cancel
                     if self.runtime.scheduler.registered(f"auto_cancel:{order_id}")))

    # ── lifecycle ──────────────────────────────────────────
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
        await self.runtime.scheduler.start()
        await self._restore_auto_cancel()

    async def stop(self):
        await self.runtime.scheduler.shutdown()
        await self.ops.shutdown()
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
                    await self._daily_restart()
                last_today = today
            except Exception as exc:
                log.warning("配置/日期监听异常: %s", exc)
            await asyncio.sleep(poll)

    async def _daily_restart(self) -> None:
        for venue in self.runtime.venues:
            auto = self.runtime.config.auto(venue)
            if not auto.daily_restart:
                log.info("[系统] %s 跨天自动启动已关闭",
                         self.runtime.venue_label(venue))
                continue
            if self.runtime.scheduler.registered(f"auto:{venue}"):
                log.info("[系统] %s 自动任务仍在运行，跨天不重复启动",
                         self.runtime.venue_label(venue))
                continue
            log.info("[系统] %s 日期已更新，自动启动新一天的全自动模式",
                     self.runtime.venue_label(venue))
            result = await self.start_auto(venue)
            if not result.get("ok"):
                log.warning("[系统] %s 每日全自动启动失败: %s",
                            self.runtime.venue_label(venue), result.get("msg", ""))

    async def start_auto(self, venue: str) -> dict:
        """创建并注册全自动任务；计划快照在启动时冻结。"""
        gym = self.runtime.venue(venue)
        if not self.runtime.token:
            return {"ok": False, "msg": "未配置 token"}
        existing = self.runtime.scheduler.get(f"auto:{venue}")
        if existing is not None:
            if existing.stop_requested:
                # 旧任务尚未注销：返回停止中，避免与安全退出中的任务共用同一 ID。
                return {"ok": False, "msg": f"{gym.label} 自动模式正在停止，请稍候"}
            return {"ok": False, "msg": f"{gym.label} 自动模式已在运行"}
        auto = self.runtime.config.auto(venue)
        target = auto.target
        court = gym.court_by_id(target.court_id) if target.selected else None
        if court is None:
            return {"ok": False,
                    "msg": f"{gym.label} 请选择一个目标场地（court_no）后再启动"}
        state = self.runtime.state(venue).auto
        state.phase = "init"
        state.msg = "初始化"
        state.applied = []
        state.plan = AutoPlan(
            venue=venue, venue_name=gym.name, target=target,
            date=self.runtime.target_date(venue),
            trigger_at=auto.trigger_at, court_no=court.no, court_name=court.name)
        self.runtime.scheduler.register(AutoTask(self.runtime, self.ops, state.plan))
        return {"ok": True}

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
            # 等待期间有其他事件（如日志）时，结束时补发一次最新状态。
            published = self.runtime.bus.seq
            await asyncio.sleep(1)
            if self.runtime.bus.seq > published:
                await self.runtime.bus.publish("jobs", self.job_states())

    def _publish_credential(self) -> None:
        self.runtime.token = self.credentials.token
        if self.sync_required():
            asyncio.ensure_future(self.request_sync(automatic=True))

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
        if self.ready or self.credentials.credential is not None:
            # 已有完整凭证：直接生成业务配置（已就绪时 request_sync 立即返回）。
            log.info("[初始化] 已有完整凭证，直接生成业务配置")
            outcome = await self.request_sync(automatic=True)
            if not outcome.get("ok"):
                log.warning("[初始化] 自动生成业务配置失败：%s；"
                            "可在页面点击「同步配置」重试", outcome.get("msg", ""))
            return
        log.info("[初始化] 尚无业务配置，自动获取 Token")
        # 只发起一次刷新：采集端窗口操作不会因为 Server 重连而重来，失败原因已在
        # 刷新结果中说明，用户可以在页面点击「自动获取 Token」重试。
        result = await self.ops.refresh_token(time.time())
        if result is SKIPPED or not result.get("ok"):
            log.warning("[初始化] 自动获取 Token 失败：%s；"
                        "请在页面点击「自动获取 Token」重试",
                        "操作已跳过" if result is SKIPPED else result.get("msg", ""))
            return
        await self.request_sync(automatic=True)

    # ── token ───────────────────────────────────────────────
    async def _refresh_token_once(self) -> RefreshOutcome:
        """Operations 唯一的实际 Token 获取：向采集端请求一次刷新。"""
        if not self.link.config.configured:
            return {"ok": False, "msg": "config.toml 未配置采集端（[device] host）"}
        return await self.link.request_refresh()

    async def system_state(self) -> dict:
        return self._system()

    # ── configuration sync ─────────────────────────────────
    def sync_required(self) -> bool:
        """是否需要生成业务配置：还没有完整配置，或配置不属于当前凭证账号。"""
        return self.credentials.credential is not None and not self.ready

    async def request_sync(self, automatic: bool = False) -> dict:
        """请求同步配置：只允许一个在途任务，未同步过时自动初始化也会调用它。"""
        task = self._config_task
        if task is None or task.done():
            if automatic and not self.sync_required():
                return {"ok": True, "msg": "配置已就绪"}
            task = asyncio.create_task(self.sync_config(), name="config-sync")
            self._config_task = task
        # shield：调用方取消（如页面断开）不会取消共享的同步任务。
        return await asyncio.shield(task)

    async def sync_config(self) -> dict:
        """唯一的配置同步入口：用完整凭证查询场馆与场地，生成 config.toml 并重新加载。"""
        credential = self.credentials.credential
        if credential is None:
            return {"ok": False, "msg": "尚未取得完整凭证：请先自动获取 Token"}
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
        if outcome["ok"]:
            self.reload_config(force=True)
            await self.runtime.bus.publish("config.updated", self.public_config())
        await self.runtime.bus.publish("system.updated", self._system())
        return outcome

    async def _collect_config(self, credential: Credential) -> dict:
        user_id = credential.user.id
        if self.runtime.venues and self.runtime.config.user.id != user_id:
            # 账号在运行期间固定：不支持的切换一律拒绝，也不改动现有配置。
            return self._setup_failed(
                f"凭证账号 {user_id} 与当前配置账号 {self.runtime.config.user.id} 不一致；"
                f"请使用原账号的凭证，或重新初始化后重启服务")
        path = paths.config_path(paths.data_dir())
        try:
            # 场馆与场地查询走统一鉴权入口：鉴权失败由 Operations 恢复凭证并重发一次。
            await setup.sync_config(credential, path, self.ops.authenticated_request)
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
