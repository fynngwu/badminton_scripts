"""采集端的配置与数据目录。

    collector.toml 属于外部输入：在这里集中读取与校验，其余模块只使用已经确定的
    Settings。
"""
from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass
from pathlib import Path

CONFIG_NAME = "collector.toml"


def data_dir(explicit: str) -> Path:
    """数据目录：--data-dir 优先，其次 COLLECTOR_DATA_DIR，默认当前目录。"""
    chosen = Path(explicit) if explicit else os.environ.get("COLLECTOR_DATA_DIR")
    return Path(chosen or Path.cwd()).expanduser().resolve()


@dataclass(frozen=True)
class Settings:
    mitm_host: str = "127.0.0.1"
    mitm_port: int = 8080
    inbox_port: int = 8765
    device_host: str = "0.0.0.0"
    device_port: int = 8766

    @classmethod
    def from_file(cls, path: Path) -> Settings:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
        mitm = data.get("mitm") or {}
        device = data.get("device") or {}
        try:
            settings = cls(
                mitm_host=str(mitm.get("host") or "127.0.0.1"),
                mitm_port=int(mitm.get("port") or 8080),
                inbox_port=int(mitm.get("inbox_port") or 8765),
                device_host=str(device.get("host") or "0.0.0.0"),
                device_port=int(device.get("port") or 8766),
            )
        except (TypeError, ValueError) as exc:
            raise SystemExit(f"collector.toml 端口配置无效（[mitm] / [device] port）：{exc}") from None
        if not 1 <= settings.device_port <= 65535:
            raise SystemExit(f"collector.toml [device] port 超出范围：{settings.device_port}")
        return settings
