"""ActionTask：一次性的用户操作，参数在任务创建时确定。"""
from __future__ import annotations

import time

from server.operations import Operations, SKIPPED
from server.tasks.task import FINISH_FAILED, FINISH_SKIPPED, FINISH_SUCCESS, Task


class ActionTask(Task):
    def __init__(self, task_id: str, name: str, ops: Operations,
                 operation, *args,
                 description: str = "", **kwargs):
        super().__init__(task_id, name, ops)
        self.operation = operation
        self.due_at = time.time()
        self.args = args
        self.kwargs = kwargs
        self._description = description

    def update_priority(self) -> None:
        self.priority = (
            0 if self.completed or self.stop_requested else 100
        )

    async def _run(self) -> None:
        result = await self.operation(self.due_at, *self.args, **self.kwargs)
        if result is SKIPPED:
            # 被时间戳去重的操作没有执行结果，不能当作成功。
            self.finish(reason=FINISH_SKIPPED)
            return
        ok = isinstance(result, dict) and result.get("ok") is True
        self.finish(result, reason=FINISH_SUCCESS if ok else FINISH_FAILED)

    def describe(self) -> str:
        return self._description
