"""Study API 的请求/响应契约（DEVELOPMENT_SPEC 14.5、14.6，v1.8）。

- 所有请求模型 `extra="forbid"`：未知字段 422，不静默忽略；
- 响应字段与 M11 前端类型、以及 `payloads.snapshot.json` 契约快照一致。
"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from app.domain.enums import StudyMode
from app.domain.models import BookScope, ReadingAnchor


class SessionCreate(BaseModel):
    """`POST /study/sessions` 请求（spec 14.5）。"""

    model_config = ConfigDict(extra="forbid")

    anchor: ReadingAnchor | None = None
    scope: BookScope = Field(default_factory=BookScope)
    mode: StudyMode = StudyMode.LOCATE


class RunCreate(BaseModel):
    """`POST /study/runs` 请求（spec 14.5）。`mode` 缺省沿用会话模式。"""

    model_config = ConfigDict(extra="forbid")

    session_id: str = Field(min_length=1)
    query: str = Field(min_length=1)
    mode: StudyMode | None = None
    anchor: ReadingAnchor | None = None
    scope: BookScope | None = None
    client_context: dict[str, Any] = Field(default_factory=dict)


class ResumeCreate(BaseModel):
    """`POST /study/runs/{id}/resume` 请求（spec 14.5，v1.8 加 `selected_choice`）。"""

    model_config = ConfigDict(extra="forbid")

    proposal_id: str | None = None
    decision: Literal["approve", "reject", "edit_approve", "select"]
    edited_payload: dict[str, Any] | None = None
    selected_choice: str | None = None


class StudySessionView(BaseModel):
    id: str
    mode: str
    anchor: ReadingAnchor | None = None
    scope: BookScope
    requested_authors: list[str] = Field(default_factory=list)
    active_run_id: str | None = None
    message_count: int = 0
    created_at: str | None = None
    updated_at: str | None = None


class StudyMessageView(BaseModel):
    id: str
    session_id: str
    run_id: str | None = None
    ordinal: int
    role: str
    content: dict[str, Any]
    anchor: dict[str, Any] | None = None
    citations: list[dict[str, Any]] | None = None
    origin: str
    created_at: str | None = None


class StudyRunView(BaseModel):
    id: str
    session_id: str
    status: str
    request: dict[str, Any] | None = None
    model_name: str | None = None
    prompt_version: str | None = None
    started_at: str | None = None
    ended_at: str | None = None
    error_code: str | None = None
    final_payload: dict[str, Any] | None = None
    interrupt: dict[str, Any] | None = None
    events_url: str
    created_at: str | None = None
    updated_at: str | None = None


class StudyRunCreated(BaseModel):
    run_id: str
    session_id: str
    status: str
    events_url: str


class StudyMessageList(BaseModel):
    session_id: str
    items: list[StudyMessageView]
    total: int


class StudyTraceView(BaseModel):
    run_id: str
    events: list[dict[str, Any]] = Field(default_factory=list)
    graph_events: list[dict[str, Any]] = Field(default_factory=list)
