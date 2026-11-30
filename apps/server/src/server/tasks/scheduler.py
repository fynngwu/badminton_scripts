"""后台任务契约与任务表。

    每个后台任务有唯一键 (场馆, 任务名) 或全局任务名。任务表只记运行中的
    asyncio 任务：running 由它派生，不另存状态；停止必须等到任务真正结束。
"""
from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable
from enum import StrEnum
from typing import TypeAlias


log = logging.getLogger("court")


class TaskName(StrEnum):
    BOOT = "boot"
    WATCH = "watch"
    STATE = "state"
    VID = "vid"
    AUTO = "auto"
    LEAK = "leak"
    REFRESH = "refresh"
    RESERVE = "reserve"
    VERIFY = "verify"


JobKey: TypeAlias = str | tuple[str, TaskName] | tuple[str, TaskName, str]


def job_key(venue: str | None, name: TaskName, suffix: str = "") -> JobKey:
    if venue is None:
        return name
    return (venue, name) if not suffix else (venue, name, suffix)


class Jobs:
    def __init__(self) -> None:
        self.tasks: dict[JobKey, asyncio.Task] = {}

    def running(self, key: JobKey) -> bool:
        task = self.tasks.get(key)
        return task is not None and not task.done()

    def start(self, key: JobKey, coroutine: Awaitable) -> asyncio.Task:
        if self.running(key):
            close = getattr(coroutine, "close", None)
            if close is not None:
                close()
            raise RuntimeError(f"任务已在运行: {key}")
        task = asyncio.create_task(coroutine)
        self.tasks[key] = task

        def finished(finished_task: asyncio.Task) -> None:
            if self.tasks.get(key) is finished_task:
                self.tasks.pop(key, None)
            if not finished_task.cancelled() and (exc := finished_task.exception()):
                log.error("后台任务 %s 异常: %s", key, exc,
                          exc_info=(type(exc), exc, exc.__traceback__))

        task.add_done_callback(finished)
        return task

    async def stop(self, key: JobKey) -> None:
        task = self.tasks.get(key)
        if task is not None and task is not asyncio.current_task():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def stop_all(self) -> None:
        tasks = [t for t in self.tasks.values() if t is not asyncio.current_task()]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


class TaskRegistry:
    """接口层唯一需要知道的任务表：任务名 -> (启动, 停止, 是否场馆级)。

        新增后台任务时在这里加一行，接口层不再判断任务归属。
    """

    def __init__(self) -> None:
        self._entries: dict[TaskName, tuple] = {}

    def add_venue(self, name: TaskName, start, stop) -> None:
        self._entries[name] = (start, stop, True)

    def add_global(self, name: TaskName, start, stop) -> None:
        self._entries[name] = (start, stop, False)

    def get(self, name: str) -> tuple | None:
        try:
            return self._entries.get(TaskName(name))
        except ValueError:
            return None
