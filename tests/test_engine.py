"""引擎级单元测试：罚时规则与重算逻辑。"""
from __future__ import annotations

from app.engine import simulate


def ev(eid, kind, second, team=None, other_team=None, player=None, payload=None):
    return {"id": eid, "kind": kind, "game_second": second,
            "team": team, "other_team": other_team, "player": player,
            "payload": payload}


def _by_id(snap):
    return snap.penalties


def test_max_two_timing_third_waits_then_fills_in_registration_order():
    events = [
        ev(1, "penalty", 10, team="A", player="11"),
        ev(2, "penalty", 20, team="A", player="12"),
        ev(3, "penalty", 30, team="A", player="13"),
    ]
    snap = simulate(events)
    p1, p2, p3 = (_by_id(snap)[i] for i in (1, 2, 3))
    assert p1.status == "timing" and (p1.started_at, p1.ends_at) == (10, 130)
    assert p2.status == "timing" and (p2.started_at, p2.ends_at) == (20, 140)
    assert p3.status == "waiting" and p3.started_at is None
    assert [p["ticket_no"] for p in snap.waiting()] == [3]

    # 推进到 130：1 号到期，3 号立刻按登记顺序补位起算
    events.append(ev(4, "clock_tick", 130))
    snap = simulate(events)
    p1, p3 = _by_id(snap)[1], _by_id(snap)[3]
    assert p1.status == "ended" and p1.end_reason == "expired"
    assert p3.status == "timing" and (p3.started_at, p3.ends_at) == (130, 250)
    assert snap.releasable()[0]["ticket_no"] == 1


def test_same_second_expiry_processed_before_registration():
    # 1 号 10~130，2 号 20~140，3 号 25 起候罚；130 秒同时登记 4 号。
    # 到期先于登记：130 秒先放 1 号、3 号补位，再决定 4 号是否在计。
    events = [
        ev(1, "penalty", 10, team="A", player="11"),
        ev(2, "penalty", 20, team="A", player="12"),
        ev(3, "penalty", 25, team="A", player="13"),
        ev(4, "penalty", 130, team="A", player="14"),
    ]
    snap = simulate(events)
    p3, p4 = _by_id(snap)[3], _by_id(snap)[4]
    assert p3.status == "timing" and p3.started_at == 130
    # 3 号补位后名额再次占满，4 号继续候罚
    assert p4.status == "waiting"
    assert [p["ticket_no"] for p in snap.waiting()] == [4]


def test_goal_ends_earliest_timing_when_scored_team_has_more():
    events = [
        ev(1, "penalty", 10, team="B", player="1"),
        ev(2, "penalty", 20, team="B", player="2"),
        ev(3, "penalty", 40, team="A", player="9"),
        ev(4, "goal", 60, team="A", other_team="B"),
    ]
    snap = simulate(events)
    p1, p2 = _by_id(snap)[1], _by_id(snap)[2]
    # B 在计 2 张 > A 在计 1 张：结束 B 最早起算的 1 号
    assert p1.status == "ended" and p1.end_reason == "goal" and p1.ended_at == 60
    assert p2.status == "timing"


def test_goal_does_not_end_penalty_when_counts_equal():
    events = [
        ev(1, "penalty", 10, team="B", player="1"),
        ev(2, "penalty", 10, team="A", player="9"),
        ev(3, "goal", 50, team="A", other_team="B"),
    ]
    snap = simulate(events)
    assert _by_id(snap)[1].status == "timing"
    assert snap.violations == []


def test_same_second_start_ordering_uses_registration_order():
    # 1、2 号先占满；3、4 号候罚。1、2 号同秒（130）到期，
    # 3、4 号同秒起算，顺序按登记 id。
    events = [
        ev(1, "penalty", 10, team="A", player="1"),
        ev(2, "penalty", 10, team="A", player="2"),
        ev(3, "penalty", 30, team="A", player="3"),
        ev(4, "penalty", 35, team="A", player="4"),
        ev(5, "clock_tick", 130),
    ]
    snap = simulate(events)
    p3, p4 = _by_id(snap)[3], _by_id(snap)[4]
    assert (p3.started_at, p4.started_at) == (130, 130)
    assert snap.timing()[0]["ticket_no"] == 3


def test_release_violation_detected_in_replay():
    events = [
        ev(1, "penalty", 10, team="A", player="1"),
        ev(2, "release", 50, payload={"penalty_id": 1}),       # 还在计时，非法
        ev(3, "clock_tick", 200),                              # 130 自然到期
        ev(4, "release", 200, payload={"penalty_id": 1}),      # 合法确认
        ev(5, "release", 210, payload={"penalty_id": 1}),      # 重复确认
    ]
    snap = simulate(events)
    assert len(snap.violations) == 2
    assert "cannot leave yet" in snap.violations[0]
    assert "already released" in snap.violations[1]
    assert snap.penalties[1].released is True


def test_revoke_goal_restores_penalty_timeline():
    # 60 秒的进球提前结束 1 号；撤销后 1 号应恢复为在计，130 秒自然到期。
    events = [
        ev(1, "penalty", 10, team="B", player="1"),
        ev(2, "penalty", 20, team="B", player="2"),
        ev(3, "penalty", 40, team="A", player="9"),
        ev(4, "goal", 60, team="A", other_team="B"),
        ev(5, "goal_revoked", 90, payload={"goal_id": 4}),
        ev(6, "clock_tick", 130),
    ]
    snap = simulate(events)
    p1 = _by_id(snap)[1]
    assert p1.status == "ended" and p1.end_reason == "expired"
    assert (p1.started_at, p1.ended_at) == (10, 130)
    assert snap.goals[0].revoked is True
    assert snap.violations == []


def test_revoke_rejected_when_confirmed_release_would_be_invalid():
    # 进球在 60 秒提前结束 1 号，70 秒确认离席；撤销该球会让 1 号在 70 秒
    # 仍处于在计状态 -> 重放出现冲突。
    events = [
        ev(1, "penalty", 10, team="B", player="1"),
        ev(2, "penalty", 20, team="B", player="2"),
        ev(3, "penalty", 40, team="A", player="9"),
        ev(4, "goal", 60, team="A", other_team="B"),
        ev(5, "release", 70, payload={"penalty_id": 1}),
        ev(6, "goal_revoked", 90, payload={"goal_id": 4}),
    ]
    snap = simulate(events)
    # 候选重放中 70 秒的离席不合法，引擎不写 released；
    # 真实存储里撤销事件会被 API 驳回、根本不写入（由 API 测试覆盖）。
    assert snap.violations and "cannot leave yet" in snap.violations[0]
    assert _by_id(snap)[1].released is False


def test_goal_revoked_after_natural_expiry_stays_valid():
    # 进球提前结束 1 号，但直到 130 秒（其自然到期时刻）之后才确认离席，
    # 此时撤销进球不会与离席冲突。
    events = [
        ev(1, "penalty", 10, team="B", player="1"),
        ev(2, "penalty", 20, team="B", player="2"),
        ev(3, "penalty", 40, team="A", player="9"),
        ev(4, "goal", 60, team="A", other_team="B"),
        ev(5, "clock_tick", 140),
        ev(6, "release", 140, payload={"penalty_id": 1}),
        ev(7, "goal_revoked", 150, payload={"goal_id": 4}),
    ]
    snap = simulate(events)
    assert snap.violations == []
    assert _by_id(snap)[1].end_reason == "expired"


def test_clock_never_goes_backward_is_data_driven():
    # 事件乱序写入也能按 (second, id) 正确重放，时钟取最大秒。
    events = [
        ev(2, "clock_tick", 200),
        ev(1, "penalty", 10, team="A", player="1"),
    ]
    snap = simulate(events)
    assert snap.clock == 200
    assert _by_id(snap)[1].status == "ended"
