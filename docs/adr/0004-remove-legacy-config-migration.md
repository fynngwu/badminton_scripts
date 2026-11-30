# 移除旧配置迁移

## Status

Accepted

## Context

多场馆配置迁移曾在启动/热重载时自动执行，并保留 `migrate_config.py` 作为手动入口。当前使用的 `config.toml` 已经是 `[venues.badminton]` / `[venues.tennis]` 结构，迁移代码只服务一次性的旧版升级，且包含逐行扫描、备份、校验、回滚与双入口维护成本。

## Decision

- 删除 `migrate_text`、`migrate_config.py`、`LEGACY_MIGRATION_ERROR` 及所有旧结构分支。
- `config.toml` 只接受多场馆结构；解析失败时保留明确错误，不再猜测或改写。
- 旧版配置由用户按 `config.example.toml` 手工整理；git 历史保留旧实现。

## Consequences

- 配置解析与启动路径显著缩短，不再有两个迁移入口。
- 仍在旧结构的配置不会自动升级，需要人工处理。
