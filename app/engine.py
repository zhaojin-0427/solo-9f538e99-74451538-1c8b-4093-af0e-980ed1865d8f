"""罚时席领域引擎：基于事件日志的纯函数重放。

所有比赛状态都不直接落库，而是由 append-only 的事件日志重放得到：

* ``penalty``      登记两分钟小罚
* ``goal``         登记进球（得分队 / 失球队）
* ``goal_revoked`` 撤销进球
* ``release``      确认球员离席
* ``clock_tick``   时钟推进

事件按 ``(game_second, id)`` 排序重放：同一秒内 id 小的先处理，而 id 即
登记顺序。每处理一个秒次的事件前，先把该秒到期的罚单全部处理掉，从而
天然满足“同秒先到期、再按登记顺序处理其他操作”。

撤球时只需要追加一条 ``goal_revoked`` 事件再整体重放；若重放后发现
某条已确认的离席在其确认时刻球员其实还不能走，``violations`` 会记录
冲突，API 层据此驳回撤销。
"""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
from typing import Any

PENALTY_DURATION = 120          # 两分钟小罚，单位：比赛已用秒
MAX_TIMING_PER_TEAM = 2         # 每队同时在计罚单数上限
VALID_TEAMS = ("A", "B")


@dataclass
class Penalty:
    id: int
    team: str
    player: str
    registered_at: int
    started_at: int | None = None
    ends_at: int | None = None
    ended_at: int | None = None
    end_reason: str | None = None      # "expired" 到期 / "goal" 进球提前结束
    released: bool = False
    released_at: int | None = None

    @property
    def status(self) -> str:
        if self.ended_at is not None:
            return "ended"
        if self.started_at is not None:
            return "timing"
        return "waiting"

    def to_dict(self) -> dict[str, Any]:
        return {
            "ticket_no": self.id,
            "team": self.team,
            "player": self.player,
            "registered_at": self.registered_at,
            "status": self.status,
            "started_at": self.started_at,
            "ends_at": self.ends_at,
            "ended_at": self.ended_at,
            "end_reason": self.end_reason,
            "released": self.released,
            "released_at": self.released_at,
        }


@dataclass
class Goal:
    id: int
    game_second: int
    team: str
    other_team: str
    revoked: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "game_second": self.game_second,
            "team": self.team,
            "other_team": self.other_team,
            "revoked": self.revoked,
        }


@dataclass
class Snapshot:
    clock: int
    penalties: dict[int, Penalty]
    goals: list[Goal]
    violations: list[str] = field(default_factory=list)

    def list_penalties(self, status: str | None = None) -> list[dict[str, Any]]:
        items = list(self.penalties.values())
        if status:
            items = [p for p in items if p.status == status]
        items.sort(key=lambda p: (p.registered_at, p.id))
        return [p.to_dict() for p in items]

    def waiting(self) -> list[dict[str, Any]]:
        return [p.to_dict() for p in
                sorted((p for p in self.penalties.values() if p.status == "waiting"),
                       key=lambda p: (p.registered_at, p.id))]

    def timing(self) -> list[dict[str, Any]]:
        return [p.to_dict() for p in
                sorted((p for p in self.penalties.values() if p.status == "timing"),
                       key=lambda p: (p.started_at, p.id))]

    def releasable(self) -> list[dict[str, Any]]:
        return [p.to_dict() for p in
                sorted((p for p in self.penalties.values()
                        if p.status == "ended" and not p.released),
                       key=lambda p: (p.ended_at, p.id))]

    def effective_goals(self) -> list[dict[str, Any]]:
        return [g.to_dict() for g in sorted(self.goals, key=lambda g: g.id)]


class Simulation:
    def __init__(self) -> None:
        self.penalties: dict[int, Penalty] = {}
        self.waiting: dict[str, deque[int]] = {t: deque() for t in VALID_TEAMS}
        self.goals: dict[int, Goal] = {}
        self.violations: list[str] = []
        self.clock = 0

    # ---- 内部工具 ------------------------------------------------------

    def _timing_penalties(self, team: str) -> list[Penalty]:
        return [p for p in self.penalties.values()
                if p.team == team and p.status == "timing"]

    def _fill_waiting(self, now: int) -> None:
        """腾出名额后，按登记顺序把候罚单拉起计时。"""
        while True:
            progressed = False
            for team in VALID_TEAMS:
                if (len(self._timing_penalties(team)) < MAX_TIMING_PER_TEAM
                        and self.waiting[team]):
                    pid = self.waiting[team].popleft()
                    pen = self.penalties[pid]
                    pen.started_at = now
                    pen.ends_at = now + PENALTY_DURATION
                    progressed = True
            if not progressed:
                return

    def _expire_due(self, now: int) -> None:
        """先处理所有到期罚单（同秒到期按起算/登记顺序），再补候罚。"""
        while True:
            due = [p for p in self.penalties.values()
                   if p.status == "timing" and p.ends_at <= now]
            if not due:
                break
            pen = min(due, key=lambda p: (p.ends_at, p.started_at, p.id))
            pen.ended_at = pen.ends_at
            pen.end_reason = "expired"
        self._fill_waiting(now)

    # ---- 事件处理 ------------------------------------------------------

    def _register_penalty(self, ev: dict[str, Any], now: int) -> None:
        pen = Penalty(
            id=ev["id"], team=ev["team"], player=ev["player"],
            registered_at=now,
        )
        self.penalties[pen.id] = pen
        self.waiting[pen.team].append(pen.id)
        self._fill_waiting(now)

    def _apply_goal(self, ev: dict[str, Any], now: int) -> None:
        scoring_team = ev["team"]
        scored_team = ev["other_team"]
        scored_timing = self._timing_penalties(scored_team)
        scoring_timing = self._timing_penalties(scoring_team)
        # 失球队在计罚单更多时，结束其最早起算的在计罚单；
        # 同秒起算按登记顺序（id）为准。
        if len(scored_timing) > len(scoring_timing):
            pen = min(scored_timing, key=lambda p: (p.started_at, p.id))
            pen.ended_at = now
            pen.end_reason = "goal"
            self._fill_waiting(now)

    def _apply_release(self, ev: dict[str, Any], now: int) -> None:
        pid = ev.get("payload", {}).get("penalty_id")
        pen = self.penalties.get(pid)
        if pen is None:
            self.violations.append(
                f"release event {ev['id']}: penalty {pid} does not exist")
            return
        if pen.released:
            self.violations.append(
                f"release event {ev['id']}: penalty {pid} already released")
            return
        if pen.status != "ended":
            self.violations.append(
                f"release event {ev['id']}: penalty {pid} is {pen.status} "
                f"at second {now} and cannot leave yet")
            return
        pen.released = True
        pen.released_at = now


def simulate(events: list[dict[str, Any]]) -> Snapshot:
    """重放事件日志，返回当前比赛快照与离席冲突列表。"""
    sim = Simulation()
    revoked_goal_ids = {
        ev["payload"]["goal_id"]
        for ev in events
        if ev["kind"] == "goal_revoked" and ev.get("payload")
    }
    clock = 0
    for ev in sorted(events, key=lambda e: (e["game_second"], e["id"])):
        now = ev["game_second"]
        # 同秒先处理到期，再处理本秒登记的其他操作。
        sim._expire_due(now)
        kind = ev["kind"]
        if kind == "penalty":
            sim._register_penalty(ev, now)
        elif kind == "goal":
            sim.goals[ev["id"]] = Goal(
                id=ev["id"], game_second=now,
                team=ev["team"], other_team=ev["other_team"],
                revoked=ev["id"] in revoked_goal_ids,
            )
            if ev["id"] not in revoked_goal_ids:
                sim._apply_goal(ev, now)
        elif kind == "goal_revoked":
            goal = sim.goals.get(ev["payload"]["goal_id"])
            if goal is not None:
                goal.revoked = True
        elif kind == "release":
            sim._apply_release(ev, now)
        # clock_tick 的作用完全由时间推进体现，无额外动作。
        clock = max(clock, now)
    sim.clock = clock
    # 时钟走到的最新时刻，到期罚单也应已处于可放行状态。
    sim._expire_due(clock)
    return Snapshot(
        clock=clock,
        penalties=sim.penalties,
        goals=list(sorted(sim.goals.values(), key=lambda g: g.id)),
        violations=sim.violations,
    )
