"""用户资料。

    只描述账号身份，不持有凭证；Token 独立维护。
"""
from __future__ import annotations

from dataclasses import dataclass


@dataclass
class User:
    id: str = ""
    customer_id: str = ""
    name: str = ""
    tel: str = ""
