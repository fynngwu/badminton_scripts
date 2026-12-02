"""config.toml 解析、原子写入与运行态装配。

文件是配置的唯一权威。TOML 使用 court_no/slot_start/slot_end/save_order_at，
程序内部统一使用 ReservationTarget 与 trigger_at，转换只发生在解析与写入边界。
采集端地址 [device] 属于配置文件中的外部输入，在解析时集中校验。
"""
from __future__ import annotations

import json
import logging
import os
import re
import socket
import tomllib
from dataclasses import dataclass
from pathlib import Path

from server import paths
from server.structures.common import ReservationTarget
from server.structures.config import WATCH_MIN_INTERVAL, AutoConfig, Config, User, WatchConfig
from server.structures.state import Runtime
from server.structures.venue import Court, Venue
from server.utils.timefmt import hhmm, hm_minutes


log = logging.getLogger("court")


DEFAULT_SLOTS = {"badminton": ("19:30", "21:30"), "tennis": ("13:00", "14:30")}
# 每个运动类别只有图标是默认数据：场馆 ID 与名称一律来自生成的配置文件。
DEFAULT_ICONS = {"badminton": "🏸", "tennis": "🎾"}
VENUE_CATEGORIES = tuple(DEFAULT_ICONS)
DEFAULT_DEVICE_PORT = 8766
AUTO_CANCEL_SECTION = "auto_cancel"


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
        daily_restart=bool(daily) if daily is not None else key == "badminton")


def parse_watch(block: dict, key: str, courts: dict[str, Court]) -> WatchConfig:
    """[venues.key.watch]：缺省为周二、周四 + 全部场地 + 18:00–20:00 起 2 小时。"""
    raw = block.get("watch") if isinstance(block.get("watch"), dict) else {}
    where = f"[venues.{key}.watch]"
    try:
        weekdays = tuple(sorted({int(day) for day in raw.get("weekdays", (1, 3))}))
        selected = tuple(str(no) for no in raw.get("courts", courts))
        duration = int(raw.get("duration", 120))
        interval = float(raw.get("interval", WATCH_MIN_INTERVAL))
    except (TypeError, ValueError):
        raise ValueError(f"{where} 字段格式错误：{raw!r}") from None
    begin = hm_minutes(str(raw.get("start") or "18:00"))
    finish = hm_minutes(str(raw.get("end") or "20:00"))
    problems = []
    if not weekdays or any(not 0 <= day <= 6 for day in weekdays):
        problems.append(f"{where} 至少选择一个星期（0-6）")
    unknown = [no for no in selected if no not in courts]
    if not selected or unknown:
        problems.append(f"{where} 至少选择一个有效场地"
                        + (f"，未配置：{'、'.join(unknown)}" if unknown else ""))
    if begin is None or finish is None or begin > finish:
        problems.append(f"{where} start / end 需要是 HH:MM 且 start <= end")
    if duration <= 0:
        problems.append(f"{where} duration 需要是正整数分钟")
    if interval < WATCH_MIN_INTERVAL:
        problems.append(f"{where} interval 不能小于 {WATCH_MIN_INTERVAL:g} 秒")
    if problems:
        raise ValueError("；".join(problems))
    return WatchConfig(weekdays, selected,
                       hhmm(begin), hhmm(finish), duration, interval)


@dataclass(frozen=True)
class DeviceConfig:
    """采集端（Windows）的固定 Tailscale 地址；主服务主动连接它。

        只保存建立连接所需的信息：采集端的数据目录属于 Windows 本机，
        主服务既不能访问也不需要知道。
    """

    host: str = ""
    port: int = DEFAULT_DEVICE_PORT

    @property
    def url(self) -> str:
        return f"ws://{self.host}:{self.port}/device"

    @property
    def configured(self) -> bool:
        return bool(self.host)


def parse_device(raw: dict | None) -> DeviceConfig:
    raw = raw if isinstance(raw, dict) else {}
    host = str(raw.get("host") or "").strip()
    try:
        port = int(raw.get("port") or DEFAULT_DEVICE_PORT)
    except (TypeError, ValueError):
        raise ValueError(f"[device] port 不是整数：{raw.get('port')!r}") from None
    # 任何字段都无法正确使用时直接报错，不要等首次获取 Token 才发现配置错误。
    if raw.get("data_dir"):
        log.warning("[device] data_dir 已不再使用，可以删除；主服务只需要 host 与 port")
    if host:
        if not 1 <= port <= 65535:
            raise ValueError(f"[device] port 超出范围：{port}")
        try:
            socket.getaddrinfo(host, port, socket.AF_INET, socket.SOCK_STREAM)
        except OSError:
            raise ValueError(f"[device] host 不是有效的 IPv4 地址或主机名：{host!r}") from None
    return DeviceConfig(host, port)


def validate_config(data: dict) -> None:
    """校验 config.toml 的结构；由 Server 自动生成的配置总是完整的。

        首次启动时文件可以不存在、为空，或只有 [device]；自动获得凭证并生成业务
        配置后，[user] 与 [venues.*] 必须同时完整。
    """
    data = data or {}
    user = data.get("user") or {}
    venues = data.get("venues") or {}
    if not user and not venues:
        return
    if not venues:
        raise ValueError("config.toml 已写入 [user] 但缺少 [venues.*]；请重新同步配置")
    missing = [key for key in ("id", "customer_id") if not str(user.get(key) or "").strip()]
    if missing:
        raise ValueError(f"[user] 缺少 {', '.join(missing)}；请重新同步配置或手工补全")
    for key, block in venues.items():
        if key not in VENUE_CATEGORIES:
            continue
        block = block if isinstance(block, dict) else {}
        if not str(block.get("id") or "").strip():
            raise ValueError(f"[venues.{key}] 缺少场馆 id")
        if not block.get("courts"):
            raise ValueError(f"[venues.{key}.courts] 没有配置任何场地")


def parse_config(data: dict) -> tuple[Config, dict[str, Venue]]:
    """config.toml → 运行态；场馆 ID、名称、图标与场地全部取自文件。"""
    data = data or {}
    venues_raw = data.get("venues")
    if not isinstance(venues_raw, dict) or not venues_raw:
        raise ValueError("config.toml 缺少 [venues.*] 多场馆结构")
    user_raw = data.get("user") or {}
    raw_cancel = data.get("auto_cancel") if isinstance(data.get("auto_cancel"), dict) else {}
    config = Config(user=User(
        id=str(user_raw.get("id") or ""),
        customer_id=str(user_raw.get("customer_id") or ""),
        name=str(user_raw.get("name") or ""),
        tel=str(user_raw.get("tel") or "")),
        auto_cancel={str(order_id): float(at) for order_id, at in raw_cancel.items()})
    venues: dict[str, Venue] = {}
    for key, block in venues_raw.items():
        if key not in VENUE_CATEGORIES:
            continue
        block = block if isinstance(block, dict) else {}
        try:
            offset = max(0, min(2, int(block.get("offset_days", 1))))
        except (TypeError, ValueError):
            offset = 1
        venue_id = str(block.get("id") or "")
        if not venue_id:
            raise ValueError(f"[venues.{key}] 缺少场馆 id")
        courts = _courts(block.get("courts"), category=key)
        config.offset_days[key] = offset
        config.auto_configs[key] = _auto(key, block.get("auto"), courts, venue_id)
        config.watch_configs[key] = parse_watch(block, key, courts)
        venues[key] = Venue(
            category=key, id=venue_id,
            name=str(block.get("name") or ""),
            icon=str(block.get("icon") or DEFAULT_ICONS[key]),
            courts=courts)
    if not venues:
        raise ValueError("config.toml 中没有可用场馆")
    return config, venues


def carry_venues(previous: dict[str, Venue], current: dict[str, Venue]) -> None:
    """热重载时按场馆 ID + 场地 ID 继承查询数据与预约规则。"""
    for key, venue in current.items():
        old = previous.get(key)
        if old is None or old.id != venue.id:
            continue
        venue.rules = old.rules
        for no, court in venue.courts.items():
            old_court = old.courts.get(no)
            if old_court and old_court.id == court.id:
                court.availability = old_court.availability


def assign_runtime(runtime: Runtime, config: Config,
                   venues: dict[str, Venue]) -> None:
    """整棵归属树一次替换，不逐字段修改运行中的配置。"""
    carry_venues(runtime.venues, venues)
    runtime.config = config
    runtime.venues = venues


def _config_path(path: Path | None = None) -> Path:
    return path or paths.config_path(paths.data_dir())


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


@dataclass
class ConfigWrite:
    """One read-modify-write change to a config.toml table."""

    section: str
    key: str
    value: object

    def apply(self, lines: list[str]) -> list[str]:
        if isinstance(self.value, dict):
            return self._apply_table(lines)
        if self.value is None:
            return self._remove(lines)
        if isinstance(self.value, bool):
            rendered = f"{self.key} = {'true' if self.value else 'false'}"
        elif isinstance(self.value, int):
            rendered = f"{self.key} = {self.value}"
        else:
            rendered = f"{self.key} = {_quote(self.value)}"
        if self.section == AUTO_CANCEL_SECTION:
            # 订单 ID 一律加引号：纯数字键会被 TOML 解析成整数键。
            rendered = f"{json.dumps(self.key)} = {float(self.value):g}"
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

    def _remove(self, lines: list[str]) -> list[str]:
        """删除表内一行：用于撤销已完成或用户关闭的计划。"""
        try:
            start, end = _section_bounds(lines, self.section)
        except RuntimeError:
            return lines
        key = re.escape(self.key)
        # auto_cancel 的键写成带引号的字符串键，匹配时要同时接受裸键与引号键。
        pattern = re.compile(rf'^\s*(?:{key}|"{key}")\s*=')
        body = [line for line in lines[start:end] if not pattern.match(line)]
        if not any(line.strip() and not line.lstrip().startswith("#") for line in body):
            # 最后一个键被删除时整张表一并移除（含表头与前后空行），不留下空节。
            head = start - 1
            while head > 0 and not lines[head - 1].strip():
                head -= 1
            return lines[:head] + lines[end:]
        return lines[:start] + body + lines[end:]

    def _apply_table(self, lines: list[str]) -> list[str]:
        """整段替换 [section.key] 子表：已存在则整体重写，否则追加到文件末尾。"""
        header = f"{self.section}.{self.key}"
        rendered = [f"[{header}]"] + [f"{name} = {json.dumps(value, ensure_ascii=False)}"
                                      for name, value in self.value.items()]
        try:
            start, end = _section_bounds(lines, header)
        except RuntimeError:
            return lines + ["", *rendered]
        return lines[:start - 1] + rendered + lines[end:]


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


def read_existing_config(path: Path | None = None) -> dict:
    """重新生成配置时的基线；文件不存在或为空时返回空字典（首次初始化）。"""
    path = _config_path(path)
    if not path.is_file():
        return {}
    text = path.read_text(encoding="utf-8")
    return tomllib.loads(text) if text.strip() else {}


def write_config_atomically(text: str, path: Path | None = None) -> None:
    """整份替换配置：先解析校验，再写临时文件并原子替换；文件不存在时首次创建。

        解析失败或写入失败都会抛出异常，原文件保持不变。
    """
    if not tomllib.loads(text):
        raise RuntimeError("config.toml 写入内容无法解析，已放弃写入")
    path = _config_path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + f".tmp-{os.getpid()}")
    try:
        tmp.write_text(text, encoding="utf-8")
        try:
            os.replace(tmp, path)
        except PermissionError as exc:
            raise RuntimeError(
                "config.toml 正被其他程序占用，请关闭正在编辑它的程序后重试") from exc
    finally:
        tmp.unlink(missing_ok=True)
