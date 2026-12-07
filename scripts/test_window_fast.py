import inspect
import logging
import time

from collector import window as w

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(message)s",
    datefmt="%H:%M:%S",
)

source = inspect.getsource(w._refresh)

a = source.index("        def nav_targets() -> list:")
b = source.index(
    "        end = time.monotonic() + min(2.0, remaining())",
    a,
)

source = source[:a] + '''        def nav_targets() -> list:
            api = iuia.iuia
            dll = iuia.UIA_dll
            condition = nav_condition

            for prop, value in (
                (dll.UIA_IsEnabledPropertyId, True),
                (dll.UIA_IsOffscreenPropertyId, False),
                (dll.UIA_IsInvokePatternAvailablePropertyId, True),
            ):
                condition = api.CreateAndCondition(
                    condition,
                    api.CreatePropertyCondition(prop, value),
                )

            t = time.monotonic()
            result = window.element.FindAll(scope, condition)

            log.info(
                "[FAST] 原生查询耗时 %.0fms，匹配数量=%d",
                (time.monotonic() - t) * 1000,
                result.Length,
            )

            return [
                UIAElementInfo(result.GetElement(i))
                for i in range(result.Length)
            ]

''' + source[b:]

ns = vars(w).copy()
ns["OPERATION_BUDGET"] = 8.0
exec(compile(source, "<fast-experiment>", "exec"), ns)

success = 0

for i in range(10):
    print(f"\\n========== ROUND {i+1}/10 ==========",
          flush=True)

    t = time.monotonic()
    sent = ns["_refresh"]()

    print(f"[RESULT] sent={sent}, "
          f"elapsed={time.monotonic()-t:.3f}s")

    if not sent:
        break

    success += 1
    if i < 9:
        time.sleep(5)

print(f"\\n[SUMMARY] {success}/10")
