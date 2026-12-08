"""ActionTask：一次性的用户操作，参数在任务创建时确定。"""
from __future__ import annotations

import time

from server.operations import Operations, SKIPPED
from server.tasks.task import FINISH_FAILED, FINISH_SKIPPED, FINISH_SUCCESS, FINISH_UNCONFIRMED, Task


class ActionTask(Task):
    """立即执行（默认）或定时执行的一次性操作。

        run_at 给定时，任务在到期前优先级为 0，到期后使用 active_priority；执行时用
        实际执行时刻调用 Operation，避免提前注册导致全局时间戳去重错误。
    """

    def __init__(self, task_id: str, name: str, ops: Operations, operation, *args,
                 run_at: float | None = None, active_priority: int = 100, **kwargs):
        super().__init__(task_id, name, ops)
        self.operation = operation
        self.due_at = time.time()
        self.run_at = run_at
        self.active_priority = active_priority
        self.args = args
        self.kwargs = kwargs

    def update_priority(self) -> None:
        ready = (self.run_at is None or time.time() >= self.run_at)
        self.priority = (self.active_priority
                         if not self.completed and not self.stop_requested and ready else 0)

    async def _run(self) -> None:
        due_at = time.time() if self.run_at is not None else self.due_at
        result = await self.operation(due_at, *self.args, **self.kwargs)
        if result is SKIPPED:
            # 被时间戳去重的操作没有执行结果，不能当作成功。
            self.finish(reason=FINISH_SKIPPED)
            return
        ok = isinstance(result, dict) and result.get("ok") is True
        uncertain = isinstance(result, dict) and result.get("kind") == "uncertain"
        self.finish(result, reason=FINISH_SUCCESS if ok else
                    FINISH_UNCONFIRMED if uncertain else FINISH_FAILED)
