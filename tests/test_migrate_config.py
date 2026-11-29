"""一键迁移脚本的行为验证：只通过命令行与文件内容观察。"""
from __future__ import annotations

import tomllib

import pytest

import migrate_config
from test_multi_venue import LEGACY


@pytest.fixture()
def legacy_config(tmp_path):
    path = tmp_path / "config.toml"
    path.write_text(LEGACY, encoding="utf-8")
    return path


def test_migrate_writes_new_structure_and_backs_up(legacy_config, capsys):
    assert migrate_config.main(["--config", str(legacy_config)]) == 0
    data = tomllib.loads(legacy_config.read_text(encoding="utf-8"))

    assert data["user"]["id"] == "U1"
    assert data["order"]["token"] == "tok-old-1111"
    assert data["venues"]["badminton"]["auto"]["court_no"] == "9"
    assert data["venues"]["badminton"]["auto"]["daily_restart"] is True
    assert data["venues"]["tennis"]["auto"]["daily_restart"] is False
    assert "court_no" not in data["venues"]["tennis"]["auto"]
    assert "tuning" not in data

    backups = list(legacy_config.parent.glob("config.toml.bak-migrate-*"))
    assert len(backups) == 1
    assert backups[0].read_text(encoding="utf-8") == LEGACY
    assert "已迁移" in capsys.readouterr().out


def test_migrate_is_idempotent(legacy_config, capsys):
    assert migrate_config.main(["--config", str(legacy_config)]) == 0
    migrated = legacy_config.read_text(encoding="utf-8")
    assert migrate_config.main(["--config", str(legacy_config)]) == 0
    assert legacy_config.read_text(encoding="utf-8") == migrated
    assert "无需迁移" in capsys.readouterr().out


def test_dry_run_changes_nothing(legacy_config, capsys):
    assert migrate_config.main(["--config", str(legacy_config), "--dry-run"]) == 0
    assert legacy_config.read_text(encoding="utf-8") == LEGACY
    assert not list(legacy_config.parent.glob("*.bak-migrate-*"))
    assert "[venues.tennis.courts]" in capsys.readouterr().out


def test_rollback_restores_backup(legacy_config):
    assert migrate_config.main(["--config", str(legacy_config)]) == 0
    assert migrate_config.main(["--config", str(legacy_config), "--rollback"]) == 0
    assert legacy_config.read_text(encoding="utf-8") == LEGACY


def test_unsupported_gym_is_refused_without_touching_file(tmp_path):
    path = tmp_path / "config.toml"
    text = LEGACY.replace("1297443858304540673", "9999999999999999999")
    path.write_text(text, encoding="utf-8")
    assert migrate_config.main(["--config", str(path)]) == 1
    assert path.read_text(encoding="utf-8") == text
    assert not list(tmp_path.glob("*.bak-migrate-*"))


def test_unparseable_file_is_refused(tmp_path):
    path = tmp_path / "config.toml"
    path.write_text("[courts\n1 = ", encoding="utf-8")
    assert migrate_config.main(["--config", str(path)]) == 1
    assert path.read_text(encoding="utf-8") == "[courts\n1 = "


def test_write_failure_keeps_original(legacy_config, monkeypatch):
    import utils

    def boom(*_args, **_kwargs):
        raise PermissionError("locked by editor")

    monkeypatch.setattr(utils.os, "replace", boom)
    assert migrate_config.main(["--config", str(legacy_config)]) == 1
    assert legacy_config.read_text(encoding="utf-8") == LEGACY
    assert not list(legacy_config.parent.glob("config.toml.tmp-*"))
