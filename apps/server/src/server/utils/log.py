"""控制台、轮转文件及 SSE 使用同一日志源。"""
from __future__ import annotations

import logging
from collections import deque
from datetime import datetime
from logging.handlers import TimedRotatingFileHandler
from pathlib import Path

log = logging.getLogger("court")
CATEGORY_BY_MODULE = {
    "auth": "credential",
    "device": "credential",
    "vid": "vid",
    "captcha": "vid",
}


class LogBuffer(logging.Handler):
    def __init__(self):
        super().__init__(logging.INFO)
        self.entries: deque[dict] = deque(maxlen=2000)
        self.sequence = 0
        self.on_change = None

    def emit(self, record: logging.LogRecord) -> None:
        self.sequence += 1
        category = (getattr(record, "category", None)
                    or CATEGORY_BY_MODULE.get(record.module, "task"))
        self.entries.append({
            "seq": self.sequence,
            "ts": datetime.fromtimestamp(record.created).strftime("%H:%M:%S.%f")[:-3],
            "level": record.levelname,
            "msg": record.getMessage(),
            "category": category,
        })
        if self.on_change:
            self.on_change()

    def since(self, sequence: int = 0) -> list[dict]:
        self.acquire()
        try:
            return [entry for entry in self.entries if entry["seq"] > sequence]
        finally:
            self.release()


def setup_logging(path: Path, buffer: LogBuffer) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    archive = TimedRotatingFileHandler(path, when="midnight", backupCount=7, encoding="utf-8")
    archive.setFormatter(logging.Formatter("[%(asctime)s] [%(levelname)s] %(message)s",
                                           datefmt="%Y-%m-%d %H:%M:%S"))
    console = logging.StreamHandler()
    console.setLevel(logging.INFO)
    log.setLevel(logging.DEBUG)
    for handler in (buffer, console, archive):
        log.addHandler(handler)


def close_logging() -> None:
    for handler in log.handlers[:]:
        log.removeHandler(handler)
        handler.close()
