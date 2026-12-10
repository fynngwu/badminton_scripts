"""本地日期、时间格与可停止的定时等待。"""
from __future__ import annotations

import asyncio
import time
from datetime import date, datetime, time as clock_time, timedelta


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
    hour, _, minute = text.strip().partition(":") if text else ("", "", "")
    if hour.isdigit() and minute.isdigit():
        hours, minutes = int(hour), int(minute)
        if (0 <= hours < 24 and 0 <= minutes < 60) or (hours == 24 and minutes == 0):
            return hours * 60 + minutes
    return None


def hhmm(minutes: int) -> str:
    return f"{minutes // 60:02d}:{minutes % 60:02d}"


def format_stamp(at: datetime | float | None = None) -> str:
    if not isinstance(at, datetime):
        at = datetime.now() if at is None else datetime.fromtimestamp(at)
    return at.strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]


def local_time(text: str) -> datetime:
    return datetime.combine(date.today(), clock_time.fromisoformat(text))


def next_midnight() -> float:
    tomorrow = date.today() + timedelta(days=1)
    return datetime.combine(tomorrow, clock_time.min).timestamp()


async def wait_until(at: float, stop: asyncio.Event | None = None) -> bool:
    delay = max(0, at - time.time())
    if stop is None:
        await asyncio.sleep(delay)
        return True
    if delay and not stop.is_set():
        try:
            async with asyncio.timeout(delay):
                await stop.wait()
        except TimeoutError:
            pass
    return not stop.is_set()
