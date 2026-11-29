"""migrate_config.py — 把旧版单场馆 config.toml 一键迁移成多场馆结构。

    python migrate_config.py            # 迁移（先备份，再校验，最后原子替换）
    python migrate_config.py --dry-run  # 只打印迁移结果，不写任何文件
    python migrate_config.py --rollback # 用最近一次备份还原

不经过人工复制粘贴：迁移结果会先解析校验，确认羽毛球参数一字未改、
用户信息与 Token 保留、调优参数一致，才会替换原文件；任何一步失败都保持原文件不动。
"""
from __future__ import annotations

import argparse
import shutil
import sys
from datetime import datetime
from pathlib import Path

import config_model
from utils import CONFIG_PATH, read_config_dict, replace_config_file, tomllib_loads

BACKUP_SUFFIX = "bak-migrate-"


def _fail(message: str) -> int:
    print(f"❌ {message}", file=sys.stderr)
    return 1


def _backup(path: Path) -> Path:
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    backup = path.with_name(f"{path.name}.{BACKUP_SUFFIX}{stamp}")
    shutil.copy2(path, backup)
    return backup


def _verify(before: dict, after: dict) -> list[str]:
    """迁移只允许改变结构；这些内容必须原样保留。"""
    problems: list[str] = []
    if before.get("user") != after.get("user"):
        problems.append("[user] 内容发生变化")
    if "tuning" in after and before.get("tuning") != after.get("tuning"):
        problems.append("[tuning] 内容发生变化")
    # offset_days 会被搬到场馆段，比较时去掉它，其余 [order] 内容必须一致
    old_order = {k: v for k, v in (before.get("order") or {}).items() if k != "offset_days"}
    if old_order != (after.get("order") or {}):
        problems.append("[order] 内容发生变化")

    old_gym = before.get("gym") or {}
    old_auto = before.get("auto") or {}
    new = (after.get("venues") or {}).get("badminton") or {}
    new_auto = new.get("auto") or {}

    if str(old_gym.get("id", "")) != str(new.get("id", "")):
        problems.append("羽毛球馆 id 变化")
    if str(old_gym.get("name", "")) != str(new.get("name", "")):
        problems.append("羽毛球馆名称变化")
    if int((before.get("order") or {}).get("offset_days", 1)) != int(new.get("offset_days", -1)):
        problems.append("offset_days 变化")
    for key in ("slot_start", "slot_end", "save_order_at", "refresh_at"):
        if key in old_auto and str(old_auto[key]) != str(new_auto.get(key, "")):
            problems.append(f"[auto].{key} 变化")
    old_courts = {str(k): str(v) for k, v in (before.get("courts") or {}).items()}
    new_courts = {str(k): str(v) for k, v in (new.get("courts") or {}).items()
                  if str(k) in old_courts}
    if old_courts != new_courts:
        problems.append("羽毛球场地映射变化")
    if "court_order" in old_auto and "court_order" in new_auto:
        problems.append("旧版多场地数组被保留")
    return problems


def _summary(before: dict, after: dict) -> list[str]:
    auto = (after["venues"]["badminton"].get("auto") or {})
    tennis = after["venues"]["tennis"]
    lines = [
        f"羽毛球：{len(after['venues']['badminton']['courts'])} 个场地，"
        f"目标 {auto.get('court_no') or '未选择'}，"
        f"时段 {auto.get('slot_start')}-{auto.get('slot_end')}，"
        f"触发 {auto.get('save_order_at')}，"
        f"跨天自动 {'开' if auto.get('daily_restart') else '关'}",
        f"网球：{len(tennis['courts'])} 个场地（含练习场 A/B），初始未选目标场地，"
        f"跨天自动 {'开' if (tennis.get('auto') or {}).get('daily_restart') else '关'}",
        f"Token：{'已保留' if (after.get('order') or {}).get('token') else '空（需要重新获取）'}",
        "已删除 [tuning]：代码从不读取这段，参数已内置为默认值",
    ]
    return lines


def migrate(path: Path = CONFIG_PATH, *, dry_run: bool = False) -> int:
    if not path.exists():
        return _fail(f"找不到 {path}")
    text = path.read_text(encoding="utf-8")
    if _already_migrated(text):
        print("ℹ 已经是多场馆结构，无需迁移。")
        return 0

    migrated = config_model.migrate_text(text)
    if migrated is None:
        return _fail(
            f"[{path.name}] 不是可直接迁移的旧版单场馆配置"
            "（只支持润杨羽毛球馆，且需要 [auto] 段）。请参照 config.example.toml 手工处理。")

    try:
        before = tomllib_loads(text)
        after = tomllib_loads(migrated)
    except Exception as exc:
        return _fail(f"迁移结果无法解析，已放弃：{exc}")

    problems = _verify(before, after)
    if problems:
        return _fail("迁移校验未通过（原文件未改动）：\n  - " + "\n  - ".join(problems))

    print("迁移结果：")
    for line in _summary(before, after):
        print(f"  {line}")

    if dry_run:
        print("\n--- 迁移后的 config.toml（--dry-run，未写入）---\n")
        print(migrated)
        return 0

    backup = _backup(path)
    print(f"\n已备份：{backup.name}")
    try:
        previous = path.stat()
        replace_config_file(path, migrated, previous, preserve_mtime=False)
    except Exception as exc:
        return _fail(f"写回失败，原文件未改动：{exc}")
    try:
        read_config_dict(path)          # 落盘后再读一次，确认文件可用
    except Exception as exc:
        shutil.copy2(backup, path)
        return _fail(f"写回后无法读取，已用备份还原：{exc}")
    print(f"✅ 已迁移 {path.name}。回退：python migrate_config.py --rollback")
    return 0


def _already_migrated(text: str) -> bool:
    try:
        data = tomllib_loads(text)
    except Exception:
        return False
    return "venues" in data and "courts" not in data


def rollback(path: Path = CONFIG_PATH) -> int:
    backups = sorted(path.parent.glob(f"{path.name}.{BACKUP_SUFFIX}*"))
    if not backups:
        return _fail(f"找不到 {path.name} 的迁移备份")
    latest = backups[-1]
    shutil.copy2(latest, path)
    print(f"✅ 已用 {latest.name} 还原 {path.name}")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="把旧版单场馆 config.toml 迁移成多场馆结构")
    parser.add_argument("--config", type=Path, default=CONFIG_PATH, help="配置文件路径")
    parser.add_argument("--dry-run", action="store_true", help="只显示迁移结果，不写文件")
    parser.add_argument("--rollback", action="store_true", help="用最近一次备份还原")
    args = parser.parse_args(argv)
    if args.rollback:
        return rollback(args.config)
    return migrate(args.config, dry_run=args.dry_run)


if __name__ == "__main__":
    sys.exit(main())
