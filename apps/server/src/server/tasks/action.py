"""ActionTask：一次性的用户操作，参数在任务创建时确定。"""
from __future__ import annotations

import time

from server.operations import Operation, Operations, SKIPPED
from server.tasks.task import Task


class ActionTask(Task):
    def __init__(self, task_id: str, name: str, ops: Operations,
                 operation: Operation, priority: int, *args,
                 description: str = "", **kwargs):
        super().__init__(task_id, name, ops)
        self.operation = operation
        self.normal_priority = priority
        self.due_at = time.time()
        self.args = args
        self.kwargs = kwargs
        self._description = description

    def update_priority(self) -> None:
        if self.completed or self.stop_requested:
            self.priority = 0
        else:
            self.priority = self.normal_priority

    async def _run(self) -> None:
        result = await self.operation(self.due_at, *self.args, **self.kwargs)
        # 被时间戳去重的操作没有执行结果，不能当作成功。
        self.finish(None if result is SKIPPED else result)

    def describe(self) -> str:
        return self._description
