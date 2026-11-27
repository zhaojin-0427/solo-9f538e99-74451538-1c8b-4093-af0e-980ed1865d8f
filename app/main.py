"""冰球比赛罚时席 API。

启动：uvicorn app.main:app --host 0.0.0.0 --port 8000
文档：/docs

所有写接口都经 ``WriteDispatcher`` 按接单顺序串行办理：同秒记罚在队列里
排在一起即合为一次 SQLite 提交，进球等其他写入夹在中间则分开提交。
"""
from __future__ import annotations

from contextlib import asynccontextmanager
from typing import Any, Callable

from fastapi import Depends, FastAPI, HTTPException, Query, status
from fastapi.responses import JSONResponse

from . import schemas
from .db import EventStore
from .dispatch import PENALTY_GROUP, WriteDispatcher, WriteOp
from .engine import simulate

_store: EventStore | None = None
_dispatcher: WriteDispatcher | None = None


def get_store() -> EventStore:
    global _store
    if _store is None:
        _store = EventStore()
    return _store


def get_dispatcher() -> WriteDispatcher:
    global _dispatcher
    store = get_store()
    if _dispatcher is None or _dispatcher.store is not store:
        _dispatcher = WriteDispatcher(store)
    return _dispatcher


@asynccontextmanager
async def lifespan(app: FastAPI):
    yield
    if _store is not None:
        _store.close()


app = FastAPI(
    title="冰球罚时席 API",
    description=(
        "单场比赛的进球 / 两分钟小罚登记与罚时席管理。"
        "所有状态由 append-only 事件日志重放得到，撤球即重算。"
        "写入按接单顺序串行提交；同时到达的同秒记罚合用一次提交。"
    ),
    version="1.0.0",
    lifespan=lifespan,
)


def _snapshot(store: EventStore):
    events = store.list_events()
    snap = simulate(events)
    return events, snap


def _state_payload(store: EventStore) -> dict[str, Any]:
    _, snap = _snapshot(store)
    return {
        "version": store.version(),
        "clock": snap.clock,
        "waiting": snap.waiting(),
        "timing": snap.timing(),
        "releasable": snap.releasable(),
        "penalties": snap.list_penalties(),
        "goals": snap.effective_goals(),
    }


def _check_clock(current_clock: int, second: int, action: str) -> None:
    if second < current_clock:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(f"时钟不得回退：{action}请求秒数 {second} 早于当前时钟 "
                    f"{current_clock}"),
        )


# ---- 写操作体：由调度器在写事务里执行（合批时多笔共享一次提交） ----------


def _clock_run(body: schemas.ClockIn) -> Callable[[EventStore], dict[str, Any]]:
    def run(store: EventStore) -> dict[str, Any]:
        current = simulate(store.list_events()).clock
        _check_clock(current, body.game_second, "推进时钟")
        if body.game_second > current:
            store.add_event("clock_tick", body.game_second)
        return {"ok": True, "version": store.version(),
                "clock": body.game_second, "data": _state_payload(store)}
    return run


def _goal_run(body: schemas.GoalIn) -> Callable[[EventStore], dict[str, Any]]:
    def run(store: EventStore) -> dict[str, Any]:
        snap = simulate(store.list_events())
        _check_clock(snap.clock, body.game_second, "进球")
        ev = store.add_event("goal", body.game_second,
                             team=body.team, other_team=body.other_team)
        state = _state_payload(store)
        return {"ok": True, "version": store.version(),
                "clock": state["clock"],
                "data": {"goal": {"id": ev["id"], **body.model_dump()},
                         "state": state}}
    return run


def _penalty_run(body: schemas.PenaltyIn
                 ) -> Callable[[EventStore], dict[str, Any]]:
    def run(store: EventStore) -> dict[str, Any]:
        snap = simulate(store.list_events())
        _check_clock(snap.clock, body.game_second, "罚单")
        ev = store.add_event("penalty", body.game_second,
                             team=body.team, player=body.player)
        # 同批合提交时，这里取到的是“记到该笔时”的版本与名单。
        state = _state_payload(store)
        ticket = next(p for p in state["penalties"] if p["ticket_no"] == ev["id"])
        return {"ok": True, "version": store.version(),
                "clock": state["clock"],
                "data": {"ticket": ticket, "state": state}}
    return run


def _release_run(ticket_no: int, body: schemas.ReleaseIn
                 ) -> Callable[[EventStore], dict[str, Any]]:
    def run(store: EventStore) -> dict[str, Any]:
        snap = simulate(store.list_events())
        second = body.game_second if body.game_second is not None else snap.clock
        _check_clock(snap.clock, second, "确认离席")
        pen = snap.penalties.get(ticket_no)
        if pen is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND,
                                detail=f"罚单单号 {ticket_no} 不存在")
        if pen.released:
            raise HTTPException(status.HTTP_409_CONFLICT,
                                detail=f"罚单 {ticket_no} 已确认离席，同单只记一次")
        if pen.status != "ended":
            raise HTTPException(
                status.HTTP_409_CONFLICT,
                detail=(f"罚单 {ticket_no} 当前状态为 {pen.status}，"
                        "尚未到期或提前结束，不能放行"))
        ev = store.add_event("release", second,
                             payload={"penalty_id": ticket_no})
        state = _state_payload(store)
        return {"ok": True, "version": store.version(),
                "clock": state["clock"],
                "data": {"release_event_id": ev["id"],
                         "ticket_no": ticket_no, "released_at": second,
                         "state": state}}
    return run


def _revoke_run(goal_id: int, body: schemas.RevokeIn
                ) -> Callable[[EventStore], dict[str, Any]]:
    def run(store: EventStore) -> dict[str, Any]:
        events = store.list_events()
        # 乐观并发：只能按提交时的最新记录生效。
        current_version = store.version()
        if body.expected_version != current_version:
            raise HTTPException(
                status.HTTP_409_CONFLICT,
                detail=(f"记录已变动（当前版本 {current_version}，"
                        f"提交基于版本 {body.expected_version}），请重新拉取 "
                        "/api/state 后重试"),
            )
        snap = simulate(events)
        goal = next((g for g in snap.goals if g.id == goal_id), None)
        if goal is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND,
                                detail=f"进球事件 {goal_id} 不存在")
        if goal.revoked:
            raise HTTPException(status.HTTP_409_CONFLICT,
                                detail=f"进球 {goal_id} 已被撤销")
        second = (body.game_second if body.game_second is not None
                  else snap.clock)
        _check_clock(snap.clock, second, "撤销进球")
        # 预演：追加撤销事件后整体重放，检查已确认离席是否仍然合法。
        candidate = events + [{
            "id": current_version + 1,
            "kind": "goal_revoked",
            "game_second": second,
            "team": None, "other_team": None, "player": None,
            "payload": {"goal_id": goal_id},
        }]
        re_snap = simulate(candidate)
        if re_snap.violations:
            raise HTTPException(
                status.HTTP_409_CONFLICT,
                detail=("撤销被驳回，保留原罚时：重算后存在当时还不能放行的"
                        "已确认离席 -> " + "; ".join(re_snap.violations)),
            )
        ev = store.add_event("goal_revoked", second,
                             payload={"goal_id": goal_id})
        state = _state_payload(store)
        return {"ok": True, "version": store.version(),
                "clock": state["clock"],
                "data": {"revoke_event_id": ev["id"],
                         "goal_id": goal_id, "state": state}}
    return run


# ---- 写接口：投递写单，按接单顺序办理 ------------------------------------


@app.post("/api/clock/advance", response_model=schemas.ActionOut,
          status_code=status.HTTP_201_CREATED,
          summary="推进比赛时钟（可触发到期、查看待放行名单）")
def advance_clock(body: schemas.ClockIn,
                  dispatcher: WriteDispatcher = Depends(get_dispatcher)):
    return dispatcher.submit(WriteOp(None, None, _clock_run(body)))


@app.post("/api/goals", response_model=schemas.ActionOut,
          status_code=status.HTTP_201_CREATED,
          summary="登记进球（填得分队 / 失球队）")
def register_goal(body: schemas.GoalIn,
                  dispatcher: WriteDispatcher = Depends(get_dispatcher)):
    if body.team == body.other_team:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY,
                            detail="得分队与失球队不能相同")
    return dispatcher.submit(WriteOp(None, None, _goal_run(body)))


@app.post("/api/penalties", response_model=schemas.ActionOut,
          status_code=status.HTTP_201_CREATED,
          summary="登记两分钟小罚（填队伍和球员号）")
def register_penalty(body: schemas.PenaltyIn,
                     dispatcher: WriteDispatcher = Depends(get_dispatcher)):
    # 同秒记罚在队列里相邻即合批，共用一次 SQLite 提交；
    # 每笔仍拿到自己的罚单号、版本与记到该笔时的名单。
    op = WriteOp(PENALTY_GROUP, body.game_second, _penalty_run(body))
    return dispatcher.submit(op)


@app.post("/api/penalties/{ticket_no}/release",
          response_model=schemas.ActionOut,
          status_code=status.HTTP_201_CREATED,
          summary="凭单号确认球员离席（同单只记一次）")
def confirm_release(ticket_no: int, body: schemas.ReleaseIn,
                    dispatcher: WriteDispatcher = Depends(get_dispatcher)):
    return dispatcher.submit(WriteOp(None, None, _release_run(ticket_no, body)))


@app.post("/api/goals/{goal_id}/revoke",
          response_model=schemas.ActionOut,
          summary="撤销误记进球，按原时序重算罚时")
def revoke_goal(goal_id: int, body: schemas.RevokeIn,
                dispatcher: WriteDispatcher = Depends(get_dispatcher)):
    if body.goal_id != goal_id:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY,
                            detail="路径 goal_id 与请求体 goal_id 不一致")
    return dispatcher.submit(WriteOp(None, None, _revoke_run(goal_id, body)))


# ---- 查询接口：读临界区，只看整组写入前或提交后的完整状态 -----------------


@app.get("/api/state", response_model=schemas.StateOut,
         summary="当前时钟与候罚 / 在计 / 待放行名单")
def get_state(store: EventStore = Depends(get_store)):
    with store.read_lock():
        return _state_payload(store)


@app.get("/api/penalties",
         summary="罚单列表，可按 waiting/timing/ended 过滤")
def list_penalties(status_filter: schemas.PenaltyStatus | None = Query(
                       None, alias="status"),
                   store: EventStore = Depends(get_store)):
    with store.read_lock():
        _, snap = _snapshot(store)
        return {"version": store.version(), "clock": snap.clock,
                "penalties": snap.list_penalties(status_filter)}


@app.get("/api/goals", summary="进球记录（含已撤销标记）")
def list_goals(store: EventStore = Depends(get_store)):
    with store.read_lock():
        _, snap = _snapshot(store)
        return {"version": store.version(), "goals": snap.effective_goals()}


@app.get("/api/events", summary="事件审计日志（append-only 原始记录）")
def list_events(store: EventStore = Depends(get_store)):
    with store.read_lock():
        return {"version": store.version(), "events": store.list_events()}


@app.get("/health", summary="健康检查")
def health():
    return JSONResponse({"status": "ok"})
