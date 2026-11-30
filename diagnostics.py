"""Small local diagnostic snapshot.

    Usage:
        python diagnostics.py

    Prints a Markdown report to stdout. It never uploads anything and never
    includes the token value, config.toml contents or request bodies.
"""
from __future__ import annotations

import importlib.metadata
import logging
import re
import socket
import subprocess
import sys
from datetime import datetime, timedelta

from config import ROOT
from engine import engine
from engine import MITM_HOST, MITM_PORT

LOG_FILE = ROOT / "logs" / "debug.log"
LOG_WINDOW_MIN = 10
MAX_LOG_LINES = 200
STAGE_LINES = 80
DEPENDENCIES = ("pywinauto", "comtypes", "pywin32", "mitmproxy",
                "curl_cffi", "opencv-python", "pillow", "numpy", "fastapi", "uvicorn")
SUSPICIOUS = (
    "[refresh]", "[自检]", "[PROFILE]", "[TOKEN]", "Token 获取失败", "鉴权失败",
    "mitmdump", "[mitm]", "[kill-port]", "Traceback", "异常", "超时", "未确认",
    "拒绝访问", "失败",
)
DROP_PHRASES = ("params=", "json=", "← 下单", "cookie", "set-cookie", "token=")
MITM_HINT = "规则模式/Allow（Go 不会向非规则流量提供 /__mitmproxy__/hint）"


def _run(argv: list[str]) -> subprocess.CompletedProcess | None:
    try:
        return subprocess.run(
            argv, cwd=ROOT, capture_output=True, text=True, timeout=10,
            encoding="utf-8", errors="replace", stdin=subprocess.DEVNULL)
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def _git(*args: str) -> str | None:
    result = _run(["git", *args])
    if result is None or result.returncode != 0:
        return None
    return result.stdout.strip()


def _collect_git() -> dict:
    status = _git("status", "--porcelain") or ""
    files = sorted(line[3:].strip().split(" -> ")[-1]
                   for line in status.splitlines() if line.strip())
    return {
        "head": _git("rev-parse", "--short=8", "HEAD") or "未知",
        "branch": _git("rev-parse", "--abbrev-ref", "HEAD") or "未知",
        "last_commit": _git("log", "-1", "--format=%s (%ad)",
                            "--date=format:%Y-%m-%d %H:%M") or "未知",
        "dirty_files": files[:30],
    }


def _collect_env() -> dict:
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


def _collect_runtime() -> dict:
    snapshot = engine.snapshot()
    jobs = snapshot.get("jobs") or {}
    config_data = snapshot.get("config") or {}
    venue_jobs = jobs.get("venues") or {}
    names = {key: (value or {}).get("name") or key
             for key, value in (config_data.get("venues") or {}).items()}

    def by_venue(pick) -> str:
        parts = [f"{names.get(key, key)}：{text}"
                 for key, value in venue_jobs.items()
                 if (text := pick(value or {}))]
        return "；".join(parts) or "-"

    running = [f"{names.get(key, key)}/{name}"
               for key, group in venue_jobs.items()
               for name in ("auto", "leak", "refresh")
               if (group.get(name) or {}).get("running")]
    if (jobs.get("vid") or {}).get("running"):
        running.append("VID")
    order = engine.booking.current_order
    return {
        "running": running,
        "auto_phase": by_venue(lambda job: (job.get("auto") or {}).get("phase")),
        "auto_msg": by_venue(lambda job: (job.get("auto") or {}).get("msg")),
        "leak_msg": by_venue(lambda job: (job.get("leak") or {}).get("msg")),
        "vid_queue": int((jobs.get("vid") or {}).get("count") or 0),
        "order": (f"{names.get(order.venue, order.venue)} {order.court.name}"
                  if order is not None else "-"),
        "orders_msg": str((snapshot.get("orders") or {}).get("msg") or "正常"),
        "orders_count": len((snapshot.get("orders") or {}).get("orders") or []),
        "target_date": str((config_data.get("venues") or {}).get(
            engine.runtime.config.primary, {}).get("target_date") or "-"),
        "token_set": bool((config_data.get("order") or {}).get("token_set")),
        "courts": len(snapshot.get("courts") or []),
        "unconfirmed": getattr(order, "phase", "") == "unconfirmed",
    }


def _collect_mitm() -> dict:
    state = engine.mitm_state()
    traffic: object = "-"
    try:
        with socket.create_connection((MITM_HOST, MITM_PORT), timeout=0.5) as sock:
            sock.sendall(b"GET /__mitmproxy__/hint HTTP/1.0\r\nHost: proxy\r\n\r\n")
            match = re.search(r"(\d+)\s+flows?", sock.recv(65536).decode("utf-8", "replace"))
            traffic = f"{match.group(1)} 条" if match else "响应中未找到流量计数"
    except OSError as exc:
        traffic = f"读取失败：{type(exc).__name__}"
    return {
        "port_listening": bool(state.get("port_listening")),
        "proc_alive": bool(state.get("proc_alive")),
        "port": state.get("port"),
        "upstream": bool(state.get("upstream")),
        "flows": traffic,
        "hint": MITM_HINT,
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
    if level not in ("WARNING", "ERROR", "CRITICAL"):
        return False
    return any(keyword in message for keyword in SUSPICIOUS)


def _collect_logs(now: datetime) -> dict:
    cutoff = now - timedelta(minutes=LOG_WINDOW_MIN)
    stage: list[str] = []
    suspicious: list[str] = []
    rest: list[str] = []
    try:
        lines = LOG_FILE.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return {"stage": [], "suspicious": [], "lines": [], "total": 0, "dropped": 0}
    for raw_line in lines:
        entry = _parse_line(raw_line)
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
        elif level == "INFO" and any(keyword in message for keyword in
                                     ("会话刷新", "Token", "[mitm]", "[TOKEN]")):
            rest.append(line)
    total = len(rest)
    return {"stage": stage[-STAGE_LINES:], "suspicious": suspicious[-40:],
            "lines": rest[-MAX_LOG_LINES:], "total": total,
            "dropped": max(0, total - MAX_LOG_LINES)}


def collect_report() -> dict:
    now = datetime.now()
    return {
        "created_at": now.strftime("%Y-%m-%d %H:%M:%S"),
        "git": _collect_git(),
        "env": _collect_env(),
        "runtime": _collect_runtime(),
        "mitm": _collect_mitm(),
        "logs": _collect_logs(now),
    }


def _cell(value) -> str:
    return str(value).replace("|", "\\|").replace("\n", " ")


def _table(rows: list[tuple]) -> list[str]:
    return ["| 项目 | 值 |", "| --- | --- |",
            *[f"| {_cell(key)} | {_cell(value)} |" for key, value in rows]]


def render_markdown(report: dict) -> str:
    git, env, runtime, mitm, logs = (
        report["git"], report["env"], report["runtime"],
        report["mitm"], report["logs"])
    lines = [
        f"# [诊断] {report['created_at']}",
        "",
        "> 本地快照；不含 config.toml 全文、Token 值或请求体。",
        "",
        "## 期望 / 实际",
        "**期望**：（补充当时操作与预期）",
        "**实际**：（补充现象）",
        "",
        "## 可疑错误",
    ]
    lines += [f"- `{line}`" for line in logs["suspicious"]] or ["无"]
    lines += ["", "## 各阶段耗时"]
    lines += [f"- `{line}`" for line in logs["stage"]] or ["无"]
    lines += [
        "", "## 运行环境", "",
        *_table([
            ("采集时间", report["created_at"]),
            ("提交", f"{git['head']} @ {git['branch']}"),
            ("最近提交", git["last_commit"]),
            ("未提交文件", len(git["dirty_files"])),
            ("系统", env["platform"]),
            ("Python", env["python"]),
            ("依赖", "，".join(f"{name} {version}" for name, version in env["deps"]) or "未知"),
        ]),
        "", "## 运行状态", "",
        *_table([
            ("运行中的任务", "，".join(runtime["running"]) or "无"),
            ("自动模式", f"{runtime['auto_phase']}（{runtime['auto_msg']}）"),
            ("检漏状态", runtime["leak_msg"]),
            ("VID 队列", runtime["vid_queue"]),
            ("订单查询", f"{runtime['orders_count']} 条（{runtime['orders_msg']}）"),
            ("未确认订单", "有" if runtime["unconfirmed"] else "无"),
            ("在途订单", runtime["order"]),
            ("目标日期", runtime["target_date"]),
            ("Token 已配置", "是" if runtime["token_set"] else "否"),
            ("已缓存场地", runtime["courts"]),
        ]),
        "", "## mitm 代理", "",
        *_table([
            ("端口监听", "是" if mitm["port_listening"] else "否"),
            ("进程存活", "是" if mitm["proc_alive"] else "否"),
            ("监听端口", mitm["port"]),
            ("upstream", "已配置" if mitm["upstream"] else "无"),
            ("抓到的流量", mitm["flows"]),
            ("当前规则", mitm["hint"]),
        ]),
        "", f"## 最近 {LOG_WINDOW_MIN} 分钟日志", "",
    ]
    if logs["lines"]:
        dropped = f"，更早的 {logs['dropped']} 行已省略" if logs["dropped"] else ""
        lines += [f"共 {logs['total']} 行{dropped}。", "", "```text",
                  *logs["lines"], "```"]
    else:
        lines.append("无")
    if git["dirty_files"]:
        lines += ["", "<details><summary>未提交文件</summary>", "",
                  *[f"- {path}" for path in git["dirty_files"]], "", "</details>"]
    return "\n".join(lines) + "\n"


def main() -> int:
    print(render_markdown(collect_report()))
    return 0


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="[%(levelname)s] %(message)s")
    sys.exit(main())
