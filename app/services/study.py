"""学习会话与 Run 编排（DEVELOPMENT_SPEC 8.7、14.5，M11/v1.8）。

- 会话：阅读模式按 `(document_id, mode)` 确定性派生且创建幂等；会话模式每次新建；
- Run 创建：校验模式（M11 仅 `locate`）、模型可用性、Anchor/范围与历史，写 `request_json`，
  追加用户消息并交给 `RunManager` 排队；
- 执行（worker 线程内）：在独立 asyncio 事件循环里运行 `AgentLoop`，结果按 9.6/9.8/8.7
  映射到状态机、事件与 `study_messages`；
- 取消：pending/awaiting_confirmation 直接终态；running 走 `CancellationToken`；
- resume：M11 占位只实现 `decision=reject`（D57）；
- trace：合并 `agent_events` 与 `GRAPH_TRACE_PATH` 的图节点事件（D48）。
"""

from __future__ import annotations

import hashlib
import json
import logging
import time
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.agent.prompts import prompt_path
from app.config import Settings, get_settings
from app.domain.enums import AnswerStatus, RunStatus, SourceRole, StudyMode
from app.domain.harness import AgentLoopRequest, AgentLoopResult
from app.domain.models import BookScope, EvidencePacket, ReadingAnchor
from app.domain.study import (
    ResumeCreate,
    RunCreate,
    SessionCreate,
    StudyMessageView,
    StudyRunView,
    StudySessionView,
    StudyTraceView,
)
from app.harness.agent_loop import AgentLoop
from app.harness.cancellation import CancellationToken
from app.harness.events import EventEmitter, JsonlEventMirror, SqliteEventStore, event_sink_for
from app.harness.run_manager import RunManager
from app.harness.tool_runtime import ToolRuntime
from app.importers.base import short_digest
from app.repository import study as study_repo
from app.repository.db import get_session_factory
from app.repository.models import StudyMessage, StudyRun, StudySession
from app.retrieval import context as context_service
from app.services import evidence as evidence_service
from app.services.errors import ServiceError

logger = logging.getLogger("app.services.study")

# M11 只有 locate 的 prompt（其余模式在 M14 提供，D62）。
M11_MODES: frozenset[StudyMode] = frozenset({StudyMode.LOCATE})

_MODE_PROMPT_STEM: dict[StudyMode, str] = {
    StudyMode.LOCATE: "locate",
    StudyMode.CLOSE_READ: "close_read",
    StudyMode.SOCRATIC: "socratic",
    StudyMode.COMPARE: "compare",
}


# ---------------------------------------------------------------------------
# 序列化
# ---------------------------------------------------------------------------


def _iso(value: Any) -> str | None:
    return value.isoformat() if value is not None else None


def events_url_for(run_id: str) -> str:
    return f"/api/v1/study/runs/{run_id}/events"


def _runs_for_session(session: Session, session_id: str) -> list[StudyRun]:
    return list(
        session.scalars(select(StudyRun).where(StudyRun.session_id == session_id)).all()
    )


def serialize_session(session: Session, row: StudySession) -> dict[str, Any]:
    runs = _runs_for_session(session, row.id)
    active = [run for run in runs if run.status not in study_repo.TERMINAL_STATUSES]
    # 优先 running，其次最近创建的非终态 Run（会话单 worker 队列）。
    active.sort(key=lambda run: (run.status == RunStatus.RUNNING.value, run.started_at or run.created_at or 0), reverse=True)
    message_count = (
        session.scalar(
            select(func.count())
            .select_from(StudyMessage)
            .where(StudyMessage.session_id == row.id)
        )
        or 0
    )
    scope = BookScope.model_validate(row.scope_json or {})
    anchor = ReadingAnchor.model_validate(row.user_anchor) if row.user_anchor else None
    view = StudySessionView(
        id=row.id,
        mode=row.mode,
        anchor=anchor,
        scope=scope,
        requested_authors=list(scope.author_keys or []),
        active_run_id=active[0].id if active else None,
        message_count=message_count,
        created_at=_iso(row.created_at),
        updated_at=_iso(row.updated_at),
    )
    return view.model_dump(mode="json")


def serialize_message(row: StudyMessage) -> dict[str, Any]:
    return StudyMessageView(
        id=row.id,
        session_id=row.session_id,
        run_id=row.run_id,
        ordinal=row.ordinal,
        role=row.role,
        content=row.content_json or {},
        anchor=row.anchor_json,
        citations=row.citations_json,
        origin=row.origin,
        created_at=_iso(row.created_at),
    ).model_dump(mode="json")


def serialize_run(run: StudyRun) -> dict[str, Any]:
    return StudyRunView(
        id=run.id,
        session_id=run.session_id,
        status=run.status,
        request=run.request_json,
        model_name=run.model_name,
        prompt_version=run.prompt_version,
        started_at=_iso(run.started_at),
        ended_at=_iso(run.ended_at),
        error_code=run.error_code,
        final_payload=run.final_payload,
        events_url=events_url_for(run.id),
        created_at=_iso(run.created_at),
        updated_at=_iso(run.updated_at),
    ).model_dump(mode="json")


# ---------------------------------------------------------------------------
# 会话
# ---------------------------------------------------------------------------


def _session_key_for(anchor: ReadingAnchor | None, mode: StudyMode) -> str:
    if anchor is None:
        return f"session_{short_digest(str(time.time_ns()))}"
    return f"session_{short_digest('anchor', anchor.document_id, mode.value)}"


def _normalize_anchor(
    session: Session, anchor: ReadingAnchor | None
) -> ReadingAnchor | None:
    """锚点必须指向 ready 文档中真实存在的 Block；否则 `CONTEXT_REQUIRED`。"""
    if anchor is None:
        return None
    resolved = context_service.resolve_reading_context(session, anchor=anchor)
    return resolved.resolved_anchor or anchor


def _normalize_scope(
    session: Session, anchor: ReadingAnchor | None, scope: BookScope
) -> BookScope:
    """单书阅读时 scope 由服务端派生为 `document_ids=[document_id]`（spec 14.5）。"""
    if anchor is not None:
        return BookScope(
            document_ids=[anchor.document_id],
            author_keys=list(scope.author_keys or []),
            source_roles=list(scope.source_roles) or [SourceRole.PRIMARY_TEXT],
        )
    return scope


def create_or_get_session(session: Session, body: SessionCreate) -> StudySession:
    """创建或幂等返回会话（spec 14.5，D61）。

    - 阅读模式（anchor 非空）：键由 `(document_id, mode)` 派生；已存在则更新锚点/范围；
    - 会话模式（anchor 为空且无 document_ids）：每次新建。
    """
    anchor = _normalize_anchor(session, body.anchor)
    scope = _normalize_scope(session, anchor, body.scope)
    session_id = _session_key_for(anchor, body.mode)
    existing = session.get(StudySession, session_id)
    if existing is not None:
        existing.user_anchor = anchor.model_dump(mode="json") if anchor else None
        existing.scope_json = scope.model_dump(mode="json")
        session.flush()
        return existing
    return study_repo.create_session(
        session,
        anchor=anchor,
        scope=scope,
        mode=body.mode.value,
        session_id=session_id,
    )


# ---------------------------------------------------------------------------
# Run 创建
# ---------------------------------------------------------------------------


def _prompt_version(mode: StudyMode) -> str:
    stem = _MODE_PROMPT_STEM[mode]
    digest = hashlib.sha256()
    for kind in ("system", "user"):
        digest.update(prompt_path(f"{stem}_{kind}").read_bytes())
    return f"{stem}-{digest.hexdigest()[:12]}"


def submit_run(
    session: Session,
    body: RunCreate,
    *,
    manager: RunManager,
    settings: Settings | None = None,
) -> StudyRun:
    """校验、建 Run、写用户消息并排队；任何校验失败都不创建 Run 行（D62）。"""
    settings = settings or manager.settings
    study_session = study_repo.get_session(session, body.session_id)
    if study_session is None:
        raise ServiceError(
            "SESSION_NOT_FOUND", "学习会话不存在。", 404, {"session_id": body.session_id}
        )
    query = body.query.strip()
    if not query:
        raise ServiceError("INVALID_ARGUMENTS", "问题不能为空。", 422)
    mode = body.mode or StudyMode(study_session.mode)
    if mode not in M11_MODES:
        raise ServiceError(
            "INVALID_ARGUMENTS",
            f"模式 {mode.value} 尚未接入（当前仅支持 locate）。",
            422,
            {"mode": mode.value, "reason": "mode_not_available"},
        )
    if not manager.available():
        raise ServiceError(
            "PROVIDER_UNAVAILABLE",
            "模型尚未配置，无法创建学习 Run。",
            409,
        )

    anchor = _normalize_anchor(session, body.anchor)
    if anchor is None:
        stored = (
            ReadingAnchor.model_validate(study_session.user_anchor)
            if study_session.user_anchor
            else None
        )
        anchor = _normalize_anchor(session, stored) if stored is not None else None
    if anchor is None:
        raise ServiceError(
            "CONTEXT_REQUIRED",
            "阅读模式需要先给出当前段落 Anchor。",
            422,
            {"missing": ["anchor"]},
        )
    stored_scope = BookScope.model_validate(study_session.scope_json or {})
    scope = _normalize_scope(session, anchor, body.scope or stored_scope)

    if study_session.user_anchor != anchor.model_dump(mode="json"):
        study_session.user_anchor = anchor.model_dump(mode="json")
        study_session.scope_json = scope.model_dump(mode="json")

    request = {
        "query": query,
        "mode": mode.value,
        "anchor": anchor.model_dump(mode="json"),
        "scope": scope.model_dump(mode="json"),
        "client_context": body.client_context or {},
    }
    run = study_repo.create_run(
        session,
        session_id=study_session.id,
        model_name=settings.model_name or "fake",
        prompt_version=_prompt_version(mode),
        request_json=request,
    )
    study_repo.append_message(
        session,
        session_id=study_session.id,
        run_id=run.id,
        role="user",
        content={"text": query},
        anchor=anchor.model_dump(mode="json"),
        origin="user",
    )
    session.commit()
    manager.submit(run.id)
    return run


def _evidence_citations(
    session: Session, span_ids: list[str], scope: BookScope
) -> list[dict[str, Any]]:
    """由已物化 Span 组装证据卡片（`EvidenceItem` 列表，spec 8.4）；无 Span 时为空。"""
    if not span_ids:
        return []
    packet: EvidencePacket = evidence_service.build_evidence_packet(
        session, span_ids=span_ids, scope=scope
    )
    return [
        item.model_dump(mode="json")
        for group in packet.groups
        for item in group.items
    ]


# ---------------------------------------------------------------------------
# 执行（RunManager worker 线程内）
# ---------------------------------------------------------------------------


def _history_for(session: Session, session_id: str, run_id: str) -> list[dict[str, Any]]:
    """本会话其他消息的文本作为历史（只取 user/assistant，排除本 Run 的消息）。"""
    history: list[dict[str, Any]] = []
    for message in study_repo.messages_for_session(session, session_id):
        if message.run_id == run_id:
            continue
        if message.role not in {"user", "assistant"}:
            continue
        text = str((message.content_json or {}).get("text") or "").strip()
        if text:
            history.append({"role": message.role, "content": text})
    return history


def _load_loop_inputs(session: Session, run_id: str) -> tuple[StudyRun, AgentLoopRequest]:
    run = study_repo.get_run(session, run_id)
    if run is None:
        raise ServiceError("RUN_NOT_FOUND", "学习 Run 不存在。", 404, {"run_id": run_id})
    request = run.request_json or {}
    anchor = (
        ReadingAnchor.model_validate(request["anchor"]) if request.get("anchor") else None
    )
    scope = BookScope.model_validate(request.get("scope") or {})
    return run, AgentLoopRequest(
        question=str(request.get("query") or ""),
        mode=StudyMode(request.get("mode") or StudyMode.LOCATE.value),
        anchor=anchor,
        scope=scope,
        history=_history_for(session, run.session_id, run.id),
        session_id=run.session_id,
    )


def _safe_emit(emitter: EventEmitter, event_type: str, payload: dict[str, Any]) -> None:
    try:
        emitter.emit(event_type, payload)
    except Exception:  # noqa: BLE001 - 事件失败不影响终态落库
        logger.exception("Run 事件写入失败：%s", event_type)


async def execute_run(
    run_id: str,
    *,
    settings: Settings,
    gateway: Any,
    token: CancellationToken,
) -> None:
    """执行一次 Run 并把结果落成终态、事件与消息（D44/D58/D59/D60）。"""
    with get_session_factory()() as session:
        run, loop_request = _load_loop_inputs(session, run_id)
        session_id = run.session_id
        model_name = run.model_name
        prompt_version = run.prompt_version
        scope = loop_request.scope

    emitter = EventEmitter(run_id, SqliteEventStore(get_session_factory()), mirror=JsonlEventMirror(settings))
    _safe_emit(
        emitter,
        "run.started",
        {
            "status": RunStatus.RUNNING.value,
            "mode": loop_request.mode.value,
            "model_name": model_name,
            "prompt_version": prompt_version,
        },
    )

    if gateway is None:
        result = AgentLoopResult(status="failed", error_code="PROVIDER_UNAVAILABLE", steps=0)
    else:
        runtime = ToolRuntime(settings=settings, event_sink=event_sink_for(emitter))
        loop = AgentLoop(
            model=gateway,
            tools=runtime,
            emitter=emitter,
            settings=settings,
            run_id=run_id,
            session_id=session_id,
            cancel_token=token,
        )
        try:
            result = await loop.run(loop_request)
        except Exception:  # noqa: BLE001 - PromptError 等运行时异常转 failed，不留 running
            logger.exception("AgentLoop 执行失败", extra={"run_id": run_id})
            result = AgentLoopResult(status="failed", error_code="INTERNAL_ERROR", steps=0)
        finally:
            runtime.close()

    _finish_run(run_id, result, emitter, settings, scope)


def _finish_run(
    run_id: str,
    result: AgentLoopResult,
    emitter: EventEmitter,
    settings: Settings,
    scope: BookScope,
) -> None:
    """终态落库：状态机、证据事件、消息与 final_payload（8.7 v1.8）。

    顺序：先只读阶段算好 citations/final_payload，再发事件（独立连接写 `agent_events`），
    最后在单个写事务里写消息与状态并 commit——写事务期间不跨连接写事件，避免 SQLite 写锁互等。
    """
    with get_session_factory()() as session:
        run = study_repo.get_run(session, run_id)
        if run is None or run.status != RunStatus.RUNNING.value:
            return
        session_id = run.session_id
        anchor_dict = (run.request_json or {}).get("anchor")
        try:
            citations = _evidence_citations(session, result.evidence_span_ids, scope)
        except ServiceError:
            citations = []
        final_payload: dict[str, Any] | None = None
        if result.status == "needs_user_input":
            code = result.error_code or "CONTEXT_REQUIRED"
            anchor = ReadingAnchor.model_validate(anchor_dict) if anchor_dict else None
            try:
                packet = evidence_service.build_evidence_packet(
                    session,
                    span_ids=list(result.evidence_span_ids),
                    scope=scope,
                    anchor=anchor,
                    missing_author_keys=list(scope.author_keys or []),
                )
            except ServiceError:
                packet = EvidencePacket(anchor=None, scope=scope, groups=[], section_context=[])
            final_payload = {
                "run_id": run_id,
                "status": AnswerStatus.NEEDS_USER_INPUT.value,
                "answer_blocks": [],
                "evidence_groups": [g.model_dump(mode="json") for g in packet.groups],
                "citations": citations,
                "teaching": None,
                "discussion_mode": False,
                "missing_authors": list(packet.missing_authors),
                "memory_proposals": [],
                "warnings": [code],
                "error_code": code,
            }
        # 只读阶段结束：释放任何隐式读事务后再跨连接发事件
        session.rollback()

    if result.evidence_span_ids:
        _safe_emit(
            emitter,
            "evidence.collected",
            {"span_ids": list(result.evidence_span_ids), "count": len(result.evidence_span_ids)},
        )
    if result.status == "draft":
        _safe_emit(
            emitter,
            "run.completed",
            {
                "status": RunStatus.COMPLETED.value,
                "answer_status": (
                    AnswerStatus.ANSWERED.value
                    if result.evidence_span_ids
                    else AnswerStatus.INSUFFICIENT_EVIDENCE.value
                ),
                "validated": False,
            },
        )
    elif result.status == "needs_user_input":
        _safe_emit(
            emitter,
            "run.completed",
            {"status": RunStatus.COMPLETED.value, "answer_status": AnswerStatus.NEEDS_USER_INPUT.value},
        )
    elif result.status == "cancelled":
        _safe_emit(emitter, "run.cancelled", {"status": RunStatus.CANCELLED.value})
    else:
        code = result.error_code or "INTERNAL_ERROR"
        _safe_emit(
            emitter,
            "run.failed",
            {"status": RunStatus.FAILED.value, "error_code": code},
        )

    with get_session_factory()() as session:
        run = study_repo.get_run(session, run_id)
        if run is None or run.status != RunStatus.RUNNING.value:
            return
        if result.status == "draft":
            final_status = RunStatus.COMPLETED
            study_repo.append_message(
                session,
                session_id=session_id,
                run_id=run_id,
                role="assistant",
                content={
                    "text": str((result.message or {}).get("content") or "").strip(),
                    "validated": False,
                    "draft": True,
                    "evidence_span_ids": list(result.evidence_span_ids),
                    "steps": result.steps,
                    "usage": result.usage,
                },
                anchor=anchor_dict,
                citations=citations,
                origin="assistant",
            )
        elif result.status == "needs_user_input":
            code = result.error_code or "CONTEXT_REQUIRED"
            final_status = RunStatus.COMPLETED
            study_repo.append_message(
                session,
                session_id=session_id,
                run_id=run_id,
                role="assistant",
                content={
                    "text": _needs_user_input_text(code),
                    "validated": False,
                    "draft": False,
                    "needs_user_input": True,
                    "error_code": code,
                    "evidence_span_ids": list(result.evidence_span_ids),
                },
                anchor=anchor_dict,
                citations=citations,
                origin="assistant",
            )
        elif result.status == "cancelled":
            final_status = RunStatus.CANCELLED
            study_repo.append_message(
                session,
                session_id=session_id,
                run_id=run_id,
                role="system",
                content={
                    "status": RunStatus.CANCELLED.value,
                    "message": "已取消。",
                    "evidence_span_ids": list(result.evidence_span_ids),
                },
                anchor=anchor_dict,
                citations=citations,
                origin="system",
            )
        else:
            code = result.error_code or "INTERNAL_ERROR"
            final_status = RunStatus.FAILED
            study_repo.append_message(
                session,
                session_id=session_id,
                run_id=run_id,
                role="system",
                content={
                    "status": RunStatus.FAILED.value,
                    "error_code": code,
                    "error_details": dict(result.error_details or {}),
                    "message": _failure_text(code),
                    "evidence_span_ids": list(result.evidence_span_ids),
                },
                anchor=anchor_dict,
                citations=citations,
                origin="system",
            )
        study_repo.transition_run(
            session,
            run,
            final_status,
            error_code=code if final_status == RunStatus.FAILED else None,
            final_payload=final_payload,
        )
        session.commit()


def _failure_text(code: str) -> str:
    table = {
        "SPAN_INTEGRITY_ERROR": "原文证据校验失败，已停止。",
        "INVALID_ARGUMENTS": "工具参数不合法，已停止。",
        "PERMISSION_DENIED": "当前 Run 不允许调用该工具，已停止。",
        "TOO_MANY_TOOL_FAILURES": "连续工具失败次数达到上限，已停止。",
        "MAX_STEPS_EXCEEDED": "达到最大模型轮次上限，已停止。",
        "PROVIDER_UNAVAILABLE": "模型服务暂不可用，请稍后重试。",
        "TIMEOUT": "模型请求超时，请稍后重试。",
        "RUN_INTERRUPTED": "服务重启导致执行中断，请重新发起。",
        "INTERNAL_ERROR": "服务内部错误，请查看本地日志。",
    }
    return table.get(code, f"Run 执行失败：{code}")


def _needs_user_input_text(code: str) -> str:
    if code == "CONTEXT_REQUIRED":
        return "需要补充上下文（例如重新选择段落或候选），请确认后重试。"
    if code == "NO_EVIDENCE":
        return "未在当前书库中找到足够依据。"
    return f"需要用户补充输入：{code}"


def fail_run_unexpected(run_id: str) -> None:
    """worker 兜底：把仍是 running 的 Run 置 failed(INTERNAL_ERROR)。"""
    with get_session_factory()() as session:
        run = study_repo.get_run(session, run_id)
        if run is None or run.status != RunStatus.RUNNING.value:
            return
        try:
            study_repo.transition_run(
                session, run, RunStatus.FAILED, error_code="INTERNAL_ERROR"
            )
            session.commit()
        except ServiceError:
            session.rollback()


# ---------------------------------------------------------------------------
# 取消与 resume
# ---------------------------------------------------------------------------


def _emitter_for(run_id: str, settings: Settings | None = None) -> EventEmitter:
    return EventEmitter(
        run_id,
        SqliteEventStore(get_session_factory()),
        mirror=JsonlEventMirror(settings or get_settings()),
    )


def cancel_run(session: Session, run_id: str, manager: RunManager) -> StudyRun:
    """取消 Run（spec 8.7，D44）。

    - pending/awaiting_confirmation：直接转 cancelled 并发 `run.cancelled`；
    - running：只触发 CancellationToken，最终状态与事件由 worker 写；
    - 终态：幂等返回当前状态。
    """
    run = study_repo.get_run(session, run_id)
    if run is None:
        raise ServiceError("RUN_NOT_FOUND", "学习 Run 不存在。", 404, {"run_id": run_id})
    if run.status in study_repo.TERMINAL_STATUSES:
        return run
    with manager.lock():
        session.refresh(run)
        if run.status == RunStatus.RUNNING.value:
            manager.request_cancel(run_id)
            return run
        if run.status in {RunStatus.PENDING.value, RunStatus.AWAITING_CONFIRMATION.value}:
            # 先提交状态，再跨连接发事件（写事务不能与独立事件连接重叠）。
            study_repo.transition_run(session, run, RunStatus.CANCELLED)
            study_repo.append_message(
                session,
                session_id=run.session_id,
                run_id=run_id,
                role="system",
                content={"status": RunStatus.CANCELLED.value, "message": "已取消。"},
                anchor=(run.request_json or {}).get("anchor"),
                origin="system",
            )
            session.commit()
            _safe_emit(
                _emitter_for(run_id, manager.settings),
                "run.cancelled",
                {"status": RunStatus.CANCELLED.value},
            )
            return run
    return run


def resume_run(session: Session, run_id: str, body: ResumeCreate) -> StudyRun:
    """显式 resume（spec 14.5，M11 占位，D57）。

    仅 `awaiting_confirmation` 可恢复；M11 只实现 `decision=reject` 立即完成。
    """
    run = study_repo.get_run(session, run_id)
    if run is None:
        raise ServiceError("RUN_NOT_FOUND", "学习 Run 不存在。", 404, {"run_id": run_id})
    if (
        run.status == RunStatus.COMPLETED.value
        and run.final_payload
        and run.final_payload.get("resumed_decision") == "reject"
    ):
        return run  # 重复 resume：幂等返回当前状态，不重复发事件
    if run.status != RunStatus.AWAITING_CONFIRMATION.value:
        raise ServiceError(
            "INVALID_ARGUMENTS",
            "仅 awaiting_confirmation 的 Run 可以 resume。",
            422,
            {"run_id": run_id, "status": run.status},
        )
    if body.decision != "reject":
        raise ServiceError(
            "INVALID_ARGUMENTS",
            "审批恢复需要 LangGraph（M12）接入后才可用；当前只支持 reject。",
            422,
            {"reason": "graph_not_available", "decision": body.decision},
        )
    # 事务顺序：先写 RUNNING 并提交，再发 run.resumed；随后写消息与 COMPLETED 再提交，
    # 最后发 run.completed。任何写事务期间都不跨连接写 agent_events。
    study_repo.transition_run(session, run, RunStatus.RUNNING)
    session.commit()
    _safe_emit(
        _emitter_for(run_id),
        "run.resumed",
        {
            "resumed_from": RunStatus.AWAITING_CONFIRMATION.value,
            "decision": body.decision,
            "proposal_id": body.proposal_id,
        },
    )
    payload = {
        "run_id": run_id,
        "status": AnswerStatus.INSUFFICIENT_EVIDENCE.value,
        "answer_blocks": [],
        "evidence_groups": [],
        "citations": [],
        "teaching": None,
        "discussion_mode": False,
        "missing_authors": [],
        "memory_proposals": [],
        "warnings": ["用户拒绝了记忆提案。"],
        "resumed_decision": "reject",
        "proposal_id": body.proposal_id,
    }
    study_repo.append_message(
        session,
        session_id=run.session_id,
        run_id=run_id,
        role="assistant",
        content={
            "text": "已拒绝记忆提案，本次 Run 结束。",
            "validated": False,
            "draft": False,
            "resumed_decision": "reject",
        },
        anchor=(run.request_json or {}).get("anchor"),
        origin="assistant",
    )
    study_repo.transition_run(
        session, run, RunStatus.COMPLETED, final_payload=payload
    )
    session.commit()
    _safe_emit(_emitter_for(run_id), "run.completed", {"status": RunStatus.COMPLETED.value})
    return run


def general_discussion_unavailable(session: Session, run_id: str) -> None:
    run = study_repo.get_run(session, run_id)
    if run is None:
        raise ServiceError("RUN_NOT_FOUND", "学习 Run 不存在。", 404, {"run_id": run_id})
    raise ServiceError(
        "INVALID_ARGUMENTS",
        "一般性讨论将在 M13b/M14 接入后可用。",
        422,
        {"reason": "not_available"},
    )


# ---------------------------------------------------------------------------
# trace
# ---------------------------------------------------------------------------


def trace_for_run(
    session: Session, run_id: str, settings: Settings | None = None
) -> dict[str, Any]:
    """合并 `agent_events` 与 `GRAPH_TRACE_PATH` 的图节点事件（D48）。"""
    run = study_repo.get_run(session, run_id)
    if run is None:
        raise ServiceError("RUN_NOT_FOUND", "学习 Run 不存在。", 404, {"run_id": run_id})
    settings = settings or get_settings()
    events = [
        {
            "sequence": row.sequence,
            "event_type": row.event_type,
            "payload": row.payload or {},
            "created_at": _iso(row.created_at),
        }
        for row in study_repo.events_for_run(session, run_id)
    ]
    graph_events: list[dict[str, Any]] = []
    path = settings.resolved_graph_trace_path
    if path.is_file():
        with path.open(encoding="utf-8") as handle:
            for line in handle:
                line = line.strip()
                if not line:
                    continue
                try:
                    record = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(record, dict) and record.get("run_id") == run_id:
                    graph_events.append(record)
    return StudyTraceView(
        run_id=run_id, events=events, graph_events=graph_events
    ).model_dump(mode="json")


__all__ = [
    "M11_MODES",
    "cancel_run",
    "create_or_get_session",
    "events_url_for",
    "execute_run",
    "fail_run_unexpected",
    "general_discussion_unavailable",
    "resume_run",
    "serialize_message",
    "serialize_run",
    "serialize_session",
    "submit_run",
    "trace_for_run",
]
