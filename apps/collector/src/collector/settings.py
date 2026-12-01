"""采集端的固定参数与数据目录。

    采集端是被动监听方：不需要知道自身地址、主服务地址或 Tailscale 拓扑，端口与
    启动脚本 start-collector.ps1 使用同一组固定值，不读取任何配置文件。
"""
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

INBOX_PATH = "/credential"
# 一次投递的等待上限：接收端处理投递与插件等待应答共用这一个值，两端语义一致。
INBOX_TIMEOUT = 7.0


def inbox_url(host: str, port: int) -> str:
    """插件投递地址：接收端只在回环地址上监听。"""
    return f"http://{host}:{port}{INBOX_PATH}"


def data_dir(explicit: str) -> Path:
    """数据目录：--data-dir 优先，其次 COLLECTOR_DATA_DIR，默认当前目录。"""
    chosen = Path(explicit) if explicit else os.environ.get("COLLECTOR_DATA_DIR")
    return Path(chosen or Path.cwd()).expanduser().resolve()


@dataclass(frozen=True)
class Settings:
    mitm_host: str = "127.0.0.1"
    mitm_port: int = 8080
    inbox_host: str = "127.0.0.1"
    inbox_port: int = 8765
    # 设备通道由主服务经 Tailscale 主动拨号：访问控制交给 Windows 防火墙与 Tailscale ACL。
    device_host: str = "0.0.0.0"
    device_port: int = 8766
