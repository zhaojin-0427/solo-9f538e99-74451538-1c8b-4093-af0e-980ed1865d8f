"""API 端到端测试：时钟、罚单、进球、离席、撤球、并发。"""
from __future__ import annotations

import os
import tempfile

import pytest
from fastapi.testclient import TestClient


@pytest.fixture()
def client(monkeypatch):
    tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
    tmp.close()
    monkeypatch.setenv("PENALTY_DB_PATH", tmp.name)
    from app.main import app
    from app import main as main_module
    main_module._store = None
    with TestClient(app) as c:
        yield c
    main_module._store = None
    os.unlink(tmp.name)


def _penalty(client, second, team, player):
    r = client.post("/api/penalties",
                    json={"game_second": second, "team": team, "player": player})
    assert r.status_code == 201, r.text
    return r.json()["data"]["ticket"]["ticket_no"]


def _goal(client, second, team, other):
    r = client.post("/api/goals",
                    json={"game_second": second, "team": team,
                          "other_team": other})
    assert r.status_code == 201, r.text
    return r.json()["data"]["goal"]["id"]


def _state(client):
    return client.get("/api/state").json()


def test_full_match_flow_and_lists(client):
    p1 = _penalty(client, 10, "A", "11")
    p2 = _penalty(client, 20, "A", "12")
    p3 = _penalty(client, 30, "A", "13")
    st = _state(client)
    assert st["clock"] == 30
    assert [p["ticket_no"] for p in st["timing"]] == [p1, p2]
    assert [p["ticket_no"] for p in st["waiting"]] == [p3]
    assert st["releasable"] == []

    # 时钟回退被拒
    r = client.post("/api/clock/advance", json={"game_second": 25})
    assert r.status_code == 409
    # 推进到 130：p1 到期、p3 补位
    r = client.post("/api/clock/advance", json={"game_second": 130})
    assert r.status_code == 201
    st = r.json()["data"]
    assert [p["ticket_no"] for p in st["releasable"]] == [p1]
    assert [p["ticket_no"] for p in st["timing"]] == [p2, p3]

    # 过滤器
    r = client.get("/api/penalties", params={"status": "ended"})
    assert [p["ticket_no"] for p in r.json()["penalties"]] == [p1]


def test_clock_never_goes_backward_on_events(client):
    _penalty(client, 100, "A", "1")
    r = client.post("/api/penalties",
                    json={"game_second": 99, "team": "A", "player": "2"})
    assert r.status_code == 409
    r = client.post("/api/goals",
                    json={"game_second": 99, "team": "A", "other_team": "B"})
    assert r.status_code == 409


def test_release_rules_and_idempotent_reject(client):
    p1 = _penalty(client, 10, "A", "11")
    # 未结束不能放行
    r = client.post(f"/api/penalties/{p1}/release", json={"ticket_no": p1})
    assert r.status_code == 409 and "不能放行" in r.json()["detail"]

    client.post("/api/clock/advance", json={"game_second": 130})
    r = client.post(f"/api/penalties/{p1}/release",
                    json={"ticket_no": p1, "game_second": 130})
    assert r.status_code == 201, r.text
    # 同单只记一次
    r = client.post(f"/api/penalties/{p1}/release", json={"ticket_no": p1})
    assert r.status_code == 409 and "只记一次" in r.json()["detail"]
    # 未知单号
    r = client.post("/api/penalties/999/release", json={"ticket_no": 999})
    assert r.status_code == 404
    st = _state(client)
    assert st["releasable"] == []


def test_goal_short_handed_and_interleaved_revoke(client):
    """需求指定的自测：撤球与确认离席交错。"""
    p1 = _penalty(client, 10, "B", "1")    # 10~130
    p2 = _penalty(client, 20, "B", "2")    # 20~140
    p3 = _penalty(client, 40, "A", "9")    # 40~160
    # 60 秒 A 进球：B 在计 2 > A 在计 1，结束 B 最早的 p1
    g = _goal(client, 60, "A", "B")
    st = _state(client)
    t1 = next(p for p in st["penalties"] if p["ticket_no"] == p1)
    assert t1["end_reason"] == "goal" and t1["ended_at"] == 60
    # 70 秒凭单号确认 p1 离席（提前结束后可放行）
    r = client.post(f"/api/penalties/{p1}/release",
                    json={"ticket_no": p1, "game_second": 70})
    assert r.status_code == 201

    # 用旧版本撤球 -> 409 重试
    r = client.post(f"/api/goals/{g}/revoke",
                    json={"goal_id": g, "expected_version": 1})
    assert r.status_code == 409 and "重试" in r.json()["detail"]

    # 用最新版本撤球：重算后 70 秒时 p1 仍在计（10~130），
    # 已确认离席在当时不能放行 -> 驳回，保留原罚时
    version = _state(client)["version"]
    r = client.post(f"/api/goals/{g}/revoke",
                    json={"goal_id": g, "expected_version": version})
    assert r.status_code == 409 and "撤销被驳回" in r.json()["detail"]
    st = _state(client)
    t1 = next(p for p in st["penalties"] if p["ticket_no"] == p1)
    assert t1["end_reason"] == "goal" and t1["released"] is True
    assert all(not gl["revoked"] for gl in st["goals"])

    # 等到 p1 的自然到期时刻 130 之后再确认一张新罚单并撤球，
    # 验证“无冲突时撤球成功、按时序重算”
    p4 = _penalty(client, 130, "B", "3")   # 130 起算（p2 仍在计到 140）
    g2 = _goal(client, 150, "A", "B")      # 此时 B 在计 p2(至140,已到期?) ->
    # 140 已过：p2 到期，p4 在计；150 秒 B 在计 1 张，A 也 1 张，不触发提前结束
    st = _state(client)
    t4 = next(p for p in st["penalties"] if p["ticket_no"] == p4)
    assert t4["status"] == "timing"

    # 直接构造一个“到期后确认、再撤球仍合法”的场景：
    # 新进球 g3 在 155 秒使 B 仅剩 p4 在计（A 160 到期），此时不满足更多；
    # 改为登记 B 第二张罚单制造 2:1 后进球
    p5 = _penalty(client, 155, "B", "4")   # p4 在计，p5 候罚（p2 已结束名额空出？）
    st = _state(client)
    # p2 在 140 到期 -> p4 130 起算；155 时 p4 在计，名额有空 -> p5 直接起算
    t5 = next(p for p in st["penalties"] if p["ticket_no"] == p5)
    assert t5["status"] == "timing"
    g3 = _goal(client, 156, "A", "B")      # B 在计 2 > A 在计 1，提前结束 p4
    client.post("/api/clock/advance", json={"game_second": 260})  # 远超 p4 自然终点 250
    r = client.post(f"/api/penalties/{p4}/release",
                    json={"ticket_no": p4, "game_second": 260})
    assert r.status_code == 201
    version = _state(client)["version"]
    r = client.post(f"/api/goals/{g3}/revoke",
                    json={"goal_id": g3, "expected_version": version})
    assert r.status_code == 200, r.text
    st = _state(client)
    t4 = next(p for p in st["penalties"] if p["ticket_no"] == p4)
    # 重算：p4 未被提前结束，130~250 自然到期，260 秒的离席依然合法
    assert t4["end_reason"] == "expired" and t4["released"] is True
    assert next(gl for gl in st["goals"] if gl["id"] == g3)["revoked"] is True


def test_revoke_validation_errors(client):
    g = _goal(client, 60, "A", "B")
    version = _state(client)["version"]
    # 不存在的进球
    r = client.post("/api/goals/999/revoke",
                    json={"goal_id": 999, "expected_version": version})
    assert r.status_code == 404
    # 正常撤销
    r = client.post(f"/api/goals/{g}/revoke",
                    json={"goal_id": g, "expected_version": version})
    assert r.status_code == 200
    # 重复撤销
    r = client.post(f"/api/goals/{g}/revoke",
                    json={"goal_id": g, "expected_version": _state(client)["version"]})
    assert r.status_code == 409


def test_concurrent_revoke_only_latest_version_wins(client):
    g = _goal(client, 60, "A", "B")
    base = _state(client)["version"]
    # 并发两个撤销请求：版本相同，只有一个能赢
    import concurrent.futures

    def call():
        return client.post(f"/api/goals/{g}/revoke",
                           json={"goal_id": g, "expected_version": base})

    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: call(), range(2)))
    codes = sorted(r.status_code for r in results)
    assert codes == [200, 409]


def test_events_audit_log_and_health(client):
    _penalty(client, 10, "A", "11")
    assert client.get("/health").json() == {"status": "ok"}
    r = client.get("/api/events")
    kinds = [e["kind"] for e in r.json()["events"]]
    assert kinds == ["penalty"]


def test_input_validation(client):
    r = client.post("/api/penalties",
                    json={"game_second": -1, "team": "C", "player": ""})
    assert r.status_code == 422
    r = client.post("/api/goals",
                    json={"game_second": 5, "team": "A", "other_team": "A"})
    assert r.status_code == 422
