"""读取运行中主服务的脱敏状态与本地日志。"""
from __future__ import annotations

import argparse
import json
import os
from datetime import datetime, timedelta
from pathlib import Path
from urllib.error import URLError
from urllib.request import urlopen

PRIVATE_LOG = ("params=", "json=", "cookie", "token=", "← 下单")


def recent_logs(path: Path) -> list[str]:
    if not path.is_file():
        return []
    now = datetime.now()
    cutoff = (now - timedelta(minutes=10)).strftime("%Y-%m-%d %H:%M:%S")
    latest = (now + timedelta(seconds=5)).strftime("%Y-%m-%d %H:%M:%S")
    return [line for line in path.read_text(encoding="utf-8", errors="replace").splitlines()
            if cutoff <= line[1:20] <= latest
            and not any(phrase in line.lower() for phrase in PRIVATE_LOG)][-200:]


def main() -> None:
    parser = argparse.ArgumentParser(description="主服务本地诊断快照")
    parser.add_argument("--url", default="http://127.0.0.1:8000")
    parser.add_argument("--data-dir", type=Path, default=Path(os.environ.get("SERVER_DATA_DIR") or "."))
    args = parser.parse_args()
    print(f"# 诊断 {datetime.now():%Y-%m-%d %H:%M:%S}")
    try:
        with urlopen(args.url.rstrip("/") + "/api/state", timeout=3) as reply:
            state = json.load(reply)
        jobs = state["jobs"]
        runtime = {"system": state["system"], "device": state["device"],
                   "scheduler": jobs["scheduler"], "vid_count": jobs["vid"]["count"],
                   "venues": {key: {mode: job["msg"] for mode, job in venue.items() if "msg" in job}
                              for key, venue in jobs["venues"].items()},
                   "last_results": state["results"], "courts": len(state["courts"]),
                   "orders": len(state["orders"]["orders"]),
                   "unconfirmed": state["order"]["pending_count"]}
        print("\n```json")
        print(json.dumps(runtime, ensure_ascii=False, indent=2))
        print("```")
    except (URLError, TimeoutError, ValueError) as exc:
        print(f"\n无法读取运行中的服务：{exc}")
    print("\n## 最近十分钟日志")
    logs = recent_logs(args.data_dir / "logs" / "debug.log")
    if logs:
        print("\n```text\n" + "\n".join(logs) + "\n```")


if __name__ == "__main__":
    main()
