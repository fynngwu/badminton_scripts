"""Small local diagnostic snapshot.

    python -m server.diagnostics.snapshot

    Prints runtime state, collector connection status, suspicious log lines and
    recent stage timings. It never uploads anything and never prints the token value.
"""
from __future__ import annotations

import importlib.metadata
import logging
import sys
from datetime import datetime, timedelta

from server import paths
from server.engine import engine

LOG_FILE = paths.log_path(paths.data_dir())
LOG_WINDOW_MIN = 10
MAX_LOG_LINES = 200
STAGE_LINES = 80
DEPENDENCIES = ("curl_cffi", "opencv-python-headless", "pillow", "numpy", "fastapi",
                "uvicorn", "websockets")
SUSPICIOUS = (
    "Token 获取失败", "鉴权失败", "采集端", "Traceback", "异常", "超时", "未确认",
    "拒绝访问", "失败",
)
DROP_PHRASES = ("params=", "json=", "← 下单", "cookie", "set-cookie", "token=")


def _env() -> dict:
    deps: list[tuple[str, str]] = []
    for name in DEPENDENCIES:
        try:
            deps.append((name, importlib.metadata.version(name)))
        except Exception:
            continue
    platform = sys.platform
    if sys.platform.startswith("win"):
        try:
            platform += f" build {sys.getwindowsversion().build}"
        except Exception:
            pass
    return {"platform": platform, "python": sys.version.split()[0], "deps": deps}


def _runtime() -> dict:
    snapshot = engine.snapshot()
    jobs = snapshot.get("jobs") or {}
    config = snapshot.get("config") or {}
    venue_jobs = jobs.get("venues") or {}
    names = {key: (value or {}).get("name") or key
             for key, value in (config.get("venues") or {}).items()}

    def by_venue(pick) -> str:
        parts = [f"{names.get(key, key)}：{text}"
                 for key, value in venue_jobs.items()
                 if (text := pick(value or {}))]
        return "；".join(parts) or "-"

    running = [f"{names.get(key, venue)}/{task['name']}"
               for task in (jobs.get("scheduler") or {}).get("tasks") or []
               if task.get("state") == "executing"
               for key, venue in [_task_venue(task)]]
    if (jobs.get("vid") or {}).get("running"):
        running.append("VID")
    order = engine.ops.current_order or next(
        iter(engine.ops.pending_orders.values()), None)
    return {
        "running": running,
        "tasks": "；".join(
            f"{t['name']}（优先级 {t['priority']}）"
            for t in (jobs.get("scheduler") or {}).get("tasks") or []) or "-",
        "auto": by_venue(lambda job: (job.get("auto") or {}).get("msg")),
        "leak": by_venue(lambda job: (job.get("leak") or {}).get("msg")),
        "vid": int((jobs.get("vid") or {}).get("count") or 0),
        "orders": f"{len((snapshot.get('orders') or {}).get('orders') or [])} 条"
                  f"（{(snapshot.get('orders') or {}).get('msg') or '正常'}）",
        "order": (f"{names.get(order.venue, order.venue)} {order.court_name}"
                  if order is not None else "-"),
        "unconfirmed": bool(engine.ops.pending_orders),
        "token_set": bool((config.get("order") or {}).get("token_set")),
        "courts": len(snapshot.get("courts") or []),
    }


def _task_venue(task: dict) -> tuple[str, str]:
    """任务 ID 的场馆键与类型；ID 形如 auto:<venue>、reserve:<venue>:<court>:...。"""
    kind, _, rest = str(task.get("id", "")).partition(":")
    return kind, rest.split(":", 1)[0]


def _collector() -> dict:
    state = engine.link.state()
    return {
        "status": state["status"],
        "device": state["device"] or "未连接",
        "token_set": state["token_set"],
        "issued_at": state["issued_at"],
    }


def _parse_line(raw: str):
    line = raw.rstrip("\r\n")
    if len(line) < 26 or line[0] != "[" or line[20] != "]":
        return None
    close = line.find("]", 23)
    if close < 0:
        return None
    try:
        timestamp = datetime.strptime(line[1:20], "%Y-%m-%d %H:%M:%S")
    except ValueError:
        return None
    return timestamp, line[23:close], line[close + 1:].strip()


def _suspicious(level: str, message: str) -> bool:
    if any(phrase in message.lower() for phrase in DROP_PHRASES):
        return False
    if "中止于" in message or "结果=失败" in message:
        return True
    return level in ("WARNING", "ERROR", "CRITICAL") and any(
        keyword in message for keyword in SUSPICIOUS)


def _logs(now: datetime) -> dict:
    cutoff = now - timedelta(minutes=LOG_WINDOW_MIN)
    stage: list[str] = []
    suspicious: list[str] = []
    lines: list[str] = []
    try:
        raw_lines = LOG_FILE.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return {"stage": [], "suspicious": [], "lines": [], "total": 0, "dropped": 0}
    for raw in raw_lines:
        entry = _parse_line(raw)
        if entry is None:
            continue
        timestamp, level, message = entry
        if not (cutoff <= timestamp <= now + timedelta(seconds=5)):
            continue
        if any(phrase in message.lower() for phrase in DROP_PHRASES):
            continue
        line = f"[{timestamp:%H:%M:%S}] [{level}] {' '.join(message.split())[:300]}"
        if _suspicious(level, message):
            suspicious.append(line)
        if "[refresh]" in message or "[自检]" in message:
            stage.append(line)
        elif level == "INFO":
            lines.append(line)
    return {"stage": stage[-STAGE_LINES:], "suspicious": suspicious[-40:],
            "lines": lines[-MAX_LOG_LINES:], "total": len(lines),
            "dropped": max(0, len(lines) - MAX_LOG_LINES)}


def _cell(value) -> str:
    return str(value).replace("|", "\\|")


def _table(rows: list[tuple]) -> list[str]:
    return ["| 项目 | 值 |", "| --- | --- |",
            *[f"| {key} | {_cell(value)} |" for key, value in rows]]


def render(report: dict) -> str:
    env, runtime, collector, logs = (report["env"], report["runtime"],
                                     report["collector"], report["logs"])
    lines = [
        f"# [诊断] {report['created_at']}", "",
        "> 本地快照；不含 config.toml 全文、Token 值或请求体。", "",
        "## 可疑错误",
    ]
    lines += [f"- `{line}`" for line in logs["suspicious"]] or ["无"]
    lines += ["", "## 各阶段耗时"]
    lines += [f"- `{line}`" for line in logs["stage"]] or ["无"]
    lines += ["", "## 运行环境", "", *_table([
        ("系统", env["platform"]), ("Python", env["python"]),
        ("依赖", "，".join(f"{name} {version}" for name, version in env["deps"]) or "未知"),
    ]), "", "## 运行状态", "", *_table([
        ("运行中的任务", "，".join(runtime["running"]) or "无"),
        ("注册任务", runtime["tasks"]),
        ("自动模式", runtime["auto"]), ("检漏模式", runtime["leak"]),
        ("VID 队列", runtime["vid"]), ("订单查询", runtime["orders"]),
        ("未确认订单", "有" if runtime["unconfirmed"] else "无"),
        ("在途订单", runtime["order"]), ("Token 已配置", "是" if runtime["token_set"] else "否"),
        ("已缓存场地", runtime["courts"]),
    ]), "", "## 采集端", "",
        f"状态 {collector['status']} · "
        f"设备 {collector['device']} · "
        f"Token {'已配置' if collector['token_set'] else '未配置'} · "
        f"签发时间 {collector['issued_at'] or '无'}",
        "", f"## 最近 {LOG_WINDOW_MIN} 分钟日志", ""]
    if logs["lines"]:
        dropped = f"，更早的 {logs['dropped']} 行已省略" if logs["dropped"] else ""
        lines += [f"共 {logs['total']} 行{dropped}。", "", "```text", *logs["lines"], "```"]
    else:
        lines.append("无")
    return "\n".join(lines) + "\n"


def main() -> int:
    engine.reload_config(force=True)
    now = datetime.now()
    print(render({"created_at": now.strftime("%Y-%m-%d %H:%M:%S"),
                  "env": _env(), "runtime": _runtime(), "collector": _collector(),
                  "logs": _logs(now)}))
    return 0


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="[%(levelname)s] %(message)s")
    sys.exit(main())
