"""Temporary Windows probe. Load with -s for smoke tests, or run for refresh timing."""
import argparse
import asyncio
import json
import logging
from statistics import mean
from time import monotonic


def emit(**fields):
    print(json.dumps(fields), flush=True)


def response(flow):
    if flow.request.headers.get("X-Capture-Probe") == "smoke":
        emit(event="intercepted", scheme=flow.request.scheme, status=flow.response.status_code)


def metrics(samples):
    return {"mean_ms": round(mean(samples), 1) if samples else None,
            "max_ms": max(samples, default=None)}


async def benchmark(mode):
    from collector.app import Collector
    from collector.settings import Settings
    from server.core.auth import AuthError, AuthManager
    from server.core.device import Device

    collector = Collector(Settings(device_host="127.0.0.1"), mitm=False)
    refresh_window = collector.refresh_window
    initialized = asyncio.Event()
    device = Device(f"ws://127.0.0.1:{collector.settings.device_port}")
    auth = AuthManager(device, lambda: None)
    auth.on_change = initialized.set

    async def timed_window():
        nonlocal window_ms
        started = monotonic()
        sent = await refresh_window()
        window_ms = round((monotonic() - started) * 1000, 1) if sent else None
        return sent

    collector.refresh_window = timed_window
    task = asyncio.create_task(collector.run())
    try:
        await device.connect()
        emit(event="waiting_for_authorized_window", mode=mode)
        await asyncio.wait_for(initialized.wait(), 120)
        completed, windows = [], []
        for trial in range(1, 11):
            window_ms = None
            started = monotonic()
            try:
                await auth.refresh()
                outcome = "ok"
            except AuthError as error:
                outcome = {"窗口刷新失败": "window_failed", "获取 Token 超时": "capture_timeout"}.get(
                    str(error), "device_or_auth_failed")
            elapsed = round((monotonic() - started) * 1000, 1)
            if outcome == "ok":
                completed.append(elapsed)
            if window_ms is not None:
                windows.append(window_ms)
            emit(event="trial", mode=mode, trial=trial, outcome=outcome,
                 window_ms=window_ms, elapsed_ms=elapsed)
        emit(event="summary", mode=mode, attempts=10, success=len(completed),
             success_pct=len(completed) * 10, end_to_end=metrics(completed), window=metrics(windows))
    finally:
        await auth.close()
        await device.close()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("local", "clash"))
    logging.disable(logging.CRITICAL)
    asyncio.run(benchmark(parser.parse_args().mode))
