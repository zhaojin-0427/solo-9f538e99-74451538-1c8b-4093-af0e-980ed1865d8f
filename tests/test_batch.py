"""同秒记罚合批：提交次数、交错拆分、失败回滚、读隔离、HTTP 端到端。"""
from __future__ import annotations

import os
import sqlite3
import tempfile
import threading
import time

import pytest
from fastapi.testclient import TestClient

from app import schemas
from app.db import EventStore
from app.dispatch import PENALTY_GROUP, WriteDispatcher, WriteOp
from app.main import _goal_run, _penalty_run


# ---- 工具 ----------------------------------------------------------------


def _penalty_op(second, team, player):
    body = schemas.PenaltyIn(game_second=second, team=team, player=player)
    return WriteOp(PENALTY_GROUP, second, _penalty_run(body))


def _goal_op(second, team, other):
    body = schemas.GoalIn(game_second=second, team=team, other_team=other)
    return WriteOp(None, None, _goal_run(body))


def _wait_pending(disp, n, timeout=5.0):
    deadline = time.monotonic() + timeout
    while disp.pending() < n:
        assert time.monotonic() < deadline, f"队列没排到 {n} 单"
        time.sleep(0.005)


class _Gate:
    """占住排水工的阻塞单：放行前，后续写单只会在队列里越排越多。"""

    def __init__(self, dispatcher):
        self._entered = threading.Event()
        self._release = threading.Event()
        self._thread = threading.Thread(
            target=lambda: dispatcher.submit(WriteOp(None, None, self._run)),
            daemon=True)

    def _run(self, store):
        self._entered.set()
        assert self._release.wait(5), "gate 未及时放行"
        return "gate"

    def __enter__(self):
        self._thread.start()
        assert self._entered.wait(5), "gate 没有成为排水工"
        return self

    def __exit__(self, *exc):
        # 只放行不 join：gate 线程就是排水工，放行后还要接着处理
        # 队列里排起来的批次，由各用例 join 自己的投递线程即可。
        self._release.set()
        return False


def _submit_ordered(disp, ops):
    """多线程并发投递，用队列长度保证入队顺序 == ops 顺序（接单顺序）。"""
    results = [None] * len(ops)
    errors = [None] * len(ops)

    def job(i, op):
        _wait_pending(disp, i)
        try:
            results[i] = disp.submit(op)
        except Exception as exc:  # 失败用例要拿到每笔的异常
            errors[i] = exc

    threads = [threading.Thread(target=job, args=(i, op), daemon=True)
               for i, op in enumerate(ops)]
    for t in threads:
        t.start()
    return threads, results, errors


@pytest.fixture()
def store(tmp_path):
    s = EventStore(str(tmp_path / "batch.db"))
    yield s
    s.close()


# ---- 调度器级：提交次数 ---------------------------------------------------


def test_same_second_penalties_share_one_commit(store):
    """三笔同秒记罚排在一起 -> 合用一次 SQLite 提交，各拿各的单号/版本/名单。"""
    disp = WriteDispatcher(store)
    with _Gate(disp):
        ops = [_penalty_op(10, "A", "7"),
               _penalty_op(10, "A", "8"),
               _penalty_op(10, "A", "9")]
        threads, results, errors = _submit_ordered(disp, ops)
        _wait_pending(disp, 3)
    for t in threads:
        t.join(5)

    assert errors == [None] * 3
    # gate 自己的空事务 1 次 + 三笔同秒记罚合批 1 次
    assert store.commit_count == 2
    assert store.rollback_count == 0

    by_version = sorted(results, key=lambda r: r["version"])
    assert [r["version"] for r in by_version] == [1, 2, 3]
    for i, r in enumerate(by_version, start=1):
        # 每笔拿到自己的罚单号、版本和“记到该笔时”的名单
        assert r["ok"] is True and r["clock"] == 10
        assert r["data"]["ticket"]["ticket_no"] == i
        tickets = [p["ticket_no"] for p in r["data"]["state"]["penalties"]]
        assert tickets == list(range(1, i + 1))
    assert {p["player"] for p in results[-1]["data"]["state"]["penalties"]} == \
        {"7", "8", "9"}


def test_single_penalty_processed_on_its_turn_without_waiting(store):
    """单笔轮到就办：不等人、不成批，一次提交立即返回。"""
    disp = WriteDispatcher(store)
    r = disp.submit(_penalty_op(10, "A", "7"))
    assert r["ok"] is True and r["data"]["ticket"]["ticket_no"] == 1
    assert store.commit_count == 1
    assert disp.pending() == 0


def test_interleaved_goal_splits_penalty_batches(store):
    """记罚之间夹着进球就分开提交；不同秒的记罚也不并批；顺序不变。"""
    disp = WriteDispatcher(store)
    ops = [
        _penalty_op(10, "A", "1"),          # 批 1：单独一笔
        _goal_op(10, "A", "B"),             # 批 2：进球打断合批
        _penalty_op(10, "A", "2"),          # 批 3：同秒相邻两笔合一
        _penalty_op(10, "A", "3"),
        _penalty_op(20, "B", "4"),          # 批 4：秒数不同，不并批
    ]
    with _Gate(disp):
        threads, results, errors = _submit_ordered(disp, ops)
        _wait_pending(disp, 5)
    for t in threads:
        t.join(5)

    assert errors == [None] * 5
    # gate 1 次 + 上述 4 批
    assert store.commit_count == 5
    # 严格按接单顺序落库
    events = store.list_events()
    assert [e["kind"] for e in events] == \
        ["penalty", "goal", "penalty", "penalty", "penalty"]
    assert [e["game_second"] for e in events] == [10, 10, 10, 10, 20]
    assert [e["player"] for e in events] == ["1", None, "2", "3", "4"]
    # 进球事件 id 即其版本
    assert results[1]["data"]["goal"]["id"] == 2
    assert [r["version"] for r in results] == [1, 2, 3, 4, 5]


# ---- 调度器级：写库失败 ---------------------------------------------------


def test_failed_batch_rolls_back_every_op_and_service_continues(
        store, monkeypatch):
    """批内第二笔写库失败：整组回滚、每笔都报失败，后续请求继续办理。"""
    disp = WriteDispatcher(store)
    real_add = store.add_event
    calls = {"n": 0}

    def flaky_add(*args, **kwargs):
        calls["n"] += 1
        if calls["n"] == 2:  # 批内第二笔插入时模拟写库失败
            raise sqlite3.OperationalError("模拟写库失败")
        return real_add(*args, **kwargs)

    monkeypatch.setattr(store, "add_event", flaky_add)

    with _Gate(disp):
        ops = [_penalty_op(10, "A", "1"), _penalty_op(10, "A", "2")]
        threads, results, errors = _submit_ordered(disp, ops)
        _wait_pending(disp, 2)
    for t in threads:
        t.join(5)

    # 整组回滚：两笔都报同一个失败，日志与版本毫无残留
    assert results == [None, None]
    assert all(isinstance(e, sqlite3.OperationalError) for e in errors)
    assert store.version() == 0
    assert store.list_events() == []
    assert store.rollback_count == 1

    # 后续请求继续办理（flaky 只失败第 2 次调用，此后恢复真实写入）
    r = disp.submit(_penalty_op(10, "A", "9"))
    assert r["ok"] is True
    assert r["data"]["ticket"]["ticket_no"] == 1
    assert store.version() == 1


# ---- 调度器级：读隔离 -----------------------------------------------------


def test_reads_see_only_before_or_after_the_whole_group(store):
    """合批事务未提交时，查询被挡住；放行后只看到整组提交后的完整状态。"""
    disp = WriteDispatcher(store)
    inside_txn = threading.Event()
    finish_txn = threading.Event()
    observed = []

    def run1(st):
        st.add_event("penalty", 10, team="A", player="1")
        inside_txn.set()                 # 已插入第 1 笔，事务尚未提交
        assert finish_txn.wait(5)
        return "p1"

    def run2(st):
        st.add_event("penalty", 10, team="A", player="2")
        return "p2"

    def reader():
        assert inside_txn.wait(5)
        with store.read_lock():          # 应阻塞到整组提交完成
            observed.append([e["player"] for e in store.list_events()])

    with _Gate(disp):
        ops = [WriteOp(PENALTY_GROUP, 10, run1),
               WriteOp(PENALTY_GROUP, 10, run2)]
        threads, _, _ = _submit_ordered(disp, ops)
        _wait_pending(disp, 2)
        rt = threading.Thread(target=reader, daemon=True)
        rt.start()

    assert inside_txn.wait(5)
    time.sleep(0.1)
    assert observed == []                # 读不到组内半截状态
    finish_txn.set()
    rt.join(5)
    for t in threads:
        t.join(5)
    assert observed == [["1", "2"]]      # 只看到整组提交后的完整状态


# ---- HTTP 端到端 ----------------------------------------------------------


@pytest.fixture()
def client(monkeypatch):
    tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
    tmp.close()
    monkeypatch.setenv("PENALTY_DB_PATH", tmp.name)
    from app.main import app
    from app import main as main_module
    main_module._store = None
    main_module._dispatcher = None
    with TestClient(app) as c:
        yield c
    main_module._store = None
    main_module._dispatcher = None
    os.unlink(tmp.name)


def test_http_same_second_penalties_one_commit(client):
    """两台终端同时登记同秒小罚：一次提交，各拿各的单号、版本与名单。"""
    from app import main as main_module
    store = main_module.get_store()
    disp = main_module.get_dispatcher()

    bodies = [{"game_second": 10, "team": "A", "player": p}
              for p in ("7", "8", "9")]
    responses = [None] * 3

    def post(i):
        r = client.post("/api/penalties", json=bodies[i])
        assert r.status_code == 201, r.text
        responses[i] = r.json()

    threads = [threading.Thread(target=post, args=(i,), daemon=True)
               for i in range(3)]
    with store.read_lock():              # 挡住排水工，让三笔都排进队列
        for t in threads:
            t.start()
        _wait_pending(disp, 3)
    for t in threads:                    # 读锁已放，三笔合为一次提交
        t.join(5)

    assert store.commit_count == 1       # 全场只有这一次提交
    by_version = sorted(r["version"] for r in responses)
    assert by_version == [1, 2, 3]
    for r in responses:
        # 每笔记罚拿到自己的罚单号、版本和记到该笔时的名单
        assert r["data"]["ticket"]["ticket_no"] == r["version"]
        tickets = [p["ticket_no"] for p in r["data"]["state"]["penalties"]]
        assert tickets == list(range(1, r["version"] + 1))
    st = client.get("/api/state").json()
    assert st["version"] == 3
    assert len(st["penalties"]) == 3


def test_http_goal_between_penalties_splits_commits(client):
    """HTTP 层接单顺序为 记罚-进球-记罚 时：三次提交，日志顺序不变。"""
    from app import main as main_module
    store = main_module.get_store()
    disp = main_module.get_dispatcher()

    calls = [
        ("POST", "/api/penalties",
         {"game_second": 10, "team": "A", "player": "1"}),
        ("POST", "/api/goals",
         {"game_second": 10, "team": "A", "other_team": "B"}),
        ("POST", "/api/penalties",
         {"game_second": 10, "team": "A", "player": "2"}),
    ]
    responses = [None] * 3

    def call(i):
        _wait_pending(disp, i)           # 保证接单顺序
        method, path, body = calls[i]
        r = client.request(method, path, json=body)
        assert r.status_code == 201, r.text
        responses[i] = r.json()

    threads = [threading.Thread(target=call, args=(i,), daemon=True)
               for i in range(3)]
    with store.read_lock():
        for t in threads:
            t.start()
        _wait_pending(disp, 3)
    for t in threads:
        t.join(5)

    assert store.commit_count == 3       # 进球打断合批：三笔各自提交
    events = client.get("/api/events").json()["events"]
    assert [e["kind"] for e in events] == ["penalty", "goal", "penalty"]
    assert responses[0]["data"]["ticket"]["ticket_no"] == 1
    assert responses[1]["data"]["goal"]["id"] == 2
    assert responses[2]["data"]["ticket"]["ticket_no"] == 3
