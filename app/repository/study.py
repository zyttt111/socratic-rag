"""学习会话与 Run 的持久化（DEVELOPMENT_SPEC 8.7，v1.5/v1.8）。

只做状态机与查询，不承载检索/证据逻辑。状态转移严格按 8.7：
`pending → running → completed | failed | cancelled`，另有
`running → awaiting_confirmation → completed | cancelled`、
`awaiting_confirmation → running`（v1.8，resume）与 `pending → cancelled`。
重复到达终态或非法转移一律抛 `ServiceError`，不静默覆盖。
"""

from __future__ import annotations

from datetime import UTC, datetime

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.domain.enums import RUN_ERROR_CODES, RunStatus
from app.domain.models import BookScope, ReadingAnchor
from app.importers.base import short_digest
from app.repository.models import (
    AgentEvent,
    Memory,
    MemoryProposal,
    StudyMessage,
    StudyRun,
    StudySession,
)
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
        {RunStatus.RUNNING.value, RunStatus.COMPLETED.value, RunStatus.CANCELLED.value}
    ),
    RunStatus.COMPLETED.value: frozenset(),
    RunStatus.FAILED.value: frozenset(),
    RunStatus.CANCELLED.value: frozenset(),
}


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
    request_json: dict | None = None,
) -> StudyRun:
    if session.get(StudySession, session_id) is None:
        raise ServiceError("INVALID_ARGUMENTS", "会话不存在。", 422, {"session_id": session_id})
    row = StudyRun(
        id=run_id or run_id_for(session_id, _now().isoformat()),
        session_id=session_id,
        status=RunStatus.PENDING.value,
        model_name=model_name,
        prompt_version=prompt_version,
        request_json=request_json,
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


# ---------------------------------------------------------------------------
# 会话消息（M11，spec 8.7、14.5）
# ---------------------------------------------------------------------------


def append_message(
    session: Session,
    *,
    session_id: str,
    role: str,
    content: dict,
    run_id: str | None = None,
    anchor: dict | None = None,
    citations: list | None = None,
    origin: str = "system",
    message_id: str | None = None,
) -> StudyMessage:
    """追加一条会话消息；消息只追加，ID 由 `(session_id, 计数, role)` 确定性派生。

    `role` ∈ user／assistant／system；`origin` ∈ user／ai／system。
    调用方可传 `message_id` 实现恢复场景的幂等写入（M12 用确定性 ID）。
    """
    if role not in {"user", "assistant", "system"}:
        raise ServiceError("INVALID_ARGUMENTS", "不支持的消息角色。", 422, {"role": role})
    if session.get(StudySession, session_id) is None:
        raise ServiceError("INVALID_ARGUMENTS", "会话不存在。", 422, {"session_id": session_id})
    if run_id is not None:
        run = session.get(StudyRun, run_id)
        if run is None or run.session_id != session_id:
            raise ServiceError(
                "INVALID_ARGUMENTS", "Run 不属于该会话。", 422, {"run_id": run_id}
            )
    count = (
        session.scalar(
            select(func.count())
            .select_from(StudyMessage)
            .where(StudyMessage.session_id == session_id)
        )
        or 0
    )
    next_ordinal = (
        session.scalar(
            select(func.max(StudyMessage.ordinal)).where(
                StudyMessage.session_id == session_id
            )
        )
        or 0
    ) + 1
    row = StudyMessage(
        id=message_id or f"msg_{short_digest(session_id, str(count + 1), role)}",
        session_id=session_id,
        run_id=run_id,
        ordinal=next_ordinal,
        role=role,
        content_json=content,
        anchor_json=anchor,
        citations_json=citations,
        origin=origin,
    )
    session.add(row)
    session.flush()
    return row


def messages_for_session(session: Session, session_id: str) -> list[StudyMessage]:
    """按会话内 `ordinal` 升序恢复消息（v1.8，D55）；不依赖秒级 created_at。"""
    return list(
        session.scalars(
            select(StudyMessage)
            .where(StudyMessage.session_id == session_id)
            .order_by(StudyMessage.ordinal)
        ).all()
    )


# ---------------------------------------------------------------------------
# 启动恢复（M11，spec 8.7）
# ---------------------------------------------------------------------------


def recover_interrupted_runs() -> int:
    """进程重启时恢复未到终态的 Run。

    - `running` → `failed`（`RUN_INTERRUPTED`）：进程中断不是业务失败；
    - `pending` → `cancelled`：尚未开始就丢失执行上下文；
    - `awaiting_confirmation` 保留，等待用户经 `POST /study/runs/{id}/resume` 继续。

    空库/未迁移时（例如健康检查测试）安静跳过：恢复是尽力而为，不能阻断启动。
    """
    from sqlalchemy.exc import OperationalError

    from app.repository.db import get_session_factory

    count = 0
    with get_session_factory()() as session:
        try:
            runs = list(
                session.scalars(
                    select(StudyRun).where(
                        StudyRun.status.in_(
                            {RunStatus.RUNNING.value, RunStatus.PENDING.value}
                        )
                    )
                ).all()
            )
            for run in runs:
                if run.status == RunStatus.RUNNING.value:
                    transition_run(
                        session, run, RunStatus.FAILED, error_code="RUN_INTERRUPTED"
                    )
                else:
                    transition_run(session, run, RunStatus.CANCELLED)
                count += 1
            session.commit()
        except OperationalError:
            session.rollback()
            return 0
        except Exception:
            session.rollback()
            raise
    return count


# ---------------------------------------------------------------------------
# 记忆提案最小契约（M12，spec 11.7 / D69）
# ---------------------------------------------------------------------------


def get_memory_proposal(session: Session, proposal_id: str) -> MemoryProposal | None:

    return session.get(MemoryProposal, proposal_id)


def list_active_memories(
    session: Session, *, limit: int = 8, work_id: str | None = None
) -> list[Memory]:
    """只返回 active 记忆（pending/rejected/revoked 永不进入召回，CLAUDE.md 第 4 条）。

    M15（D98）：给出 `work_id` 时按 `scope_work_id == work_id OR scope_work_id IS NULL`
    过滤，不返回其他作品的无关记忆。
    """
    statement = select(Memory).where(Memory.status == "active")
    if work_id:
        statement = statement.where(
            (Memory.scope_work_id == work_id) | Memory.scope_work_id.is_(None)
        )
    return list(
        session.scalars(statement.order_by(Memory.created_at.desc()).limit(limit)).all()
    )


def upsert_memory_proposal(
    session: Session,
    *,
    proposal_id: str,
    run_id: str,
    memory_type: str,
    payload: dict,
    evidence: list[str],
    scope_work_id: str | None = None,
    scope_document_id: str | None = None,
) -> MemoryProposal:
    """确定性 ID 的提案写入；已存在则返回同一行（重放幂等，D70）。

    M15（D94）：evidence 统一为 `[{"span_id", "status"}]` 对象列表；scope 显式落列。
    """
    from app.services.memory import normalize_evidence

    existing = session.get(MemoryProposal, proposal_id)
    if existing is not None:
        return existing
    row = MemoryProposal(
        id=proposal_id,
        run_id=run_id,
        memory_type=memory_type,
        payload=payload,
        evidence=normalize_evidence(evidence),
        status="pending",
        scope_work_id=scope_work_id,
        scope_document_id=scope_document_id,
    )
    session.add(row)
    session.flush()
    return row


def decide_memory_proposal(
    session: Session,
    proposal: MemoryProposal,
    decision: str,
    *,
    payload: dict | None = None,
) -> MemoryProposal:

    proposal.status = decision
    proposal.decided_at = _now()
    if payload is not None:
        proposal.payload = payload
    session.flush()
    return proposal


def create_memory_from_proposal(session: Session, proposal: MemoryProposal) -> Memory:
    """approve/edit_approve 的最小实现：创建 active 记忆（id=memory_{proposal_id}）。

    M15：`source_proposal_id` 落显式列（D93），并继承提案的 scope；概念卡 upsert concepts。
    """
    memory_id = f"memory_{proposal.id}"
    existing = session.get(Memory, memory_id)
    if existing is not None:
        return existing
    payload = dict(proposal.payload or {})
    payload["source_proposal_id"] = proposal.id
    row = Memory(
        id=memory_id,
        memory_type=proposal.memory_type,
        status="active",
        payload=payload,
        evidence=list(proposal.evidence or []),
        scope_work_id=proposal.scope_work_id,
        scope_document_id=proposal.scope_document_id,
        source_note_id=proposal.source_note_id,
        source_proposal_id=proposal.id,
    )
    session.add(row)
    session.flush()
    if proposal.memory_type == "concept_card" and payload.get("concept_name"):
        from app.services import memory as memory_service

        work_id = proposal.scope_work_id or payload.get("work_id")
        if work_id:
            concept = memory_service._upsert_concept_for_card(
                session,
                work_id=work_id,
                concept_id=payload.get("concept_id"),
                concept_name=str(payload["concept_name"]),
                aliases=list(payload.get("aliases") or []),
                verified=payload.get("verification_status") == "verified",
            )
            payload["concept_id"] = concept.id
            row.payload = payload
            session.flush()
    return row
