"""时刻与时间格的字符串转换。"""
from __future__ import annotations

from datetime import datetime


def _positive(value, default: int) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError):
        return default
    return number if number > 0 else default


def norm_hm(text: str) -> str:
    if not text or ":" not in text:
        return text
    hour, minute = text.split(":", 1)
    return f"{hour.zfill(2)}:{minute}" if hour.isdigit() else text


def hm_minutes(text: str) -> int | None:
    text = norm_hm(text.strip()) if text else ""
    if ":" not in text:
        return None
    hour, _, minute = text.partition(":")
    if not (hour.isdigit() and minute.isdigit()):
        return None
    return int(hour) * 60 + int(minute)


def hhmm(minutes: int) -> str:
    return f"{minutes // 60:02d}:{minutes % 60:02d}"


def format_stamp(dt: datetime | None = None) -> str:
    return (dt or datetime.now()).strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]
