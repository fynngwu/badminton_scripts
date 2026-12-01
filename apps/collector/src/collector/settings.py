"""采集端的配置与数据目录。

    collector.toml 属于外部输入：在这里集中读取与校验，其余模块只使用已经确定的
    Settings。文件不存在时直接使用默认值，全新安装无需任何配置文件即可启动。
"""
from __future__ import annotations

import os
import socket
import tomllib
from dataclasses import dataclass
from ipaddress import IPv4Network
from pathlib import Path

CONFIG_NAME = "collector.toml"
INBOX_PATH = "/credential"
# 一次投递的等待上限：接收端处理投递与插件等待应答共用这一个值，两端语义一致。
INBOX_TIMEOUT = 7.0


def inbox_url(port: str) -> str:
    """插件投递地址：接收端只在回环地址上监听。"""
    return f"http://127.0.0.1:{port}{INBOX_PATH}"


def data_dir(explicit: str) -> Path:
    """数据目录：--data-dir 优先，其次 COLLECTOR_DATA_DIR，默认当前目录。"""
    chosen = Path(explicit) if explicit else os.environ.get("COLLECTOR_DATA_DIR")
    return Path(chosen or Path.cwd()).expanduser().resolve()


@dataclass(frozen=True)
class Settings:
    mitm_host: str = "127.0.0.1"
    mitm_port: int = 8080
    inbox_port: int = 8765
    # 主服务按 Tailscale 地址拨号：设备通道监听所有网卡；凭证接收端只在回环地址。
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


def trusted_sources() -> list[IPv4Network]:
    """设备通道监听非回环地址时允许连接的来源：本机网卡所在子网。

        主服务与采集端由本机自动化在同一台 Windows 上部署，因此主服务的地址必然
        是本机某个网卡上的地址，它的对端也只出现在该网卡所在子网。其它来源的设备
        无权建立设备通道或读取凭证。没有任何可用网卡时说明部署不完整，直接报错。
    """
    networks: list[IPv4Network] = []
    for interface in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
        address = interface[4][0]
        if address.startswith("127.") or address == "0.0.0.0":
            continue
        network = IPv4Network(f"{address}/24", strict=False)
        if network not in networks:
            networks.append(network)
    if not networks:
        raise SystemExit("采集端设备通道监听所有网卡：未找到可用的本机网卡地址，无法确定"
                         "受信任来源；请先配置好网络（含 Tailscale）后重试")
    return networks
