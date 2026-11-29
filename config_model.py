"""配置：config.toml 解析为多场馆 Config，并提供旧版单场馆结构的迁移文本。

    纯函数，不读写全局状态；写入由 utils 负责。
"""
from __future__ import annotations

import re

from state import AutoConfig, Config, VenueConfig
from utils import Court, VENUE_CATEGORIES, tomllib_loads

# 默认场馆：ID 来自服务端场馆列表，名称与图标可在配置里覆盖。
DEFAULT_VENUES = {
    "badminton": {"id": "1297443858304540673", "name": "润杨羽毛球馆", "icon": "🏸"},
    "tennis":    {"id": "1297442093383360513", "name": "欣园网球场",   "icon": "🎾"},
}
# 旧版单场馆配置属于哪个场馆：只有润杨羽毛球馆可以继续沿用旧结构里的场地映射。
LEGACY_VENUE = "badminton"

DEFAULT_SLOTS = {"badminton": ("19:30", "21:30"), "tennis": ("13:00", "14:30")}


def venue_name(key: str, data: dict) -> str:
    return str((data.get(key) or {}).get("name") or DEFAULT_VENUES[key]["name"])


# ══════════════════════════════════════════════════════
# 解析
# ══════════════════════════════════════════════════════
def _courts(items, *, category: str) -> tuple[Court, ...]:
    courts = []
    for raw_no, raw_id in (items or {}).items():
        no = key_of(raw_no)
        court_id = str(raw_id or "").strip()
        if not no or not court_id or not re.fullmatch(r"\d{1,3}|[A-Z]", no):
            continue
        name = name_for(category, no)
        courts.append(Court(no=no, id=court_id, name=name))
    return tuple(sorted(courts, key=lambda c: court_order(c.no)))


def key_of(no: str) -> str:
    """场地编号归一：「８」不做转换，纯数字去前导零，其余大写。"""
    no = str(no).strip()
    return str(int(no)) if no.isdigit() else no.upper()


def name_for(category: str, no: str) -> str:
    """场地显示名称。

    这里只生成「默认名称」：网球 A/B 是练习场，其余都是「N号场」。
    名称随场地一起存入配置解析结果，界面与日志都读这个名称，
    不再由编号临时拼接。
    """
    if category == "tennis" and no in ("A", "B"):
        return f"练习场{no}场"
    return f"{no}号场"


def court_order(no: str):
    return (0, int(no), "") if str(no).isdigit() else (1, 0, str(no))


def _auto(key: str, raw: dict | None, courts: tuple[Court, ...]) -> AutoConfig:
    raw = raw if isinstance(raw, dict) else {}
    start, end = DEFAULT_SLOTS[key]
    court_no = raw.get("court_no")
    court_no = "" if court_no is None else str(court_no).strip()
    if court_no and court_no not in {c.no for c in courts}:
        court_no = ""     # 目标场地必须在 [courts] 里；否则视为未选择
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
    names = block.get("court_names") or {}
    gym_courts = tuple(Court(no=c.no, id=c.id,
                             name=str(names.get(c.no) or c.name))
                       for c in gym_courts)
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
    """把 config.toml 的解析结果转成 Config。旧版结构仍可解析（只含羽毛球）。"""
    data = data or {}
    user = data.get("user") or {}
    order = data.get("order") or {}

    venues: dict[str, VenueConfig] = {}
    if isinstance(data.get("venues"), dict) and data["venues"]:
        for key, block in data["venues"].items():
            if key not in VENUE_CATEGORIES:
                continue
            venues[key] = _gym(key, block,
                               offset_days=int(block.get("offset_days")
                                               if isinstance(block, dict)
                                               and block.get("offset_days") is not None
                                               else order.get("offset_days", 1)))
    else:
        # 旧版单场馆：顶层 [courts] 与 [auto]、[gym] 都属于羽毛球馆。
        legacy = {"id": (data.get("gym") or {}).get("id"),
                  "name": (data.get("gym") or {}).get("name"),
                  "auto": data.get("auto")}
        courts = _courts(data.get("courts"), category=LEGACY_VENUE)
        venues[LEGACY_VENUE] = _gym(LEGACY_VENUE, legacy,
                                    offset_days=int(order.get("offset_days", 1)),
                                    courts=courts)

    return Config(
        user_id=str(user.get("id") or ""),
        customer_id=str(user.get("customer_id") or ""),
        customer_name=str(user.get("name") or ""),
        customer_tel=str(user.get("tel") or ""),
        venues=venues,
    )


# ══════════════════════════════════════════════════════
# 迁移：旧版单场馆结构 → 多场馆结构
#
#   只移动既有的行，不重新生成：注释、用户信息、Token、场地映射与调优参数原样保留。
#   场地编号写成整数（1 = "…"）会被改成字符串，符合 v2 的编号约定。
# ══════════════════════════════════════════════════════
_TABLE_RE = re.compile(r"^\s*\[\[?.+?\]\]?\s*(#.*)?$")
_IDENT_RE = re.compile(r"^[A-Za-z0-9_-]+$")


def migrate_text(text: str) -> str | None:
    """返回迁移后的文本；不是旧版结构、或旧配置不属于羽毛球馆时返回 None。"""
    try:
        data = tomllib_loads(text)
    except Exception:
        return None
    if "courts" not in data and "auto" not in data and "gym" not in data:
        return None          # 已经是多场馆结构
    gym = data.get("gym") or {}
    if not _has_header(text, "auto"):
        return None          # 缺表头无法原位迁移，交由用户手工处理
    if str(gym.get("id") or "") not in ("", DEFAULT_VENUES["badminton"]["id"]):
        return None

    raw = text.splitlines()
    header = _section_header(raw)
    header_len = len(header)
    while header_len and not raw[header_len - 1].strip():
        header_len -= 1
    _, body, tuning, others = _split_sections(raw[header_len:])
    result: list[str] = []

    user = _body_of(body, "user")
    order = _body_of(body, "order")
    auto = _body_of(body, "auto")
    courts = _body_of(body, "courts")

    def table(name: str, lines: list[str]) -> list[str]:
        # 表头 + 紧跟的注释行 + 正文；段与段之间空一行，便于阅读与手工修改。
        head = [name]
        while lines and lines[0].lstrip().startswith("#"):
            head.append(lines.pop(0))
        lines = [line for line in lines if line.strip()]
        return head + [""] + lines + [""]

    result += _section_header(header)
    result += table("[user]", user or [])
    result += table("[order]", _without(order, "offset_days"))

    offset = _value_of(order, "offset_days") or "1"
    gym_body = _body_of(body, "gym")
    gym_id = _value_of(gym_body, "id") or DEFAULT_VENUES["badminton"]["id"]
    gym_name = _value_of(gym_body, "name") or DEFAULT_VENUES["badminton"]["name"]
    result += [f"[venues.{LEGACY_VENUE}]",
               f"id = {gym_id}", f"name = {gym_name}", f"offset_days = {offset}", ""]

    migrated_auto = []
    for line in auto:
        key, value = _key_value(line)
        if key == "court_order":
            continue                         # 旧版多场地数组，已不适用
        if key == "court_no" and value is not None and value.isdigit():
            line = f'court_no = "{value}"'   # 场地编号统一用字符串
        migrated_auto.append(line)
    result += table(f"[venues.{LEGACY_VENUE}.auto]", migrated_auto)
    if not any(_is_key(line, ("daily_restart",)) for line in auto):
        result.append("daily_restart = true")
        result.append("")

    migrated_courts = []
    for line in courts:
        key, value = _key_value(line)
        if key is not None and key.isdigit() and not value.startswith('"'):
            line = f'{key} = "{value}"'      # 整数编号改成字符串，符合 v2 编号约定
        migrated_courts.append(line)          # 注释与其它字段原样保留，交由用户处理
    result += table(f"[venues.{LEGACY_VENUE}.courts]", migrated_courts)

    # 网球：场馆与场地 ID 固定，预约偏好留空由用户选择。
    tennis = DEFAULT_VENUES["tennis"]
    tennis_start, tennis_end = DEFAULT_SLOTS["tennis"]
    result += ["[venues.tennis]", f'id = "{tennis["id"]}"', f'name = "{tennis["name"]}"',
               "offset_days = 1", ""]
    result += ["[venues.tennis.auto]", f'slot_start = "{tennis_start}"',
               f'slot_end = "{tennis_end}"', 'save_order_at = "20:00:04"',
               "daily_restart = false", ""]
    result += ["[venues.tennis.courts]"] + [f'{key} = "{value}"' for key, value in
                                            TENNIS_COURTS.items()] + [""]

    # [tuning] 不迁移：代码从不读取这段（参数已内置为 Tuning 默认值），
    # 留着只会让人以为改了有用。
    for name, lines in others:
        result += [f"[{name}]"] + lines + [""]
    return "\n".join(result).rstrip("\n") + "\n"


def _has_header(text: str, header: str) -> bool:
    return re.search(rf"(?m)^\s*\[{re.escape(header)}\]\s*(#.*)?$", text) is not None


# 欣园网球场场地（来自预约系统场馆详情，必须是字符串 ID）。
TENNIS_COURTS = {
    "1": "1298266458362535938",
    "2": "1298266633873186817",
    "3": "1298266739389292545",
    "4": "1298266889507627010",
    "5": "1298267016767004674",
    "6": "1298267145322422273",
    "7": "1298267247285952514",
    "A": "1298267438957256705",
    "B": "1298267438957256706",
}


def _section_header(lines: list[str]) -> list[str]:
    """文件开头的注释与空行属于全文说明，迁移后原样保留。"""
    out = []
    for line in lines:
        if _TABLE_RE.match(line):
            break
        out.append(line)
    while out and not out[-1].strip():
        out.pop()
    return out + ([""] if out else [])


def _split_sections(lines: list[str]):
    """→ (header, {name: body}, tuning, [(name, body)] 其它表)

    TOML 不区分值、空行与注释的"归属"，所以按「注释/空行块」切分：一段注释
    加空行属于下一张表；表头紧跟着的行属于这张表。
    """
    header: list[str] = []
    body: dict[str, list[str]] = {}
    others: list[tuple[str, list[str]]] = []
    tuning: list[str] = []
    current: list[str] = header
    pending: list[str] = []
    seen_table = False
    for line in lines:
        if _TABLE_RE.match(line):
            target: list[str]
            name = line.strip()
            if name.startswith("[["):
                others.append((name, []))
                target = others[-1][1]
            else:
                bare = name[1:name.index("]")].strip()
                if bare == "tuning":
                    target = tuning
                elif bare in ("user", "order", "auto", "courts", "gym"):
                    target = body.setdefault(bare, [])
                else:
                    others.append((bare, []))
                    target = others[-1][1]
            if seen_table:
                target.extend(pending)
            pending = []
            seen_table = True
            current = target
            continue
        if not line.strip():
            if pending and pending[-1].lstrip().startswith("#") and not line.strip():
                pending.append(line)
            elif pending:
                current.extend(pending)   # 注释块之后空一行：属于上一张表
                pending = []
            else:
                pending = [line]
        elif line.lstrip().startswith("#") and not seen_table:
            pending.append(line)          # 首个表头之前的注释属于全文说明
        elif line.lstrip().startswith("#"):
            pending.append(line)
        else:
            current.extend(pending)
            pending = []
            current.append(line)
    tuning.extend(pending)
    for lines_ in [*body.values(), tuning, *[o[1] for o in others]]:
        while lines_ and not lines_[-1].strip():
            lines_.pop()
    return header, body, tuning, others


def _body_of(body: dict[str, list[str]], name: str) -> list[str]:
    return list(body.get(name) or [])


def _is_key(line: str, keys: tuple[str, ...]) -> bool:
    key, _ = _key_value(line)
    return key in keys


def _key_value(line: str):
    stripped = line.strip()
    if not stripped or stripped.startswith("#") or "=" not in stripped:
        return None, None
    key, _, value = stripped.partition("=")
    return key.strip(), value.strip()


def _value_of(lines: list[str], key: str) -> str | None:
    for line in lines:
        k, v = _key_value(line)
        if k == key and v is not None:
            return v.split("#")[0].strip() or None
    return None


def _without(lines: list[str], key: str) -> list[str]:
    return [line for line in lines if not _is_key(line, (key,))]
