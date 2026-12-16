"""config.toml 的解析、校验、同步和原子写入。"""
from __future__ import annotations

import logging
import math
import os
import re
import tomllib
from collections.abc import Callable
from copy import deepcopy
from dataclasses import asdict
from datetime import date, datetime, timedelta
from hashlib import sha256
from pathlib import Path
from tempfile import NamedTemporaryFile

import tomli_w
from protocol.messages import Credential, UserInfo

from server.core.http import DEFAULT_IMPERSONATE, IMPERSONATE_OPTIONS
from server.data.models import (
    WATCH_MIN_INTERVAL, AutoConfig, Court, ReservationTarget, Result, ResultStatus, Venue, WatchConfig,
)
from server.data.store import Store
from server.utils.time import hhmm, hm_minutes

log = logging.getLogger("court")
DEFAULT_DEVICE_PORT = 8766
ICONS = {"badminton": "🏸", "tennis": "🎾"}
DEFAULT_SLOTS = {"badminton": ("19:30", "21:30"), "tennis": ("13:00", "14:30")}
VENUE_NAMES = {"润杨羽毛球馆": "badminton", "欣园网球场": "tennis"}
COURT_NAME = re.compile(r"\s*(?:(\d{1,3})\s*号场|练习场\s*([A-Z])\s*场)\s*")
MANUAL_FIELDS = ("token", "issued_at", "issued_for")


def read_toml(path: Path) -> dict:
    return tomllib.loads(path.read_text(encoding="utf-8")) if path.exists() else {}


def device_address(data: dict) -> tuple[str, int]:
    raw = data.get("device", {})
    host, port = str(raw.get("host") or "").strip(), int(raw.get("port", DEFAULT_DEVICE_PORT))
    if not 1 <= port <= 65535 or (host and not re.fullmatch(r"[\w.-]+", host, re.ASCII)):
        raise ValueError("[device] 需要有效的主机名或 IPv4 地址及端口")
    return host, port


def parse_watch(raw: dict, venue: Venue) -> WatchConfig:
    # 旧版可能将 watch 写成单个值，沿用默认配置。
    raw = raw if isinstance(raw, dict) else {}
    weekdays = tuple(sorted({int(day) for day in raw.get("weekdays", (1, 3))}))
    courts = tuple(dict.fromkeys(str(no) for no in raw.get("courts", venue.courts)))
    begin, end = (hm_minutes(str(raw.get(key) or default))
                  for key, default in (("start", "18:00"), ("end", "20:00")))
    duration, interval = int(raw.get("duration", 120)), float(raw.get("interval", WATCH_MIN_INTERVAL))
    where = f"[venues.{venue.category}.watch]"
    if not weekdays or any(not 0 <= day <= 6 for day in weekdays):
        raise ValueError(f"{where} 至少选择一个星期（0–6）")
    if not courts or any(no not in venue.courts for no in courts):
        raise ValueError(f"{where} 请只选择已配置的场地")
    if begin is None or end is None or not 0 <= begin <= end <= 1440:
        raise ValueError(f"{where} start / end 需要是 HH:MM 且 start <= end")
    if duration <= 0 or not math.isfinite(interval) or interval < WATCH_MIN_INTERVAL:
        raise ValueError(f"{where} 时长必须大于零，间隔至少 {WATCH_MIN_INTERVAL:g} 秒")
    return WatchConfig(weekdays, courts, hhmm(begin), hhmm(end), duration, interval)


def parse_auto(raw: dict, venue: Venue) -> AutoConfig:
    default_start, default_end = DEFAULT_SLOTS[venue.category]
    start = str(raw.get("slot_start") or default_start).strip()
    end = str(raw.get("slot_end") or default_end).strip()
    trigger = str(raw.get("save_order_at") or "20:00:04").strip()
    begin, finish = hm_minutes(start), hm_minutes(end)
    if begin is None or finish is None or not 0 <= begin < finish <= 1440:
        raise ValueError(f"{venue.label} 预约时段无效：结束时间必须晚于开始时间")
    if not re.fullmatch(r"\d\d:\d\d:\d\d(?:\.\d{1,6})?", trigger):
        raise ValueError(f"{venue.label} 触发时刻格式应为 HH:MM:SS")
    try:
        datetime.strptime(trigger, "%H:%M:%S.%f" if "." in trigger else "%H:%M:%S")
    except ValueError:
        raise ValueError(f"{venue.label} 触发时刻无效") from None
    court = venue.court(str(raw.get("court_no") or "").strip())
    target = ReservationTarget(venue.id, court.id if court else "", hhmm(begin), hhmm(finish))
    return AutoConfig(target, trigger, bool(raw.get("daily_restart", venue.category == "badminton")))


def parse(data: dict):
    host, port = device_address(data)
    raw_user = data.get("user") or {}
    raw_venues = data.get("venues") or {}
    user = None
    if raw_user or raw_venues:
        fields = [str(raw_user.get(key) or "").strip() for key in ("id", "customer_id", "name", "tel")]
        if not all(fields[:2]) or not raw_venues:
            raise ValueError("config.toml 需要完整的 [user] 账号标识与 [venues.*] 配置")
        user = UserInfo(*fields)
    venues, autos, watches, offsets = {}, {}, {}, {}
    for key, icon in ICONS.items():
        if key not in raw_venues:
            continue
        raw = raw_venues[key]
        courts = {}
        for number, court_id in (raw.get("courts") or {}).items():
            number = number.strip()
            no = str(int(number)) if number.isdigit() else number.upper()
            if re.fullmatch(r"\d{1,3}|[A-Z]", no) and str(court_id).strip():
                name = f"练习场{no}场" if key == "tennis" and no in ("A", "B") else f"{no}号场"
                courts[no] = Court(str(court_id).strip(), no, name)
        court_order = sorted(courts, key=lambda no: (not no.isdigit(), int(no) if no.isdigit() else no))
        court_map = {no: courts[no] for no in court_order}
        venue_id = str(raw.get("id") or "").strip()
        if not venue_id or not court_map:
            raise ValueError(f"[venues.{key}] 需要场馆 id 和至少一个有效场地")
        venue = Venue(key, venue_id, str(raw.get("name") or ""), str(raw.get("icon") or icon), court_map)
        venues[key] = venue
        offsets[key] = max(0, min(2, int(raw.get("offset_days", 1))))
        autos[key] = parse_auto(raw.get("auto") or {}, venue)
        watches[key] = parse_watch(raw.get("watch", {}), venue)
    if raw_venues and not venues:
        raise ValueError("config.toml 中没有可用的场馆")
    plans = {str(key): int(at) for key, at in (data.get("auto_cancel") or {}).items()}
    return user, venues, autos, watches, offsets, plans, host, port


class Config:
    def __init__(self, path: Path, store: Store):
        self.path, self.store = path, store
        self._raw = {}
        self.user: UserInfo | None = None
        self.autos: dict[str, AutoConfig] = {}
        self.watches: dict[str, WatchConfig] = {}
        self.offsets: dict[str, int] = {}
        self.auto_cancel: dict[str, int] = {}
        self.impersonate = DEFAULT_IMPERSONATE
        self.device_url = ""
        self.sync_error = ""
        self.on_change: Callable[[], None] | None = None

    def _apply(self, data: dict, parsed) -> None:
        (self.user, venues, self.autos, self.watches, self.offsets,
         self.auto_cancel, host, port) = parsed
        impersonate = str((data.get("http") or {}).get("impersonate") or DEFAULT_IMPERSONATE)
        if impersonate not in IMPERSONATE_OPTIONS:
            raise ValueError(f"[http] impersonate 无效：{impersonate}")
        self.impersonate = impersonate
        self.device_url = f"ws://{host}:{port}/device" if host else ""
        self._raw = data
        for key, venue in venues.items():
            old = self.store.venues.get(key)
            if old and old.id == venue.id:
                venue.rules = old.rules
                if (old.name, old.icon, old.courts) == (venue.name, venue.icon, venue.courts):
                    venues[key] = old
        self.store.venues.clear()
        self.store.venues.update(venues)
        self.store.changed()
        if self.on_change is not None:
            self.on_change()

    def load(self, *, expected_user: UserInfo | None = None) -> tuple[str, str]:
        data = read_toml(self.path)
        manual = data.get("order", {})
        token = str(manual.pop("token", "") or "").strip()
        issued_at = str(manual.pop("issued_at", "") or "")
        issued_for = str(manual.pop("issued_for", "") or "")
        if not token or sha256(token.encode()).hexdigest() != issued_for:
            issued_at = ""
        parsed = parse(data)
        user = parsed[0]
        if expected_user and (not user or (user.id, user.customer_id) !=
                              (expected_user.id, expected_user.customer_id)):
            raise ValueError("重载配置会更换或移除当前账号，请使用原账号的配置")
        self._apply(data, parsed)
        return token, issued_at

    def save(self, data: dict, *, manual: Credential | None = None) -> None:
        parsed = parse(data)
        saved = read_toml(self.path).get("order", {}) if manual is None else {
            "token": manual.token, "issued_at": manual.issued_at,
            "issued_for": sha256(manual.token.encode()).hexdigest(),
        }
        order = {key: value for key, value in data.get("order", {}).items() if key not in MANUAL_FIELDS}
        secrets = {key: saved[key] for key in MANUAL_FIELDS if key in saved}
        text = tomli_w.dumps({**data, "order": {**order, **secrets}})
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with NamedTemporaryFile(mode="w", encoding="utf-8", dir=self.path.parent, delete=False) as file:
            temp = Path(file.name)
            try:
                file.write(text)
                file.close()
                os.replace(temp, self.path)
            finally:
                temp.unlink(missing_ok=True)
        self._apply({**data, "order": order}, parsed)

    def update(self, venue: str, changes: dict, *, manual: Credential | None = None) -> None:
        data = deepcopy(self._raw)
        if changes:
            raw = data["venues"][venue]
            for key, value in changes.items():
                if key in ("offset_days", "watch"):
                    raw[key] = value
                else:
                    raw.setdefault("auto", {})[key] = value
        self.save(data, manual=manual)

    @property
    def auto_update(self) -> bool:
        return self._raw.get("update", {}).get("auto", True)

    def save_auto_update(self, enabled: bool) -> None:
        self.save({**self._raw, "update": {**self._raw.get("update", {}), "auto": enabled}})

    def save_auto_cancel(self, plans: dict[str, int]) -> None:
        self.save({**self._raw, "auto_cancel": plans})

    def save_impersonate(self, impersonate: str) -> None:
        if impersonate not in IMPERSONATE_OPTIONS:
            raise ValueError(f"[http] impersonate 无效：{impersonate}")
        self.save({**self._raw, "http": {**self._raw.get("http", {}), "impersonate": impersonate}})

    def auto(self, key: str) -> AutoConfig:
        return self.autos[key]

    def target_date(self, key: str) -> str:
        return (date.today() + timedelta(days=self.offsets[key])).isoformat()

    def snapshot(self) -> dict:
        return {
            key: {
                "category": key, "id": venue.id, "name": venue.name, "icon": venue.icon,
                "offset_days": self.offsets[key], "target_date": self.target_date(key),
                "supports_leak": True, "courts": {no: court.name for no, court in venue.courts.items()},
                "auto": {"slot_start": auto.target.start, "slot_end": auto.target.end,
                         "save_order_at": auto.trigger_at, "court_no": venue.no_by_id(auto.target.court_id),
                         "daily_restart": auto.daily_restart},
                "watch": asdict(self.watches[key]), "rules": venue.booking_rules().to_dict(),
                "rules_known": venue.rules is not None,
            }
            for key, venue in self.store.venues.items() for auto in (self.autos[key],)
        }

    async def sync(self, user: UserInfo, list_venues, list_courts) -> Result:
        result = await list_venues()
        if not result.ok:
            return result
        choices = {}
        for record in result.data:
            name = str(record.get("name") or "").strip()
            category = VENUE_NAMES.get(name)
            if category and str(record.get("status")) == "1":
                venue_id = str(record["id"])
                found = await list_courts(venue_id)
                if not found.ok:
                    return found
                courts = {}
                for court in found.data:
                    match = COURT_NAME.fullmatch(str(court.get("name") or ""))
                    if str(court.get("status")) == "1" and match and court.get("id"):
                        number, practice = match.groups()
                        courts[str(int(number)) if number else practice] = str(court["id"])
                if courts:
                    choices.setdefault(category, []).append({"id": venue_id, "name": name, "courts": courts})
        if not choices:
            return Result(ResultStatus.REJECTED, "账号没有可预约的羽毛球或网球场馆")
        previous = self._raw.get("venues", {})
        venues = {}
        for key, records in choices.items():
            old = previous.get(key, {})
            record = next((item for item in records if item["id"] == str(old.get("id"))), None)
            if record is None and len(records) != 1:
                return Result(ResultStatus.REJECTED, f"发现多个 {key} 场馆，请在 config.toml 填写场馆 ID")
            prefs = {"daily_restart": False, **(old.get("auto") or {})}
            venues[key] = {**old, **(record or records[0]), "auto": prefs}
        self.save({**self._raw, "user": asdict(user), "venues": venues})
        log.info("[配置] 场馆和场地同步成功")
        return Result(ResultStatus.SUCCESS, "配置同步成功")
