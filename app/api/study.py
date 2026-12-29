"""学习会话与 Run API（DEVELOPMENT_SPEC 14.5、14.6，M11/v1.8）。

端点（10 个）：
- POST /study/sessions、GET /study/sessions/{id}、GET /study/sessions/{id}/messages
- POST /study/runs（202）、GET /study/runs/{id}
- GET /study/runs/{id}/events（SSE，只读持久化 `agent_events`，支持 Last-Event-ID / after_sequence）
- POST /study/runs/{id}/cancel
- POST /study/runs/{id}/resume（M11 占位：仅 decision=reject）
- GET /study/runs/{id}/trace（合并 agent_events 与 GRAPH_TRACE_PATH）
- POST /study/runs/{id}/general-discussion（M11 占位 422）

SSE 帧：`event: <event_type>`、`id: <sequence>`、`data: 公共信封 JSON`。
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from typing import Any

from fastapi import APIRouter, Depends, Request
from sqlalchemy.orm import Session
from sse_starlette.sse import EventSourceResponse

from app.api.deps import get_session
from app.domain.study import (
    ResumeCreate,
    RunCreate,
    SessionCreate,
    StudyMessageList,
    StudyRunCreated,
    StudyRunView,
    StudySessionView,
    StudyTraceView,
)
from app.harness.events import SqliteEventStore, list_events
from app.harness.run_manager import get_run_manager
from app.repository import study as study_repo
from app.repository.db import get_session_factory
from app.services import study as study_service
from app.services.errors import ServiceError

router = APIRouter(prefix="/study", tags=["study"])

# 测试下用较短轮询间隔，避免 SSE 测试等待过久。
_STREAM_POLL_SECONDS = 0.05


# ---------------------------------------------------------------------------
# 会话
# ---------------------------------------------------------------------------


@router.post("/sessions", response_model=StudySessionView)
def post_session(
    body: SessionCreate,
    session: Session = Depends(get_session),  # noqa: B008
):
    row = study_service.create_or_get_session(session, body)
    session.commit()
    return study_service.serialize_session(session, row)


@router.get("/sessions/{session_id}", response_model=StudySessionView)
def get_session_view(
    session_id: str,
    session: Session = Depends(get_session),  # noqa: B008
):
    row = study_repo.get_session(session, session_id)
    if row is None:
        raise ServiceError(
            "SESSION_NOT_FOUND", "学习会话不存在。", 404, {"session_id": session_id}
        )
    return study_service.serialize_session(session, row)


@router.get("/sessions/{session_id}/messages", response_model=StudyMessageList)
def get_session_messages(
    session_id: str,
    session: Session = Depends(get_session),  # noqa: B008
):
    row = study_repo.get_session(session, session_id)
    if row is None:
        raise ServiceError(
            "SESSION_NOT_FOUND", "学习会话不存在。", 404, {"session_id": session_id}
        )
    messages = study_repo.messages_for_session(session, session_id)
    items = [study_service.serialize_message(message) for message in messages]
    return {"session_id": session_id, "items": items, "total": len(items)}


# ---------------------------------------------------------------------------
# Run
# ---------------------------------------------------------------------------


# 【注释纠偏】本文件顶部旧 docstring 提到 resume 仅占位、general-discussion 返回 422，那是 M11 时期的旧说明，现已过时：
# resume（下方 post_resume）和 general-discussion 目前均已完整实现。本文件代码逻辑未做任何改动，此注释仅供学习参考。
@router.post("/runs", status_code=202, response_model=StudyRunCreated)
def post_run(
    body: RunCreate,
    session: Session = Depends(get_session),  # noqa: B008
):
    manager = get_run_manager()
    run = study_service.submit_run(session, body, manager=manager, settings=manager.settings)
    return StudyRunCreated(
        run_id=run.id,
        session_id=run.session_id,
        status=run.status,
        events_url=study_service.events_url_for(run.id),
    )


@router.get("/runs/{run_id}", response_model=StudyRunView)
def get_run(
    run_id: str,
    session: Session = Depends(get_session),  # noqa: B008
):
    run = study_repo.get_run(session, run_id)
    if run is None:
        raise ServiceError("RUN_NOT_FOUND", "学习 Run 不存在。", 404, {"run_id": run_id})
    return study_service.serialize_run(run)


@router.post("/runs/{run_id}/cancel", response_model=StudyRunView)
def post_cancel(
    run_id: str,
    session: Session = Depends(get_session),  # noqa: B008
):
    manager = get_run_manager()
    run = study_service.cancel_run(session, run_id, manager)
    session.refresh(run)
    return study_service.serialize_run(run)


@router.post("/runs/{run_id}/resume", response_model=StudyRunView)
def post_resume(
    run_id: str,
    body: ResumeCreate,
    session: Session = Depends(get_session),  # noqa: B008
):
    run = study_service.resume_run(session, run_id, body, manager=get_run_manager())
    session.refresh(run)
    return study_service.serialize_run(run)


@router.post(
    "/runs/{run_id}/general-discussion",
    status_code=202,
    response_model=StudyRunCreated,
)
def post_general_discussion(
    run_id: str,
    session: Session = Depends(get_session),  # noqa: B008
):
    manager = get_run_manager()
    run = study_service.general_discussion_run(
        session, run_id, manager=manager, settings=manager.settings
    )
    return StudyRunCreated(
        run_id=run.id,
        session_id=run.session_id,
        status=run.status,
        events_url=study_service.events_url_for(run.id),
    )


@router.get("/runs/{run_id}/trace", response_model=StudyTraceView)
def get_trace(
    run_id: str,
    session: Session = Depends(get_session),  # noqa: B008
):
    return study_service.trace_for_run(session, run_id)


# ---------------------------------------------------------------------------
# SSE
# ---------------------------------------------------------------------------


# 【断点续传游标优先级】优先读浏览器原生 EventSource 自动重连时带上的 Last-Event-ID 请求头，
# 其次才看手动拼在 URL 上的 after_sequence 查询参数。
def _parse_cursor(last_event_id: str | None, after_sequence: str | None) -> int | None:
    """`Last-Event-ID` 头优先于 `after_sequence` 查询参数（spec 14.5）。"""
    raw = last_event_id if last_event_id not in (None, "") else after_sequence
    if raw in (None, ""):
        return None
    try:
        return int(raw)
    except (TypeError, ValueError):
        return None


# 【SSE 报文格式】event 字段填事件类型（如 tool.started），id 填 sequence 序号（浏览器断线重连靠它当 Last-Event-ID），
# data 字段填序列化后的完整 JSON 信封。sse-starlette 会拼成标准的 'event: ...\nid: ...\ndata: ...\n\n' 文本。
def _sse_envelope(event: Any) -> dict[str, str]:
    data = json.dumps(
        {
            "run_id": event.run_id,
            "sequence": event.sequence,
            "event_type": event.event_type,
            "created_at": event.created_at.isoformat() if event.created_at else None,
            "payload": event.payload or {},
        },
        ensure_ascii=False,
        default=str,
    )
    return {
        "event": event.event_type,
        "id": str(event.sequence),
        "data": data,
    }


# 【SSE 事件流核心设计】不直连 worker 内存队列，而是每 50ms 轮询 SQLite agent_events 表里 sequence > 上次已发序号 的记录。
# 好处：重启不丢、Worker 和 HTTP 进程解耦、天然支持 Last-Event-ID 精确补发。
# 终态防丢尾巴：发现 Run 已进入终态后还会再补拉一次剩余事件（确保最后的 run.completed 等事件推送出去）再关闭流。
async def _event_stream(run_id: str, cursor: int | None, request: Request) -> AsyncIterator[dict[str, str]]:
    store = SqliteEventStore(get_session_factory())
    last_sent = -1 if cursor is None else cursor
    while True:
        events = list_events(store, run_id, after_sequence=last_sent if last_sent >= 0 else None)
        for event in events:
            if event.sequence > last_sent:
                last_sent = event.sequence
                yield _sse_envelope(event)
        with get_session_factory()() as session:
            run = study_repo.get_run(session, run_id)
            status = run.status if run is not None else None
        if status in study_repo.TERMINAL_STATUSES:
            # 终态事件先于状态提交写入，此时不会有更晚的事件。
            trailing = list_events(store, run_id, after_sequence=last_sent)
            for event in trailing:
                last_sent = event.sequence
                yield _sse_envelope(event)
            return
        if await request.is_disconnected():
            return
        await asyncio.sleep(_STREAM_POLL_SECONDS)


@router.get("/runs/{run_id}/events")
async def stream_events(
    run_id: str,
    request: Request,
    after_sequence: str | None = None,
):
    with get_session_factory()() as session:
        run = study_repo.get_run(session, run_id)
        if run is None:
            raise ServiceError("RUN_NOT_FOUND", "学习 Run 不存在。", 404, {"run_id": run_id})
    cursor = _parse_cursor(request.headers.get("last-event-id"), after_sequence)
    return EventSourceResponse(
        _event_stream(run_id, cursor, request),
        ping=15,
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )
