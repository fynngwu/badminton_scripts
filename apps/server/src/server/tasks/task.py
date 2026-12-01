"""Task 公共抽象基类：优先级、生命周期、暂停与停止、完成结果。"""
from __future__ import annotations

import asyncio
import logging
from abc import ABC, abstractmethod

log = logging.getLogger("court")

# finish(reason=...) 的取值：结束原因由任务自己给出，前端直接展示。
FINISH_SUCCESS = "success"
FINISH_FAILED = "failed"
FINISH_SKIPPED = "skipped"
FINISH_STOPPED = "stopped"
FINISH_MISSED = "missed"


class Task(ABC):
    """一个可被调度器执行的业务任务。

        优先级为 0 的任务不参与执行权竞争；调度器决定何时进入与调用 run()。
        任务不感知调度器，也不调用调度器的内部方法。
    """

    def __init__(self, task_id: str, name: str, ops):
        self.id = task_id
        self.name = name
        # Operations 集合；基类只转交给具体任务，不导入其实现以避免循环依赖。
        self.ops = ops

        self.priority = 0
        self.completed = False
        self.stop_requested = False
        self.paused = True
        # 是否曾经取得过执行权：从未进入的任务在面板上是等待执行，不是暂停。
        self.entered = False
        self.result = None
        self.error: str | None = None
        self.reason: str | None = None
        # 让出执行权的通知：等待外部结果的只读阶段据此提前结束，安全退出。
        self.yield_event = asyncio.Event()
        # 等待任务结果的 HTTP 调用方在这里等待 finish()。
        self._finished: asyncio.Future | None = None

    @abstractmethod
    def update_priority(self) -> None:
        """每个调度周期计算一次实时优先级。"""

    def enter(self) -> None:
        self.paused = False
        self.entered = True
        self.yield_event.clear()

    def exit(self) -> None:
        self.paused = True
        self.yield_event.set()

    def stop(self) -> None:
        self.stop_requested = True
        self.priority = 0
        self.exit()

    def should_yield(self) -> bool:
        return self.paused or self.stop_requested

    async def run(self) -> None:
        if self.completed or self.should_yield():
            return
        try:
            await self._run()
        except Exception as exc:
            log.exception("任务 %s 执行失败: %s", self.id, exc)
            self.finish(error=str(exc), reason=FINISH_FAILED)

    @abstractmethod
    async def _run(self) -> None:
        """执行一次任务；任务在无法继续时自行 finish()。"""

    def finish(self, result=None, error=None, *, reason: str) -> None:
        self.result = result
        self.error = error
        self.reason = reason
        self.completed = True
        self.priority = 0
        self.exit()
        future = self._finished
        if future is not None and not future.done():
            future.set_result(result)

    async def wait(self):
        """等待任务结束并返回结果。

            被暂停的任务仍会继续执行，因此等待通常直接返回 finish() 的结果；
            任务在尚未执行时被停止、取消或用同 ID 替换时立即返回 None。
        """
        if self.completed:
            return self.result
        if self._finished is None:
            self._finished = asyncio.get_running_loop().create_future()
        await asyncio.wait({self._finished}, return_when=asyncio.FIRST_COMPLETED)
        return self.result

    def describe(self) -> str:
        """调度面板显示的任务详情；默认没有补充说明。"""
        return ""
