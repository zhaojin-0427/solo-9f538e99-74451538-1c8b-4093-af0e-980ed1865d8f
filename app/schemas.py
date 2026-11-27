"""请求 / 响应模型。"""
from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field

Team = Literal["A", "B"]
PenaltyStatus = Literal["waiting", "timing", "ended"]


class GoalIn(BaseModel):
    game_second: int = Field(..., ge=0, description="比赛已用整数秒，不得早于当前时钟")
    team: Team = Field(..., description="得分队")
    other_team: Team = Field(..., description="失球队")


class PenaltyIn(BaseModel):
    game_second: int = Field(..., ge=0, description="比赛已用整数秒，不得早于当前时钟")
    team: Team = Field(..., description="受罚队伍")
    player: str = Field(..., min_length=1, max_length=16, description="球员号")


class ReleaseIn(BaseModel):
    ticket_no: int = Field(..., ge=1, description="罚单单号（登记时返回）")
    game_second: int | None = Field(
        None, ge=0, description="确认时刻，缺省取当前时钟；不得早于当前时钟")


class RevokeIn(BaseModel):
    goal_id: int = Field(..., ge=1, description="要撤销的进球事件 id")
    expected_version: int = Field(
        ..., ge=0,
        description="客户端看到的最新版本（GET /state 的 version），"
                    "与当前不一致则 409 重试")
    game_second: int | None = Field(
        None, ge=0, description="撤销时刻，缺省取当前时钟；不得早于当前时钟")


class ClockIn(BaseModel):
    game_second: int = Field(..., ge=0, description="推进到的比赛秒数，不得小于当前时钟")


class PenaltyView(BaseModel):
    ticket_no: int
    team: str
    player: str
    registered_at: int
    status: str
    started_at: int | None
    ends_at: int | None
    ended_at: int | None
    end_reason: str | None
    released: bool
    released_at: int | None


class GoalView(BaseModel):
    id: int
    game_second: int
    team: str
    other_team: str
    revoked: bool


class StateOut(BaseModel):
    version: int
    clock: int
    waiting: list[dict[str, Any]]
    timing: list[dict[str, Any]]
    releasable: list[dict[str, Any]]
    penalties: list[dict[str, Any]]
    goals: list[dict[str, Any]]


class ActionOut(BaseModel):
    ok: bool
    version: int
    clock: int
    data: dict[str, Any]


class ErrorOut(BaseModel):
    detail: str
