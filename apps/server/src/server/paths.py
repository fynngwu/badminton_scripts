"""运行路径：数据目录、配置与日志。

    程序不再从 Python 源文件位置推导项目根目录：

    - 数据目录（config.toml 与 logs/）默认是当前工作目录，可用 SERVER_DATA_DIR
      环境变量或启动参数 --data-dir 指定；
    - 前端静态资源随安装的 server 包一起分发，与部署位置无关。
"""
from __future__ import annotations

import os
from pathlib import Path


WEB_DIST = Path(__file__).resolve().parent / "web_dist"
CONFIG_NAME = "config.toml"


def data_dir() -> Path:
    chosen = os.environ.get("SERVER_DATA_DIR") or Path.cwd()
    return Path(chosen).expanduser().resolve()


def config_path(folder: Path) -> Path:
    return folder / CONFIG_NAME


def log_path(folder: Path) -> Path:
    return folder / "logs" / "debug.log"
