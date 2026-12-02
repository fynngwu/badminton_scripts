"""用完整凭证查询业务数据并生成 config.toml。

    Engine 在首次取得完整凭证、用户点击「同步配置」、或检测到账号变化后调用
    sync_config()。生成规则：

    - 用户资料直接取自凭证（采集端上报），不再查询用户信息接口；
    - 场馆与场地全部来自平台接口，按运动类别各选一个场馆；
    - 已有配置的 [device]、offset_days、[venues.*.auto] 与其他字段原样保留；
    - 查询失败或生成的内容无法被 parse_config() 解析时不写文件，原文件保持不变。
"""
from __future__ import annotations

import json
import logging
import re
from pathlib import Path
from typing import TypedDict

import tomllib

from protocol.messages import Credential, UserInfo
from server.structures import settings
from server.utils import http


log = logging.getLogger("court")

VENUE_KEYS = ("badminton", "tennis")
AUTO_FIELDS = ("slot_start", "slot_end", "save_order_at", "court_no", "daily_restart")
# 平台用 status=1 表示开放；实测中关闭的场馆为 0，并附带维护说明。
OPEN_STATUS = "1"
# 配置键 → 该运动场馆的完整名称。只做精确匹配，不做包含或前缀匹配：
# 名称里含 tennis 的乒乓球场、练习场等不应被归到任何配置键。
VENUE_NAMES = {
    "badminton": ("润杨羽毛球馆",),
    "tennis": ("欣园网球场",),
}
COURT_NUMBER = re.compile(r"^\s*(\d{1,3})\s*号场\s*$")
PRACTICE_COURT = re.compile(r"^\s*练习场\s*([A-Z])\s*场\s*$")


class SetupError(RuntimeError):
    """接口返回的数据不足以生成配置；调用方保留现有配置文件。"""


class Candidate(TypedDict):
    id: str
    name: str
    courts: dict[str, str]


def venue_kind(record: dict) -> str:
    """场馆属于哪个配置键：只有完整名称与已知场馆名称完全一致才算匹配。

        名称不一致（包括乒乓球场、练习场等）一律返回空，不参与配置生成。
    """
    name = str(record.get("name") or "").strip()
    for key, names in VENUE_NAMES.items():
        if name in names:
            return key
    return ""


def court_number(name: str) -> str:
    """`3号场` -> `"3"`；`练习场A场` -> `"A"`；其它名字不是可预约场地。"""
    number = COURT_NUMBER.match(name)
    if number:
        return str(int(number.group(1)))
    practice = PRACTICE_COURT.match(name)
    return practice.group(1) if practice else ""


def courts_of(
    records: list[dict],
) -> dict[str, str]:
    """场地号 → 场地 ID，只保留开放且能解析出编号的场地。"""
    courts: dict[str, str] = {}
    for record in records:
        if str(record.get("status")) != OPEN_STATUS:
            continue
        number = court_number(str(record.get("name") or ""))
        court_id = str(record.get("id") or "")
        if number and court_id:
            courts[number] = court_id
    return dict(sorted(courts.items(), key=lambda item: settings.court_order(item[0])))


def _blocked(record: dict) -> str:
    return str(record.get("remark") or "").strip()


async def collect_venues(
    credential: Credential,
    request,
) -> dict:
    """{配置键: {"id", "name", "courts"} | [候选, ...]}。

        每个运动类别最多一个场馆；有多个有效候选时返回全部候选列表，
        由调用方决定（优先已有配置，其次交给用户选择），不静默挑选。
        request 是唯一的带 Token 请求入口（Operations.authenticated_request），
        鉴权失败由它恢复凭证并重发一次，这里只解析业务响应。
    """
    user_id = credential.user.id

    async def query(send) -> dict:
        return await request(send, account=user_id)

    gyms = await query(lambda token: http.list_gyms_once(user_id, token))
    if not gyms["ok"]:
        raise SetupError(gyms["error"])
    # 只有开放的同类场馆才查询场地，避免为已关闭场馆发出无效请求。
    relevant = [record for record in gyms["records"]
                if venue_kind(record) in VENUE_KEYS and str(record.get("status")) == OPEN_STATUS]
    grounds = {}
    for record in relevant:
        gym_id = str(record["id"])
        reply = await query(
            lambda token, gym_id=gym_id: http.list_grounds_once(user_id, token, gym_id))
        if not reply["ok"]:
            raise SetupError(reply["error"])
        grounds[gym_id] = courts_of(reply["records"])
    found: dict[str, list[Candidate]] = {key: [] for key in VENUE_KEYS}
    skipped: list[str] = []
    for record in gyms["records"]:
        key = venue_kind(record)
        if key not in VENUE_KEYS:
            continue
        label = str(record.get("name") or record.get("id"))
        if str(record.get("status")) != OPEN_STATUS:
            status = record.get("status")
            skipped.append(f"{label}: 未开放（{_blocked(record) or f'status={status!r}'}）")
            continue
        courts = grounds[str(record["id"])]
        if not courts:
            skipped.append(f"{label}: 没有可预约的场地")
            continue
        found[key].append({"id": str(record["id"]),
                           "name": str(record.get("name") or ""),
                           "courts": courts})
    if not any(found.values()):
        raise SetupError("账号没有可预约的羽毛球或网球场馆"
                         + (f"（{'；'.join(skipped)}）" if skipped else ""))
    venues: dict = {}
    for key in VENUE_KEYS:
        candidates = found[key]
        if not candidates:
            continue
        venues[key] = candidates[0] if len(candidates) == 1 else candidates
        log.info("[配置] %s 候选场馆 %d 个：%s", key, len(candidates),
                 "、".join(candidate["name"] for candidate in candidates))
    return venues


def quote(value: object) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    return json.dumps(str(value), ensure_ascii=False)


def _choose(existing: dict, key: str, entry) -> Candidate:
    """已有配置中的场馆 ID 优先；唯一候选直接使用，多个候选时才交给用户选择。"""
    candidates = entry if isinstance(entry, list) else [entry]
    previous_id = str(((existing.get("venues") or {}).get(key) or {}).get("id") or "")
    for candidate in candidates:
        if candidate["id"] == previous_id:
            return candidate
    if len(candidates) == 1:
        return candidates[0]
    names = "、".join(candidate["name"] for candidate in candidates)
    raise SetupError(
        f"发现多个可预约的 {key} 场馆（{names}），暂不自动选择；"
        f"请在 config.toml 的 [venues.{key}] 中填写要使用的场馆 id 后重新同步")


def _render_auto(existing: dict, key: str) -> list[str]:
    """[venues.key.auto]：已有的预约偏好优先，其余用 settings 中的默认值。"""
    block = (existing.get("venues") or {}).get(key) or {}
    auto = block.get("auto") if isinstance(block.get("auto"), dict) else {}
    slot_start, slot_end = settings.DEFAULT_SLOTS[key]
    values = {
        "slot_start": str(auto.get("slot_start") or slot_start),
        "slot_end": str(auto.get("slot_end") or slot_end),
        "save_order_at": str(auto.get("save_order_at") or "20:00:04"),
        "court_no": str(auto.get("court_no") or ""),
        # 重新同步沿用已有设置；首次初始化不自动启动预约任务，由用户主动开启。
        "daily_restart": bool(auto.get("daily_restart", False)),
    }
    return [f"{name} = {quote(values[name])}" for name in AUTO_FIELDS]


def _render_watch(existing: dict, key: str) -> list[str]:
    """[venues.key.watch]：重新同步时原样保留已有检漏规则，首次初始化写默认值。"""
    block = (existing.get("venues") or {}).get(key) or {}
    watch = block.get("watch") if isinstance(block.get("watch"), dict) else None
    if watch is None:
        return []
    lines = [f"[venues.{key}.watch]"]
    for name in ("weekdays", "start", "end", "duration", "interval"):
        if watch.get(name) is not None:
            lines.append(f"{name} = {json.dumps(watch[name], ensure_ascii=False)}")
    courts = watch.get("courts")
    if courts is not None:
        lines.append(f"courts = {json.dumps([str(c) for c in courts], ensure_ascii=False)}")
    return lines


def _render_auto_cancel(existing: dict) -> list[str]:
    """[auto_cancel]：重启恢复用的退订计划，重新同步时原样保留。"""
    plan = existing.get("auto_cancel")
    if not isinstance(plan, dict) or not plan:
        return []
    return ["", "[auto_cancel]"] + [f"{json.dumps(str(order_id))} = {float(at):g}"
                                    for order_id, at in plan.items()]


def _render_device(device) -> list[str]:
    """[device] 原样保留：host / port 由用户维护。"""
    if not isinstance(device, dict):
        return []
    host = str(device.get("host") or "")
    if not host:
        return []
    port = device.get("port")
    port = settings.DEFAULT_DEVICE_PORT if port is None else int(port)
    return ["", "[device]", f"host = {quote(host)}", f"port = {port}"]


def render_config(
    existing: dict,
    user: UserInfo,
    venues: dict,
) -> str:
    """完整 config.toml 文本；与 settings.parse_config() 的读取结构一一对应。"""
    existing = existing if isinstance(existing, dict) else {}
    previous_venues = existing.get("venues") if isinstance(existing.get("venues"), dict) else {}
    lines = [
        "# 由 Server 根据完整凭证自动生成：[user] 与 [venues.*] 来自平台接口。",
        "# [device] 与预约偏好（offset_days、[venues.*.auto]）由用户维护，同步时保留。",
        "# 凭证只在内存中保存，本文件不写入 Token。",
        "",
        "[user]",
        f"id = {quote(user.id)}",
        f"customer_id = {quote(user.customer_id)}",
        f"name = {quote(user.name)}",
        f"tel = {quote(user.tel)}",
    ]
    lines += _render_device(existing.get("device"))
    for key, entry in venues.items():
        if key not in VENUE_KEYS:
            continue
        chosen = _choose(existing, key, entry)
        previous = previous_venues.get(key) if isinstance(previous_venues.get(key), dict) else {}
        try:
            offset_days = int(previous.get("offset_days", 1))
        except (TypeError, ValueError):
            offset_days = 1
        lines += [
            "",
            f"[venues.{key}]",
            f"id = {quote(chosen['id'])}",
            f"name = {quote(chosen['name'])}",
            f"icon = {quote(str(previous.get('icon') or settings.DEFAULT_ICONS[key]))}",
            f"offset_days = {offset_days}",
            "",
            f"[venues.{key}.auto]",
            *_render_auto(existing, key),
            "",
            f"[venues.{key}.courts]",
        ]
        lines += [f"{quote(number)} = {quote(court_id)}"
                  for number, court_id in chosen["courts"].items()]
        watch = _render_watch(existing, key)
        if watch:
            lines += ["", *watch]
    lines += _render_auto_cancel(existing)
    return "\n".join(lines) + "\n"


async def sync_config(
    credential: Credential,
    path: Path,
    request,
) -> None:
    """查询业务数据并整份替换配置文件；成功返回，失败抛出异常且不触碰原文件。"""
    existing = settings.read_existing_config(path)
    venues = await collect_venues(credential, request)
    text = render_config(existing, credential.user, venues)
    settings.parse_config(tomllib.loads(text))
    settings.write_config_atomically(text, path)
