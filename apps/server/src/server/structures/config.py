"""config.toml 的类型化视图与原子写入。

    文件是配置的唯一权威。TOML 使用 court_no / slot_start / slot_end / save_order_at，
    程序内部统一使用 ReservationTarget 与 trigger_at，转换只发生在解析与写入边界。
"""
from __future__ import annotations

import os
import re
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

from server.structures.court import Court
from server.structures.order import ReservationTarget
from server.structures.user import User
from server.structures.venue import Venue


DEFAULT_SLOTS = {"badminton": ("19:30", "21:30"), "tennis": ("13:00", "14:30")}


@dataclass(frozen=True)
class AutoConfig:
    target: ReservationTarget
    trigger_at: str = "20:00:04"
    daily_restart: bool = True


@dataclass
class Config:
    user: User = field(default_factory=User)
    venues: dict[str, Venue] = field(default_factory=dict)

    def gym(self, key: str) -> Venue:
        key = str(key or "")
        try:
            return self.venues[key]
        except KeyError:
            raise KeyError(f"未知场馆 {key!r}") from None

    @property
    def primary(self) -> str:
        for key in ("badminton", "tennis"):
            if key in self.venues:
                return key
        return next(iter(self.venues), "")


ROOT = Path(__file__).resolve().parents[5]
CONFIG_PATH = ROOT / "config.toml"

DEFAULT_VENUES = {
    "badminton": {"id": "1297443858304540673", "name": "润杨羽毛球馆", "icon": "🏸"},
    "tennis": {"id": "1297442093383360513", "name": "欣园网球场", "icon": "🎾"},
}
VENUE_CATEGORIES = tuple(DEFAULT_VENUES)


def key_of(no: str) -> str:
    no = str(no).strip()
    return str(int(no)) if no.isdigit() else no.upper()


def name_for(category: str, no: str) -> str:
    if category == "tennis" and no in ("A", "B"):
        return f"练习场{no}场"
    return f"{no}号场"


def court_order(no: str):
    return (0, int(no), "") if str(no).isdigit() else (1, 0, str(no))


def _courts(items, *, category: str) -> dict[str, Court]:
    courts: dict[str, Court] = {}
    for raw_no, raw_id in (items or {}).items():
        no = key_of(raw_no)
        court_id = str(raw_id or "").strip()
        if not no or not court_id or not re.fullmatch(r"\d{1,3}|[A-Z]", no):
            continue
        courts[no] = Court(id=court_id, no=no, name=name_for(category, no))
    return dict(sorted(courts.items(), key=lambda item: court_order(item[0])))


def _auto(key: str, raw: dict | None, courts: dict[str, Court],
          venue_id: str) -> AutoConfig:
    raw = raw if isinstance(raw, dict) else {}
    slot_start, slot_end = DEFAULT_SLOTS[key]
    start = str(raw.get("slot_start") or slot_start)
    end = str(raw.get("slot_end") or slot_end)
    court_no = raw.get("court_no")
    court_no = "" if court_no is None else str(court_no).strip()
    court_id = courts[court_no].id if court_no in courts else ""
    daily = raw.get("daily_restart")
    return AutoConfig(
        target=ReservationTarget(venue_id=venue_id, court_id=court_id,
                                 start=start, end=end),
        trigger_at=str(raw.get("save_order_at") or "20:00:04"),
        daily_restart=bool(daily) if daily is not None else key == "badminton",
    )


def _venue(key: str, data: dict | None, *, offset_days: int) -> Venue:
    block = data if isinstance(data, dict) else {}
    defaults = DEFAULT_VENUES[key]
    try:
        offset = max(0, min(2, int(block.get("offset_days", offset_days))))
    except (TypeError, ValueError):
        offset = max(0, min(2, int(offset_days)))
    venue_id = str(block.get("id") or defaults["id"])
    courts = _courts(block.get("courts"), category=key)
    return Venue(category=key, id=venue_id,
                 name=str(block.get("name") or defaults["name"]),
                 icon=str(block.get("icon") or defaults["icon"]),
                 offset_days=offset, courts=courts,
                 auto=_auto(key, block.get("auto"), courts, venue_id))


def parse_config(data: dict) -> Config:
    data = data or {}
    venues_raw = data.get("venues")
    if not isinstance(venues_raw, dict) or not venues_raw:
        raise ValueError("config.toml 缺少 [venues.*] 多场馆结构")
    user = data.get("user") or {}
    venues: dict[str, Venue] = {}
    for key, block in venues_raw.items():
        if key not in VENUE_CATEGORIES:
            continue
        offset = (block.get("offset_days", 1)
                  if isinstance(block, dict) and block.get("offset_days") is not None
                  else 1)
        venues[key] = _venue(key, block, offset_days=int(offset))
    if not venues:
        raise ValueError("config.toml 中没有可用场馆")
    return Config(
        user=User(id=str(user.get("id") or ""),
                  customer_id=str(user.get("customer_id") or ""),
                  name=str(user.get("name") or ""),
                  tel=str(user.get("tel") or "")),
        venues=venues,
    )


def _config_path(path: Path | None = None) -> Path:
    return path or CONFIG_PATH


def read_config_dict(path: Path | None = None) -> dict:
    return tomllib.loads(_config_path(path).read_text(encoding="utf-8"))


def read_config_dict_text(path: Path | None = None) -> str:
    return _config_path(path).read_text(encoding="utf-8")


def _duplicate_tables(text: str) -> list[str]:
    seen: set[str] = set()
    duplicated: list[str] = []
    for line in text.splitlines():
        match = re.match(r"^\s*\[([^\[\]]+)\]\s*(#.*)?$", line)
        if not match:
            continue
        name = match.group(1).strip()
        if name in seen:
            duplicated.append(name)
        seen.add(name)
    return duplicated


def _section_bounds(lines: list[str], header: str) -> tuple[int, int]:
    match = re.compile(rf"^\s*\[{re.escape(header)}\]\s*(#.*)?$")
    for start, line in enumerate(lines):
        if match.match(line):
            end = start + 1
            while end < len(lines) and not re.match(r"^\s*\[", lines[end]):
                end += 1
            return start + 1, end
    raise RuntimeError(f"config.toml 缺少 [{header}]")


def _quote(value: str) -> str:
    return '"' + str(value).replace("\\", "\\\\").replace('"', '\\"') + '"'


def _update_config(apply, path: Path | None = None, *,
                   preserve_mtime: bool = True) -> None:
    path = _config_path(path)
    previous = path.stat()
    text = path.read_text(encoding="utf-8")
    duplicates = _duplicate_tables(text)
    if duplicates:
        raise RuntimeError(
            f"config.toml 存在重复的表头（{', '.join(duplicates)}），请先修复后再保存")
    new_text = "\n".join(apply(text.splitlines())) + "\n"
    if new_text != text:
        replace_config_file(path, new_text, previous, preserve_mtime=preserve_mtime)


def replace_config_file(path: Path, text: str, previous, *,
                        preserve_mtime: bool = True) -> None:
    if not tomllib.loads(text):
        raise RuntimeError("config.toml 写入内容无法解析，已放弃写入")
    tmp = path.with_name(path.name + f".tmp-{os.getpid()}")
    try:
        tmp.write_text(text, encoding="utf-8")
        try:
            os.replace(tmp, path)
        except PermissionError as exc:
            raise RuntimeError(
                "config.toml 正被其他程序占用，请关闭正在编辑它的程序后重试") from exc
        if preserve_mtime:
            os.utime(path, ns=(previous.st_atime_ns, previous.st_mtime_ns))
    finally:
        tmp.unlink(missing_ok=True)


class ConfigWrite:
    """One read-modify-write change to a config.toml table."""

    def __init__(self, section: str, key: str, value):
        self.section, self.key, self.value = section, key, value

    def apply(self, lines: list[str]) -> list[str]:
        if isinstance(self.value, bool):
            rendered = f"{self.key} = {'true' if self.value else 'false'}"
        elif isinstance(self.value, int):
            rendered = f"{self.key} = {self.value}"
        else:
            rendered = f"{self.key} = {_quote(self.value)}"
        try:
            start, end = _section_bounds(lines, self.section)
        except RuntimeError:
            return lines + ["", f"[{self.section}]", rendered]
        for i in range(start, end):
            if re.match(rf"^\s*{re.escape(self.key)}\s*=", lines[i]):
                lines[i] = rendered
                return lines
        pos = start
        for i in range(start, end):
            if lines[i].strip() and not lines[i].lstrip().startswith("#"):
                pos = i + 1
        lines.insert(pos, rendered)
        return lines


def write_string(section: str, key: str, value: str,
                 path: Path | None = None, *,
                 preserve_mtime: bool = True) -> None:
    _update_config(ConfigWrite(section, key, value).apply, path,
                   preserve_mtime=preserve_mtime)


def write_config(*writes: ConfigWrite, path: Path | None = None,
                 preserve_mtime: bool = True) -> None:
    def apply(lines: list[str]) -> list[str]:
        for write in writes:
            lines = write.apply(lines)
        return lines

    _update_config(apply, path, preserve_mtime=preserve_mtime)


def carry_availability(previous: Config, current: Config) -> None:
    """热重载时，场馆与场地 ID 都未变化的场地继续使用已有查询数据。"""
    for key, venue in current.venues.items():
        old = previous.venues.get(key)
        if old is None or old.id != venue.id:
            continue
        for no, court in venue.courts.items():
            old_court = old.courts.get(no)
            if old_court is not None and old_court.id == court.id:
                court.availability = old_court.availability
