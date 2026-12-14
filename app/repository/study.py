"""学习会话与 Run 的持久化（DEVELOPMENT_SPEC 8.7，v1.5）。

只做状态机与查询，不承载检索/证据逻辑。状态转移严格按 8.7：
`pending → running → completed | failed | cancelled`，另有
`running → awaiting_confirmation → completed | cancelled` 与 `pending → cancelled`。
重复到达终态或非法转移一律抛 `ServiceError`，不静默覆盖。
"""

from __future__ import annotations

from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.domain.enums import RunStatus
from app.domain.models import BookScope, ReadingAnchor
from app.importers.base import short_digest
from app.repository.models import AgentEvent, StudyRun, StudySession
from app.services.errors import ServiceError

TERMINAL_STATUSES: frozenset[str] = frozenset(
    {
        RunStatus.COMPLETED.value,
        RunStatus.FAILED.value,
        RunStatus.CANCELLED.value,
    }
)

ALLOWED_TRANSITIONS: dict[str, frozenset[str]] = {
    RunStatus.PENDING.value: frozenset(
        {RunStatus.RUNNING.value, RunStatus.CANCELLED.value}
    ),
    RunStatus.RUNNING.value: frozenset(
        {
            RunStatus.COMPLETED.value,
            RunStatus.FAILED.value,
            RunStatus.CANCELLED.value,
            RunStatus.AWAITING_CONFIRMATION.value,
        }
    ),
    RunStatus.AWAITING_CONFIRMATION.value: frozenset(
        {RunStatus.COMPLETED.value, RunStatus.CANCELLED.value}
    ),
    RunStatus.COMPLETED.value: frozenset(),
    RunStatus.FAILED.value: frozenset(),
    RunStatus.CANCELLED.value: frozenset(),
}

# spec 9.4 中的错误码；Run 失败时只允许记录这些，避免把堆栈或厂商字符串写进库。
RUN_ERROR_CODES: frozenset[str] = frozenset(
    {
        "INVALID_ARGUMENTS",
        "CONTEXT_REQUIRED",
        "DOCUMENT_NOT_FOUND",
        "DOCUMENT_NOT_READY",
        "DOCUMENT_DELETING",
        "NO_EVIDENCE",
        "INDEX_NOT_READY",
        "PROVIDER_UNAVAILABLE",
        "TIMEOUT",
        "CANCELLED",
        "PERMISSION_DENIED",
        "INTERNAL_ERROR",
        "TOO_MANY_TOOL_FAILURES",
        "MAX_STEPS_EXCEEDED",
    }
)


def _now() -> datetime:
    return datetime.now(UTC)


def session_id_for(anchor: ReadingAnchor | None, mode: str) -> str:
    """确定性 Session ID 前缀：锚点 + 模式；同一锚点重复开启会话由调用方决定是否复用。"""
    marker = "null" if anchor is None else f"{anchor.document_id}:{anchor.block_id}"
    return f"session_{short_digest(marker, mode)}"


def run_id_for(session_id: str, query: str) -> str:
    return f"run_{short_digest(session_id, query)}"


def create_session(
    session: Session,
    *,
    anchor: ReadingAnchor | None,
    scope: BookScope,
    mode: str,
    session_id: str | None = None,
) -> StudySession:
    row = StudySession(
        id=session_id or session_id_for(anchor, mode),
        user_anchor=anchor.model_dump(mode="json") if anchor else None,
        scope_json=scope.model_dump(mode="json"),
        mode=mode,
    )
    session.add(row)
    session.flush()
    return row


def get_session(session: Session, session_id: str) -> StudySession | None:
    return session.get(StudySession, session_id)


def create_run(
    session: Session,
    *,
    session_id: str,
    model_name: str | None,
    prompt_version: str | None = None,
    run_id: str | None = None,
) -> StudyRun:
    if session.get(StudySession, session_id) is None:
        raise ServiceError("INVALID_ARGUMENTS", "会话不存在。", 422, {"session_id": session_id})
    row = StudyRun(
        id=run_id or run_id_for(session_id, _now().isoformat()),
        session_id=session_id,
        status=RunStatus.PENDING.value,
        model_name=model_name,
        prompt_version=prompt_version,
    )
    session.add(row)
    session.flush()
    return row


def get_run(session: Session, run_id: str) -> StudyRun | None:
    return session.get(StudyRun, run_id)


def transition_run(
    session: Session,
    run: StudyRun,
    target: RunStatus,
    *,
    error_code: str | None = None,
    final_payload: dict | None = None,
) -> StudyRun:
    """按 8.7 状态机推进 Run；非法转移或重复终态显式失败。"""
    target_value = target.value
    current = run.status
    if target_value not in ALLOWED_TRANSITIONS.get(current, frozenset()):
        raise ServiceError(
            "INVALID_ARGUMENTS",
            f"不允许的 Run 状态转移：{current} → {target_value}",
            409,
            {"run_id": run.id, "from": current, "to": target_value},
        )
    now = _now()
    if target_value == RunStatus.RUNNING.value and run.started_at is None:
        run.started_at = now
    if target_value in TERMINAL_STATUSES:
        run.ended_at = now
    if target_value == RunStatus.FAILED.value:
        if error_code not in RUN_ERROR_CODES:
            raise ServiceError(
                "INVALID_ARGUMENTS",
                "Run 失败必须使用 spec 9.4 的错误码。",
                422,
                {"error_code": error_code},
            )
        run.error_code = error_code
    if final_payload is not None:
        run.final_payload = final_payload
    run.status = target_value
    session.flush()
    return run


def events_for_run(session: Session, run_id: str, after_sequence: int | None = None) -> list[AgentEvent]:
    query = select(AgentEvent).where(AgentEvent.run_id == run_id)
    if after_sequence is not None:
        query = query.where(AgentEvent.sequence > after_sequence)
    return list(session.scalars(query.order_by(AgentEvent.sequence)).all())
