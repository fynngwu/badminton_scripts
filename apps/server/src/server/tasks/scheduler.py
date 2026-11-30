"""调度器对外的薄接口；核心实现在 structures/job.py。"""
from __future__ import annotations

from server.structures.job import Jobs, Operation, Task


__all__ = ["Jobs", "Operation", "Task"]
