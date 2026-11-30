from __future__ import annotations

import json
import sys
import traceback

from refresh_flow import refresh
from win_input import emit


def main(argv: list[str]) -> int:
    if len(argv) != 5:
        emit("CRITICAL", "[refresh] worker 参数数量错误")
        print(json.dumps({"sent": False, "stage": "参数错误"}), flush=True)
        return 2
    try:
        result = refresh(argv[1], argv[2], argv[3], float(argv[4]))
    except Exception:
        emit("CRITICAL", "[refresh] worker 未捕获异常:\n" + traceback.format_exc())
        result = {"sent": False, "stage": "异常退出", "release_ok": None}
    print(json.dumps(result, ensure_ascii=False), flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
