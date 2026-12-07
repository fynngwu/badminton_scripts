"""独立实验：验证网页刷新后 UIA 控件能否复用。"""

import inspect
import logging
import time
from textwrap import indent

from collector import window as w

ROUNDS = 10
INTERVAL = 5.0

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(message)s",
    datefmt="%H:%M:%S",
)

# 读取原有刷新函数，仅在内存中修改。
source = inspect.getsource(w._refresh)

start = "        end = time.monotonic() + min(2.0, remaining())"
end = '        stage = "调用导航"'

assert source.count(start) == 1
assert source.count(end) == 1

a = source.index(start)
b = source.index(end, a)
original = source[a:b].rstrip()

replacement = '''        if cache:
            if cache["hwnd"] != hwnd:
                raise RuntimeError("窗口句柄改变，结束实验")
            target = cache["target"]
            log.info("[CACHE] HIT: 直接复用导航控件")
            log_stage()
        else:
            log.info("[CACHE] MISS: 首次搜索导航控件")
''' + indent(original, "    ") + '''
            cache["hwnd"] = hwnd
            cache["target"] = target
            log.info("[CACHE] 控件已缓存")

'''

source = source[:a] + replacement + source[b:]

# 独立命名空间，不影响正式模块。
ns = vars(w).copy()
ns["cache"] = {}
ns["OPERATION_BUDGET"] = 8.0
exec(compile(source, "<cache-experiment>", "exec"), ns)

# 保持同一个 COM 环境，避免控件跨线程失效。
w.comtypes.CoInitializeEx()
success = 0

try:
    for i in range(ROUNDS):
        print(f"\n========== ROUND {i+1}/{ROUNDS} ==========",
              flush=True)

        t = time.monotonic()
        sent = ns["_refresh"]()
        elapsed = time.monotonic() - t

        print(f"[RESULT] sent={sent}, elapsed={elapsed:.3f}s",
              flush=True)

        if not sent:
            print("[STOP] 刷新失败，结束实验")
            break

        success += 1
        if i + 1 < ROUNDS:
            time.sleep(INTERVAL)
finally:
    ns["cache"].clear()
    w.comtypes.CoUninitialize()

print(f"\n[SUMMARY] {success}/{ROUNDS} 成功发送 Ctrl+R")
