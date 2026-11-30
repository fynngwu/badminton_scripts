"""config.toml 的类型化视图与原子写入。

    文件是配置的唯一权威。解析是纯函数；写入按 读 -> 改 -> 解析校验 -> 原子替换，
    失败时旧文件保持不变。
"""
from __future__ import annotations

import os
import re
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

from server.structures.court import Court


DEFAULT_SLOTS = {"badminton": ("19:30", "21:30"), "tennis": ("13:00", "14:30")}
@dataclass(frozen=True)
class AutoConfig:
    slot_start: str = "19:30"
    slot_end: str = "21:30"
    save_order_at: str = "20:00:04"
    court_no: str = ""
    daily_restart: bool = True


@dataclass(frozen=True)
class VenueConfig:
    category: str = ""
    id: str = ""
    name: str = ""
    icon: str = ""
    offset_days: int = 1
    courts: tuple[Court, ...] = ()
    auto: AutoConfig = field(default_factory=AutoConfig)

    @property
    def label(self) -> str:
        return f"[{self.name}]" if self.name else f"[{self.category}]"

    def court(self, no: str) -> Court | None:
        no = str(no)
        return next((c for c in self.courts if c.no == no), None)

    @property
    def supports_leak(self) -> bool:
        return self.category == "badminton"


@dataclass(frozen=True)
class Config:
    user_id: str = ""
    customer_id: str = ""
    customer_name: str = ""
    customer_tel: str = ""
    venues: dict[str, VenueConfig] = field(default_factory=dict)

    def gym(self, key: str) -> VenueConfig:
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


def _courts(items, *, category: str) -> tuple[Court, ...]:
    courts = []
    for raw_no, raw_id in (items or {}).items():
        no = key_of(raw_no)
        court_id = str(raw_id or "").strip()
        if not no or not court_id or not re.fullmatch(r"\d{1,3}|[A-Z]", no):
            continue
        courts.append(Court(no=no, id=court_id, name=name_for(category, no)))
    return tuple(sorted(courts, key=lambda c: court_order(c.no)))


def _auto(key: str, raw: dict | None, courts: tuple[Court, ...]) -> AutoConfig:
    raw = raw if isinstance(raw, dict) else {}
    start, end = DEFAULT_SLOTS[key]
    court_no = raw.get("court_no")
    court_no = "" if court_no is None else str(court_no).strip()
    if court_no and court_no not in {c.no for c in courts}:
        court_no = ""
    daily = raw.get("daily_restart")
    return AutoConfig(
        slot_start=str(raw.get("slot_start") or start),
        slot_end=str(raw.get("slot_end") or end),
        save_order_at=str(raw.get("save_order_at") or "20:00:04"),
        court_no=court_no,
        daily_restart=bool(daily) if daily is not None else key == "badminton",
    )


def _gym(key: str, data: dict | None, *, offset_days: int,
         courts: tuple[Court, ...] | None = None) -> VenueConfig:
    block = data if isinstance(data, dict) else {}
    defaults = DEFAULT_VENUES[key]
    gym_courts = (_courts(block.get("courts"), category=key) if courts is None
                  else courts)
    try:
        offset = max(0, min(2, int(block.get("offset_days", offset_days))))
    except (TypeError, ValueError):
        offset = max(0, min(2, int(offset_days)))
    return VenueConfig(category=key, id=str(block.get("id") or defaults["id"]),
                       name=str(block.get("name") or defaults["name"]),
                       icon=str(block.get("icon") or defaults["icon"]),
                       offset_days=offset, courts=gym_courts,
                       auto=_auto(key, block.get("auto"), gym_courts))


def parse_config(data: dict) -> Config:
    data = data or {}
    venues_raw = data.get("venues")
    if not isinstance(venues_raw, dict) or not venues_raw:
        raise ValueError("config.toml 缺少 [venues.*] 多场馆结构")
    user = data.get("user") or {}
    venues: dict[str, VenueConfig] = {}
    for key, block in venues_raw.items():
        if key not in VENUE_CATEGORIES:
            continue
        offset = (block.get("offset_days", 1)
                  if isinstance(block, dict) and block.get("offset_days") is not None
                  else 1)
        venues[key] = _gym(key, block, offset_days=int(offset))
    if not venues:
        raise ValueError("config.toml 中没有可用场馆")
    return Config(
        user_id=str(user.get("id") or ""),
        customer_id=str(user.get("customer_id") or ""),
        customer_name=str(user.get("name") or ""),
        customer_tel=str(user.get("tel") or ""),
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
