"""多场馆预约的离线行为验证。

    每条测试对应提示词第 10 节的一个验证项，只通过公开接口观察行为：
    Engine 的公开方法、app 的 HTTP 接口，以及发给「假服务端」的请求。
    真实预约/取消与高频网络请求一律不在本文件内发生。
"""
from __future__ import annotations

import asyncio
import contextlib
from datetime import datetime, timedelta

import pytest

from conftest import iso, load_api
from state import BookingRules


# ══════════════════════════════════════════════════════
# 2. 同编号场地不互相覆盖（缓存按 场馆+日期+场地 区分）
# ══════════════════════════════════════════════════════
@pytest.mark.asyncio
async def test_same_court_number_on_two_venues_does_not_collide(engine_obj, server, monkeypatch):
    import booking as booking_module

    async def fake_query(venue, court, date, token, user_id, timeout=4.0, quiet=False):
        return {"ok": True, "auth_fail": False,
                "avail": {"19:00": "1" if venue.category == "badminton" else "2"},
                "blocks": [], "rules": BookingRules.from_query(load_api()["time_config"])}

    monkeypatch.setattr(booking_module, "get_order_once", fake_query)
    date = iso(1)
    await engine_obj.booking.publish_refresh("badminton", engine_obj.runtime.gym("badminton").court("3"), {"ok": True, "avail": {"19:00": "1"}, "blocks": []}, date)
    await engine_obj.booking.publish_refresh("tennis", engine_obj.runtime.gym("tennis").court("3"), {"ok": True, "avail": {"19:00": "2"}, "blocks": []}, date)

    assert engine_obj.runtime.schedules[("badminton", date, "3")]["avail"] == {"19:00": "1"}
    assert engine_obj.runtime.schedules[("tennis", date, "3")]["avail"] == {"19:00": "2"}
    # 缓存键里带场馆：两个"3号场"各存一份，互不覆盖
    assert {k[0] for k in engine_obj.runtime.schedules if k[2] == "3"} == {"badminton", "tennis"}


# ══════════════════════════════════════════════════════
# 3. 网球 A/B 练习场：显示、选择与身份传递
# ══════════════════════════════════════════════════════
@pytest.mark.asyncio
async def test_tennis_practice_courts_keep_their_identity(engine_obj, server, monkeypatch, with_token):
    state = await engine_obj.booking.reserve("tennis", "A", "13:00", "14:00", iso(1))
    assert state["accepted"] is True, state
    assert state["name"] == "练习场A场" and state["court"] == "A"

    # 下单时透传的是 A 场自己的 groundId 与显示名称
    for _ in range(100):
        if server.saved_orders:
            break
        await asyncio.sleep(0.02)
    body = server.saved_orders[0]
    assert body["groundId"] == "1298267438957256705"
    assert body["groundName"] == "练习场A场"
    assert body["gymId"] == "1297442093383360513"
    assert body["groundType"] == "0"        # 下单 body 的 groundType 恒为字符串 "0"

    # 场地名独立保存，不是 court_no + "号场"
    tennis = engine_obj.runtime.gym("tennis")
    assert tennis.court("B").name == "练习场B场"
    assert [c.no for c in tennis.courts] == ["1", "2", "3", "4", "5", "6", "7", "A", "B"]


def test_ground_ids_match_the_har(engine_obj):
    api = load_api()
    expected = {r["id"]: r["name"] for r in api["ground_page"]["records"]}
    tennis = engine_obj.runtime.gym("tennis")
    assert {c.id for c in tennis.courts} == set(expected)
    # 显示名称独立保存：A/B 是练习场，其余按服务端「N号场」
    assert {c.name for c in tennis.courts} == {
        "1号场", "2号场", "3号场", "4号场", "5号场", "6号场", "7号场",
        "练习场A场", "练习场B场"}


# ══════════════════════════════════════════════════════
# 4. 网球 22:30–23:00 是合法时段（运营到 23:00）
# ══════════════════════════════════════════════════════
@pytest.mark.asyncio
async def test_tennis_accepts_last_slot_until_2300(engine_obj, server, with_token):
    rules = BookingRules.from_query(load_api()["time_config"])
    assert rules.open_hhmm() == ("08:00", "23:00")
    engine_obj.runtime.state("tennis").rules = rules

    late = await engine_obj.booking.reserve("tennis", "1", "22:30", "23:00", iso(1))
    assert late["accepted"] is True
    for _ in range(100):
        if engine_obj.booking.current_order is None and server.saved_orders:
            break
        await asyncio.sleep(0.02)
    assert server.saved_orders[0]["startTime"].endswith(" 22:30:00")
    assert server.saved_orders[0]["endTime"].endswith(" 23:00:00")

    # 超出运营结束时间的时段被拒绝，且不会发出下单请求
    over = await engine_obj.booking.reserve("tennis", "1", "22:30", "23:30", iso(2))
    assert over["accepted"] is False and "23:00" in over["msg"]
    assert len(server.saved_orders) == 1


def test_query_response_defines_rules(engine_obj):
    rules = BookingRules.from_query(load_api()["time_config"])
    assert rules.block == 30 and rules.max_minutes == 120
    assert rules.to_dict()["open"] == ("08:00", "23:00")


# ══════════════════════════════════════════════════════
# 5. 切换场馆后预约偏好正确恢复
# ══════════════════════════════════════════════════════
def test_each_venue_keeps_its_own_plan(engine_obj):
    assert engine_obj.runtime.gym("badminton").auto.court_no == "8"
    assert engine_obj.runtime.gym("badminton").auto.daily_restart is True
    assert engine_obj.runtime.gym("tennis").auto.court_no == ""      # 网球初始未选场地
    assert engine_obj.runtime.gym("tennis").auto.slot_start == "13:00"
    assert engine_obj.runtime.gym("tennis").auto.daily_restart is False


@pytest.mark.asyncio
async def test_venue_plans_are_written_independently(engine_obj, workdir):
    await engine_obj.update_auto_config("tennis", "18:00", "19:30", "20:00:06", "B")
    engine_obj.reload_config(force=True)
    assert engine_obj.runtime.gym("tennis").auto.court_no == "B"
    assert engine_obj.runtime.gym("tennis").auto.slot_start == "18:00"
    # 羽毛球完全不受影响
    assert engine_obj.runtime.gym("badminton").auto.court_no == "8"
    assert engine_obj.runtime.gym("badminton").auto.slot_start == "16:00"
    # 其它段落与注释仍在
    text = (workdir / "config.toml").read_text(encoding="utf-8")
    assert "[venues.tennis.auto]" in text and "[venues.badminton.courts]" in text


# ══════════════════════════════════════════════════════
# 6. 切换场馆 / 修改另一场馆配置不影响已启动的任务
# ══════════════════════════════════════════════════════
@pytest.mark.asyncio
async def test_started_plan_survives_config_edits(engine_obj, server, with_token):
    started = await engine_obj.automation.start_auto("badminton")
    assert started["ok"] is True
    plan = engine_obj.runtime.state("badminton").auto.plan
    assert plan.court.no == "8" and plan.venue == "badminton"

    # 另一个场馆改配置：已启动的计划不变
    await engine_obj.update_auto_config("tennis", "18:00", "19:30", "20:00:06", "1")
    engine_obj.reload_config(force=True)
    assert engine_obj.runtime.state("badminton").auto.plan is plan
    assert engine_obj.runtime.state("badminton").auto.plan.court.no == "8"

    await engine_obj.automation.stop_auto("badminton")


@pytest.mark.asyncio
async def test_refresh_tasks_are_per_venue(engine_obj, server, monkeypatch, with_token):
    import booking as booking_module

    async def slow_query(venue, court, date, token, user_id, timeout=4.0, quiet=False):
        await asyncio.sleep(0.05)
        return {"ok": True, "auth_fail": False, "avail": {}, "blocks": [],
                "rules": BookingRules.from_query(load_api()["time_config"])}

    monkeypatch.setattr(booking_module, "get_order_once", slow_query)
    a = await engine_obj.booking.start_refresh("badminton", iso(1))
    b = await engine_obj.booking.start_refresh("tennis", iso(1))
    assert a["ok"] and b["ok"]
    assert engine_obj.booking.refresh_state("badminton")["running"]
    assert engine_obj.booking.refresh_state("tennis")["running"]

    # 停止羽毛球刷新不影响网球
    await engine_obj.booking.stop_refresh("badminton")
    assert not engine_obj.booking.refresh_state("badminton")["running"]
    assert engine_obj.booking.refresh_state("tennis")["running"]
    await engine_obj.booking.stop_refresh("tennis")


# ══════════════════════════════════════════════════════
# 7. 网球无法启动检漏
# ══════════════════════════════════════════════════════
@pytest.mark.asyncio
async def test_tennis_cannot_start_leak(engine_obj):
    result = await engine_obj.automation.start_leak("tennis")
    assert result["ok"] is False
    assert "检漏" in result["msg"]
    assert not engine_obj.runtime.jobs.running(("tennis", "leak"))
    assert "leak" not in engine_obj.venue_jobs("tennis")

    assert (await engine_obj.automation.start_leak("badminton"))["ok"] is True
    await engine_obj.automation.stop_leak("badminton")


# ══════════════════════════════════════════════════════
# 8. 未确认订单关联原始场馆，并阻止重复提交
# ══════════════════════════════════════════════════════
@pytest.mark.asyncio
async def test_unconfirmed_order_belongs_to_its_venue(engine_obj, server, with_token):
    # 查过一次场地后，规则来自服务端（08:00–23:00），不再受配置里预约时段占位影响
    engine_obj.runtime.state("badminton").rules = BookingRules.from_query(load_api()["time_config"])
    server.save_reply = {"success": False, "msg": "non-json", "uncertain": True}
    first = await engine_obj.booking.reserve("badminton", "8", "19:30", "21:30", iso(1))
    assert first["accepted"] is True, first

    order = engine_obj.booking.current_order
    for _ in range(100):
        if order.phase == "unconfirmed":
            break
        await asyncio.sleep(0.02)
    assert order.venue == "badminton"
    assert order.court.id == "1298273265650819073"

    # 另一场馆再下单：必须被拦下（全局订单协调），且提示归属场馆
    blocked = await engine_obj.booking.reserve("tennis", "1", "13:00", "14:00", iso(1))
    assert blocked["accepted"] is False
    assert "润杨羽毛球馆" in blocked["msg"]
    assert len(server.saved_orders) == 1          # 没有重复提交

    # 触发第四阶段：订单出现在列表里后，核对归属是羽毛球 8 号场
    server.orders = [{
        "id": "4242", "orderDate": f"{iso(1)} 19:30:00", "startTime": f"{iso(1)} 19:30:00",
        "endTime": f"{iso(1)} 21:30:00", "gymId": "1297443858304540673",
        "gymName": "润杨羽毛球馆", "groundName": "8号场", "groundId": "1298273265650819073",
        "status": 2, "isDeleted": 0, "cancelTime": None,
    }]
    await engine_obj.booking.refresh_orders()
    assert engine_obj.booking.current_order is None
    assert order.result == "created"


@pytest.mark.asyncio
async def test_order_matching_requires_same_venue(engine_obj):
    court = engine_obj.runtime.gym("tennis").court("3")
    row = {"gym_id": "1297443858304540673", "court_id": court.id, "court": "3号场",
           "date": "2026-12-01", "start": "13:00", "end": "14:00"}
    assert engine_obj.booking._order_matches(row, "tennis", "2026-12-01", court, "13:00", "14:00") is False
    row["gym_id"] = "1297442093383360513"
    assert engine_obj.booking._order_matches(row, "tennis", "2026-12-01", court, "13:00", "14:00") is True


# ══════════════════════════════════════════════════════
# 9. 跨天自动启动规则
# ══════════════════════════════════════════════════════
@pytest.mark.asyncio
async def test_daily_restart_follows_each_venue_switch(engine_obj, monkeypatch):
    started = []

    async def spy(venue):
        started.append(venue)
        return {"ok": True}

    monkeypatch.setattr(engine_obj.automation, "start_auto", spy)
    await engine_obj._daily_restart()
    assert started == ["badminton"]           # 网球默认关闭

    await engine_obj.update_auto_config("tennis", "13:00", "14:30", "20:00:06", "1", True)
    engine_obj.reload_config(force=True)
    started.clear()
    await engine_obj._daily_restart()
    assert started == ["badminton", "tennis"]


@pytest.mark.asyncio
async def test_tennis_auto_needs_a_target_court(engine_obj, with_token):
    result = await engine_obj.automation.start_auto("tennis")
    assert result["ok"] is False
    assert "目标场地" in result["msg"]
    assert not engine_obj.runtime.jobs.running(("tennis", "auto"))


# ══════════════════════════════════════════════════════
# 10. 原有羽毛球行为没有明显回归
# ══════════════════════════════════════════════════════
def test_badminton_legacy_defaults_are_unchanged(engine_obj):
    gym = engine_obj.runtime.gym("badminton")
    assert gym.id == "1297443858304540673"
    assert gym.auto.court_no == "8"
    assert [c.name for c in gym.courts] == [f"{n}号场" for n in range(1, 11)]
    assert engine_obj.runtime.jobs.tasks == {}


@pytest.mark.asyncio
async def test_badminton_auto_freezes_its_plan_and_uses_its_own_court(engine_obj, server, with_token):
    await engine_obj.automation.start_auto("badminton")
    plan = engine_obj.runtime.state("badminton").auto.plan
    assert plan.date == engine_obj.runtime.target_date("badminton")
    assert plan.config.court_no == "8"
    assert plan.gym.id == "1297443858304540673"
    await engine_obj.automation.stop_auto("badminton")
    assert engine_obj.runtime.state("badminton").auto.phase == "stopped"


def test_venue_identity_rejects_unknown_venue(engine_obj):
    with pytest.raises(KeyError):
        engine_obj.runtime.gym("basketball")


# ══════════════════════════════════════════════════════
# HTTP 接口：场馆归属由请求显式给出
# ══════════════════════════════════════════════════════
def test_http_api_scopes_requests_to_a_venue(engine_obj, monkeypatch):
    from fastapi.testclient import TestClient
    import app as app_module

    client = TestClient(app_module.app)

    state = client.get("/api/state").json()
    assert state["config"]["venue_order"] == ["badminton", "tennis"]
    assert state["config"]["venues"]["tennis"]["courts"]["A"] == "练习场A场"
    assert "leak" not in state["jobs"]["venues"]["tennis"]

    # 拒绝网球的检漏请求
    denied = client.put("/api/jobs/leak", json={"venue": "tennis", "running": True}).json()
    assert denied["ok"] is False and "检漏" in denied["msg"]

    # 未知场馆
    assert client.put("/api/jobs/auto", json={"venue": "x", "running": True}).status_code == 404

    # 网球某场地不属于该场馆
    monkeypatch.setattr(engine_obj.booking, "reserve", _record_reserve(engine_obj))
    bad = client.post("/api/reserve", json={"venue": "tennis", "court_no": "11",
                                            "start": "13:00", "end": "14:00"}).json()
    assert bad["accepted"] is False and "没有场地" in bad["msg"]

    # 两个页面可以同时选中不同场馆：服务端不保存当前场馆
    for venue in ("badminton", "tennis"):
        ok = client.patch("/api/config", json={"venue": venue, "offset_days": 1}).json()
        assert ok["ok"] is True


def _record_reserve(engine_obj):
    async def reserve(venue, court_no, start, end, date=None):
        gym = engine_obj.runtime.gym(venue)
        invalid = engine_obj.booking._check_slot(gym, date or engine_obj.runtime.target_date(venue),
                                         court_no, start, end)
        if invalid:
            return {"accepted": False, "kind": "err", "label": "❌ 无法预约", "msg": invalid}
        return {"accepted": True, "venue": venue, "court": court_no}
    return reserve


# ══════════════════════════════════════════════════════
# 配置写入保护
# ══════════════════════════════════════════════════════
@pytest.mark.asyncio
async def test_config_write_failure_leaves_file_intact(engine_obj, workdir, monkeypatch):
    path = workdir / "config.toml"
    before = path.read_text(encoding="utf-8")

    import config

    def boom(*_args, **_kwargs):
        raise PermissionError("locked by editor")

    monkeypatch.setattr(config.os, "replace", boom)
    with pytest.raises(RuntimeError):
        engine_obj.update_offset_days("tennis", 2)
    assert path.read_text(encoding="utf-8") == before
    assert not list(workdir.glob("config.toml.tmp-*"))


# ══════════════════════════════════════════════════════
# 实机回归：另一场馆等待自己的触发时刻，不阻止本场馆下单
# ══════════════════════════════════════════════════════
@pytest.mark.asyncio
@pytest.mark.parametrize("phase", ["waiting", "ordering"])
async def test_other_venue_auto_phase_does_not_block_order(engine_obj, phase):
    """网球等待 20:00:10 触发时，羽毛球 20:00:04 的订单仍可提交。"""
    engine_obj.runtime.state("tennis").auto.plan = engine_obj_gym_plan(engine_obj, "tennis")
    engine_obj.runtime.state("tennis").auto.phase = phase
    engine_obj.runtime.jobs.tasks[("tennis", "auto")] = asyncio.create_task(asyncio.sleep(30))

    order = engine_obj.booking.begin_order("auto", "badminton", engine_obj.runtime.gym("badminton").court("8"),
                                    iso(1), "19:30", "21:30")
    assert order is not None
    engine_obj.booking.release_order(order)
    for task in engine_obj.runtime.jobs.tasks.values():
        task.cancel()


def engine_obj_gym_plan(engine_obj, venue):
    from state import AutoPlan
    gym = engine_obj.runtime.gym(venue)
    return AutoPlan(venue=venue, gym=gym, date=engine_obj.runtime.target_date(venue),
                    court=gym.court("1"), config=gym.auto)


# ══════════════════════════════════════════════════════
# 审查中发现的问题：补上对应的行为验证
# ══════════════════════════════════════════════════════
@pytest.mark.asyncio
async def test_unconfirmed_order_refresh_does_not_block_inflight_requests(engine_obj, server, with_token):
    """核对上一笔未确认订单不能阻塞在飞请求，否则并发的下单请求会插队。"""
    engine_obj.runtime.state("badminton").rules = BookingRules.from_query(load_api()["time_config"])
    server.save_reply = {"success": False, "msg": "non-json", "uncertain": True}
    assert (await engine_obj.booking.reserve("badminton", "8", "19:30", "21:30", iso(1)))["accepted"] is True
    for _ in range(100):
        if engine_obj.booking.current_order and engine_obj.booking.current_order.phase == "unconfirmed":
            break
        await asyncio.sleep(0.02)

    # 核对需要查询订单；请求必须立即返回，而不是等查询完成
    blocked = engine_obj.booking._blocked_by_previous_order()
    assert blocked is not None and "正在核对" in blocked["msg"]
    assert server.of("getOrderPageListByParam") == []
    await asyncio.sleep(0)

    queued = await engine_obj.booking.reserve("tennis", "1", "13:00", "14:00", iso(1))
    assert queued["accepted"] is False and "未确认" in queued["msg"]
    assert len(server.saved_orders) == 1


@pytest.mark.asyncio
async def test_target_court_can_be_cleared(engine_obj):
    await engine_obj.update_auto_config("badminton", "16:00", "18:00", "20:00:06", "")
    engine_obj.reload_config(force=True)
    assert engine_obj.runtime.gym("badminton").auto.court_no == ""
    assert (await engine_obj.automation.start_auto("badminton"))["ok"] is False


@pytest.mark.asyncio
async def test_badminton_leak_runs_while_tennis_waits_for_trigger(
        engine_obj, monkeypatch, with_token):
    """网球只是等待 20:00:10 的触发时刻，不能暂停羽毛球检漏。"""
    engine_obj.runtime.state("tennis").auto.plan = engine_obj_gym_plan(engine_obj, "tennis")
    engine_obj.runtime.state("tennis").auto.phase = "waiting"
    engine_obj.runtime.jobs.tasks[("tennis", "auto")] = asyncio.create_task(asyncio.sleep(30))

    monkeypatch.setattr(engine_obj.automation, "_leak_dates", lambda now=None: [iso(1)])
    monkeypatch.setattr(engine_obj.automation, "_leak_paused", lambda now=None: False)
    monkeypatch.setattr(engine_obj.automation, "_leak_query_budget", lambda now: 10.0)
    queried = asyncio.Event()

    async def fake_refresh_one(*_args, **_kwargs):
        queried.set()
        return None, {"ok": True, "avail": {}}

    monkeypatch.setattr(engine_obj.booking, "refresh_one", fake_refresh_one)
    task = asyncio.create_task(engine_obj.automation._leak_loop("badminton"))
    try:
        await asyncio.wait_for(queried.wait(), timeout=5)
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
        for job in engine_obj.runtime.jobs.tasks.values():
            job.cancel()


@pytest.mark.asyncio
async def test_order_of_removed_venue_is_released_after_check(engine_obj, server, with_token):
    engine_obj.runtime.state("badminton").rules = BookingRules.from_query(load_api()["time_config"])
    server.save_reply = {"success": False, "msg": "non-json", "uncertain": True}
    assert (await engine_obj.booking.reserve("badminton", "8", "19:30", "21:30", iso(1)))["accepted"] is True
    for _ in range(100):
        if engine_obj.booking.current_order and engine_obj.booking.current_order.phase == "unconfirmed":
            break
        await asyncio.sleep(0.02)

    # 场馆从配置里删除后，订单核对完成即释放，不再永久阻塞另一个场馆
    engine_obj.runtime.config = engine_obj.runtime.config.__class__(**{
        **engine_obj.runtime.config.__dict__,
        "venues": {k: v for k, v in engine_obj.runtime.config.venues.items() if k != "badminton"}})
    server.orders = []
    engine_obj.booking.current_order.first_empty_at = datetime.now() - timedelta(seconds=60)
    await engine_obj.booking.refresh_orders()
    assert engine_obj.booking.current_order is None
    assert (await engine_obj.booking.reserve("tennis", "1", "13:00", "14:00", iso(1)))["accepted"] is True


def test_rules_come_from_the_server_once_queried(engine_obj):
    """查到场地之前用配置时段占位；查到之后以服务端运营时段与网格为准。"""
    assert engine_obj.runtime.state("tennis").rules is None
    assert engine_obj.runtime.rules("tennis").open_hhmm() == ("13:00", "14:30")

    engine_obj.runtime.state("tennis").rules = BookingRules.from_query(load_api()["time_config"])
    assert engine_obj.runtime.state("tennis").rules is not None
    assert engine_obj.runtime.rules("tennis").open_hhmm() == ("08:00", "23:00")
    assert engine_obj.public_config()["venues"]["tennis"]["rules_known"] is True


@pytest.mark.asyncio
async def test_repeated_unconfirmed_checks_do_not_break_the_request(engine_obj, server, with_token):
    """核对任务已在跑时再次请求下单，不能因为"任务已在运行"抛异常。"""
    engine_obj.runtime.state("badminton").rules = BookingRules.from_query(load_api()["time_config"])
    server.save_reply = {"success": False, "msg": "non-json", "uncertain": True}
    assert (await engine_obj.booking.reserve("badminton", "8", "19:30", "21:30", iso(1)))["accepted"] is True
    for _ in range(100):
        if engine_obj.booking.current_order and engine_obj.booking.current_order.phase == "unconfirmed":
            break
        await asyncio.sleep(0.02)

    first = engine_obj.booking._blocked_by_previous_order()
    second = engine_obj.booking._blocked_by_previous_order()      # 第二次：核对任务已在运行
    assert first is not None and second is not None
    assert second["accepted"] is False


def test_duplicate_table_headers_are_refused(engine_obj, workdir):
    path = workdir / "config.toml"
    text = path.read_text(encoding="utf-8")
    path.write_text(text + "\n[venues.tennis.auto]\n", encoding="utf-8")
    before = path.read_text(encoding="utf-8")
    with pytest.raises(RuntimeError, match="重复的表头"):
        engine_obj.update_offset_days("tennis", 2)
    assert path.read_text(encoding="utf-8") == before
