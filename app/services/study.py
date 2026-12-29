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

from app.agent import output as output_service
from app.agent.prompts import prompt_path
from app.config import Settings, get_settings
from app.domain.enums import AnswerStatus, RunStatus, SourceRole, StudyMode
from app.domain.harness import AgentLoopRequest, AgentLoopResult
from app.domain.models import BookScope, EvidencePacket, ReadingAnchor, StudyAnswer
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
from app.repository import books as books_repo
from app.repository import study as study_repo
from app.repository.db import get_session_factory
from app.repository.models import StudyMessage, StudyRun, StudySession
from app.retrieval import context as context_service
from app.services import citation_renderer
from app.services import evidence as evidence_service
from app.services import memory as memory_service
from app.services import teaching as teaching_service
from app.services.errors import ServiceError

logger = logging.getLogger("app.services.study")

# M14（v1.13）：四套 prompt 全部接入（locate/close_read/socratic/compare）。
SUPPORTED_MODES: frozenset[StudyMode] = frozenset(
    {
        StudyMode.LOCATE,
        StudyMode.CLOSE_READ,
        StudyMode.SOCRATIC,
        StudyMode.COMPARE,
    }
)
# 兼容旧导入名（M11 时期只有 locate）。
M11_MODES = SUPPORTED_MODES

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


def _interrupt_for(run: StudyRun) -> dict[str, Any] | None:
    """`StudyRunView.interrupt`（spec 11.7）：仅 awaiting_confirmation 时非空。"""
    if run.status != RunStatus.AWAITING_CONFIRMATION.value:
        return None
    request = run.request_json or {}
    info = request.get("_interrupt")
    return dict(info) if isinstance(info, dict) else None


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
        interrupt=_interrupt_for(run),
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


# 【提交 Run 的第一原则】先做完所有前置校验（会话存在、问题非空、模式合法、compare 必须点名作者、阅读模式必须有 anchor、模型可用），
# 任何校验失败直接抛错，不往数据库插脏 Run。全部通过才建 pending Run + 写 user 消息并 commit，最后才交给 RunManager 入队。
# 返回 HTTP 202 Accepted（已受理，异步执行），并附带 SSE 订阅地址 events_url。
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
    if mode not in SUPPORTED_MODES:
        raise ServiceError(
            "INVALID_ARGUMENTS",
            f"模式 {mode.value} 尚未接入。",
            422,
            {"mode": mode.value, "reason": "mode_not_available"},
        )
    if not manager.available():
        raise ServiceError(
            "PROVIDER_UNAVAILABLE",
            "模型尚未配置，无法创建学习 Run。",
            409,
        )

    stored_scope = BookScope.model_validate(study_session.scope_json or {})
    requested_scope = body.scope or stored_scope
    if mode == StudyMode.COMPARE:
        # 14.5：compare 不要求 Anchor；未点名作者不得猜测，返回可选作者列表。
        anchor = None
        scope = BookScope(
            document_ids=list(requested_scope.document_ids or []),
            work_ids=list(requested_scope.work_ids or []),
            author_keys=list(requested_scope.author_keys or []),
            source_roles=list(requested_scope.source_roles) or [SourceRole.PRIMARY_TEXT],
        )
        if not scope.author_keys and not (body.client_context or {}).get("discussion_mode"):
            authors = teaching_service.available_authors(session)
            raise ServiceError(
                "CONTEXT_REQUIRED",
                "跨作者对比需要点名作者（author_keys）。",
                422,
                {"missing": ["author_keys"], "available_authors": authors},
            )
    else:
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
        scope = _normalize_scope(session, anchor, requested_scope)
        if study_session.user_anchor != anchor.model_dump(mode="json"):
            study_session.user_anchor = anchor.model_dump(mode="json")
            study_session.scope_json = scope.model_dump(mode="json")

    request = {
        "query": query,
        "mode": mode.value,
        "anchor": anchor.model_dump(mode="json") if anchor is not None else None,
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
        anchor=anchor.model_dump(mode="json") if anchor is not None else None,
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


def _draft_message_text(answer: Any) -> str:
    """已验证回答的展示文本：Claim 文本按顺序拼接；一般性讨论取讨论正文。"""
    parts = [claim.text.strip() for claim in answer.claims if claim.text.strip()]
    if parts:
        return "\n".join(parts)
    if answer.general_discussion is not None:
        return answer.general_discussion.text.strip()
    return ""


def _build_teaching_for_mode(
    mode: StudyMode,
    *,
    teaching_context: dict[str, Any] | None,
    packets: list[EvidencePacket],
    discussion_mode: bool = False,
) -> dict[str, Any] | None:
    if discussion_mode:
        return None
    context = dict(teaching_context or {})
    requested = (
        list(context.get("requested_authors") or [])
        if mode == StudyMode.COMPARE
        else []
    )
    return teaching_service.build_teaching(
        mode,
        hint_level=context.get("hint_level"),
        socratic_exited=bool(context.get("socratic_exited")),
        close_read_next_available=bool(context.get("next_passage_available", True)),
        requested_authors=requested,
        missing_authors=teaching_service.missing_authors_from_packets(packets),
    )


def _declare_missing_authors(
    final_payload: dict[str, Any], packet: EvidencePacket, mode: StudyMode
) -> dict[str, Any]:
    if mode != StudyMode.COMPARE:
        return final_payload
    missing = teaching_service.missing_authors_from_packets([packet])
    if not missing:
        return final_payload
    current = list(final_payload.get("missing_authors") or [])
    for key in missing:
        if key not in current:
            current.append(key)
    final_payload["missing_authors"] = current
    warnings = list(final_payload.get("warnings") or [])
    for key in current:
        message = f"missing_author:{key}"
        if message not in warnings:
            warnings.append(message)
    final_payload["warnings"] = warnings
    return final_payload


def _validate_draft_answer(
    session: Session,
    *,
    run_id: str,
    result: AgentLoopResult,
    scope: BookScope,
    anchor: ReadingAnchor | None,
    mode: StudyMode,
    discussion_requested: bool = False,
    teaching_context: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """M13a 直接 Loop 路径：解析并校验最终 draft（spec 11.11）。"""
    text = str((result.message or {}).get("content") or "").strip()
    span_ids = list(result.evidence_span_ids)
    try:
        answer = output_service.parse_study_answer(text)
    except output_service.StudyAnswerFormatError as exc:
        return {
            "ok": False,
            "answer": None,
            "errors": [
                {
                    "code": "answer_not_json",
                    "message": str(exc),
                    "fixable": True,
                    "claim_index": None,
                    "span_ids": [],
                }
            ],
            "final_payload": None,
            "citations_evidence": [],
            "citations": [],
        }

    try:
        packet = evidence_service.build_evidence_packet(
            session,
            span_ids=span_ids,
            scope=scope,
            anchor=anchor,
            missing_author_keys=list(scope.author_keys or []),
        )
    except ServiceError as exc:
        return {
            "ok": False,
            "answer": None,
            "errors": [
                {
                    "code": "span_integrity_error" if exc.code == "SPAN_INTEGRITY_ERROR" else "unknown_span",
                    "message": exc.message,
                    "fixable": False,
                    "claim_index": None,
                    "span_ids": [],
                }
            ],
            "final_payload": None,
            "citations_evidence": [],
            "citations": [],
        }

    referenced: list[str] = []
    for claim in answer.claims:
        for span_id in claim.evidence_span_ids:
            if span_id not in referenced:
                referenced.append(span_id)
    inspection = citation_renderer.inspect_spans(session, referenced)
    validation = output_service.validate_answer(
        answer,
        evidence_packets=[packet],
        mode=mode,
        span_integrity=inspection.integrity,
        known_span_ids=inspection.known_span_ids,
        discussion_requested=discussion_requested,
        teaching_context=teaching_service.validation_context_from(teaching_context),
    )
    if not validation.ok:
        return {
            "ok": False,
            "answer": answer,
            "errors": [error.model_dump(mode="json") for error in validation.errors],
            "final_payload": None,
            "citations_evidence": [],
            "citations": [],
        }

    try:
        citations = citation_renderer.render_citations(session, referenced)
    except ServiceError as exc:
        return {
            "ok": False,
            "answer": answer,
            "errors": [
                {
                    "code": "span_integrity_error" if exc.code == "SPAN_INTEGRITY_ERROR" else "unknown_span",
                    "message": exc.message,
                    "fixable": False,
                    "claim_index": None,
                    "span_ids": [],
                }
            ],
            "final_payload": None,
            "citations_evidence": [],
            "citations": [],
        }
    citations_json = [citation.model_dump(mode="json") for citation in citations]
    citations_evidence = _evidence_citations(session, referenced, scope) if referenced else []
    teaching = _build_teaching_for_mode(
        mode,
        teaching_context=teaching_context,
        packets=[packet],
        discussion_mode=bool(answer.discussion_mode or answer.general_discussion is not None),
    )
    final_payload = output_service.build_final_payload(
        run_id=run_id,
        answer=answer,
        evidence_packets=[packet],
        mode=mode,
        citations=citations_json,
        teaching=teaching,
    )
    final_payload = _declare_missing_authors(final_payload, packet, mode)
    return {
        "ok": True,
        "answer": answer,
        "errors": [],
        "final_payload": final_payload,
        "citations_evidence": citations_evidence,
        "citations": citations_json,
    }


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


# 【无状态重建上下文】Run 的一切输入（anchor、scope、教学模式上下文、active 记忆、最近历史消息）都从数据库重新拼出来。
# 好处是进程重启或换 worker 执行都不依赖内存缓存；服务端从 DB 重算 teaching_context，不信任前端传来的 hint_level。
def _load_loop_inputs(session: Session, run_id: str) -> tuple[StudyRun, AgentLoopRequest]:
    run = study_repo.get_run(session, run_id)
    if run is None:
        raise ServiceError("RUN_NOT_FOUND", "学习 Run 不存在。", 404, {"run_id": run_id})
    request = run.request_json or {}
    anchor = (
        ReadingAnchor.model_validate(request["anchor"]) if request.get("anchor") else None
    )
    scope = BookScope.model_validate(request.get("scope") or {})
    client_context = dict(request.get("client_context") or {})
    mode = StudyMode(request.get("mode") or StudyMode.LOCATE.value)
    teaching_context = teaching_service.teaching_context_for_run(
        session,
        mode=mode,
        query=str(request.get("query") or ""),
        anchor=anchor,
        scope=scope,
        session_id=run.session_id,
        client_context=client_context,
        run_id=run.id,
    )
    work_id = (
        books_repo.work_id_for_document(session, anchor.document_id)
        if anchor is not None and anchor.document_id
        else (scope.work_ids[0] if scope.work_ids else None)
    )
    learner_memory = memory_service.recall_for_context(session, work_id=work_id, limit=8)
    return run, AgentLoopRequest(
        question=str(request.get("query") or ""),
        mode=mode,
        anchor=anchor,
        scope=scope,
        history=_history_for(session, run.session_id, run.id),
        session_id=run.session_id,
        discussion_mode=bool(client_context.get("discussion_mode")),
        expand_retrieval=bool(client_context.get("expand_retrieval")),
        hint_level=(
            int(teaching_context.get("hint_level") or 0)
            if mode == StudyMode.SOCRATIC
            else None
        ),
        socratic_exited=bool(teaching_context.get("socratic_exited")),
        continuation_requested=bool(teaching_context.get("continuation_requested")),
        next_passage_available=bool(teaching_context.get("next_passage_available", True)),
        requested_authors=list(teaching_context.get("requested_authors") or []),
        learner_memory=learner_memory,
    )


def _safe_emit(emitter: EventEmitter, event_type: str, payload: dict[str, Any]) -> None:
    try:
        emitter.emit(event_type, payload)
    except Exception:  # noqa: BLE001 - 事件失败不影响终态落库
        logger.exception("Run 事件写入失败：%s", event_type)


# 【Run 执行总入口（worker 线程内）】先确认 Run 是 running 并发 run.started 事件，然后按开关分两条路：
# 1) settings.study_graph_enabled=True -> 走 _execute_graph（LangGraph 图，带 refine/repair 循环与断点恢复）；
# 2) 默认 False -> 直接 ToolRuntime + AgentLoop（轻量直跑）。两条路最终殊途同归到 _finish_run 系列收尾。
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
    elif (
        loop_request.mode == StudyMode.CLOSE_READ
        and loop_request.continuation_requested
        and not loop_request.next_passage_available
        and not loop_request.discussion_mode
    ):
        # M14：close_read 不续编 —— 当前段之后没有后续原文，直接 needs_user_input。
        result = AgentLoopResult(
            status="needs_user_input",
            error_code="NO_EVIDENCE",
            error_details={"reason": "continuation_not_available"},
            steps=0,
        )
    elif getattr(settings, "study_graph_enabled", False):
        await _execute_graph(
            run_id,
            settings=settings,
            gateway=gateway,
            token=token,
            emitter=emitter,
            session_id=session_id,
            loop_request=loop_request,
            scope=scope,
        )
        return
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

    support_audit = None
    if (
        getattr(settings, "support_judge_enabled", False)
        and gateway is not None
        and result.status == "draft"
    ):
        with get_session_factory()() as audit_session:
            audit_run = study_repo.get_run(audit_session, run_id)
            question = str((audit_run.request_json or {}).get("query")) if audit_run else ""
        support_audit = await _support_audit_for_result(
            run_id, result, gateway=gateway, scope=scope, question=question
        )
    _finish_run(run_id, result, emitter, settings, scope, support_audit=support_audit)


async def _support_audit_for_result(
    run_id: str,
    result: AgentLoopResult,
    *,
    gateway: Any,
    scope: BookScope,
    question: str = "",
) -> list[dict[str, str]] | None:
    """可选 judge 抽样（D81）：仅当 SUPPORT_JUDGE_ENABLED=true；失败返回 None。"""
    from app.services import claim_support

    text = str((result.message or {}).get("content") or "").strip()
    try:
        answer = output_service.parse_study_answer(text)
    except output_service.StudyAnswerFormatError:
        return None
    if not answer.claims:
        return None
    try:
        with get_session_factory()() as session:
            packet = evidence_service.build_evidence_packet(
                session, span_ids=list(result.evidence_span_ids), scope=scope
            )
        items = [item for group in packet.groups for item in group.items]
        items = [item for item in items if item.exact_text]
        return await claim_support.sample_support_audit(
            answer=answer, items=items, gateway=gateway, question=question
        )
    except Exception:  # noqa: BLE001 - 审计失败不影响终态
        logger.warning("support_audit 抽样失败（不影响 Run）", extra={"run_id": run_id})
        return None


async def _execute_graph(
    run_id: str,
    *,
    settings: Settings,
    gateway: Any,
    token: CancellationToken,
    emitter: EventEmitter,
    session_id: str,
    loop_request: AgentLoopRequest,
    scope: BookScope,
) -> None:
    """图路径执行（M12，spec 11.0）：共享同一执行器与终态落库。"""
    from app.agent import study_graph

    runtime = study_graph.build_runtime(
        settings=settings,
        gateway=gateway,
        emitter=emitter,
        run_id=run_id,
        session_id=session_id,
        cancel_token=token,
    )
    state = study_graph.initial_state(
        run_id=run_id,
        session_id=session_id,
        user_query=loop_request.question,
        mode=loop_request.mode.value,
        anchor=loop_request.anchor.model_dump(mode="json") if loop_request.anchor else None,
        scope=loop_request.scope.model_dump(mode="json"),
        history=loop_request.history,
        client_context=_client_context_for_run(run_id),
    )
    try:
        outcome = await study_graph.run_graph(runtime, state=state)
    except Exception:  # noqa: BLE001 - 图运行时异常转 failed，不留 running
        logger.exception("StudyGraph 执行失败", extra={"run_id": run_id})
        result = AgentLoopResult(status="failed", error_code="INTERNAL_ERROR", steps=0)
        _finish_run(run_id, result, emitter, settings, scope)
        return
    if outcome.interrupted:
        _mark_awaiting_confirmation(run_id, outcome.interrupt or {})
        return
    support_audit = None
    if getattr(settings, "support_judge_enabled", False) and gateway is not None:
        support_audit = await _support_audit_for_state(
            outcome.state, gateway=gateway, scope=scope
        )
    _finish_graph_outcome(
        run_id, outcome.state, emitter, settings, scope, support_audit=support_audit
    )


async def _support_audit_for_state(
    state: dict[str, Any],
    *,
    gateway: Any,
    scope: BookScope,
) -> list[dict[str, str]] | None:
    """图路径的可选 judge 抽样（D81）：失败返回 None，不影响终态。"""
    from app.services import claim_support

    answer_raw = state.get("answer") or {}
    try:
        answer = StudyAnswer.model_validate(answer_raw)
    except Exception:  # noqa: BLE001
        return None
    if not answer.claims or not state.get("validated_answer"):
        return None
    final_payload = state.get("final_payload") or {}
    if final_payload.get("discussion_mode"):
        return None
    items = []
    try:
        with get_session_factory()() as session:
            packet = evidence_service.build_evidence_packet(
                session,
                span_ids=list(state.get("evidence") or []),
                scope=scope,
            )
        items = [
            item for group in packet.groups for item in group.items if item.exact_text
        ]
        return await claim_support.sample_support_audit(
            answer=answer,
            items=items,
            gateway=gateway,
            question=str(state.get("user_query") or ""),
        )
    except Exception:  # noqa: BLE001 - 审计失败不影响终态
        logger.warning("support_audit 抽样失败（图路径，不影响 Run）")
        return None


def _client_context_for_run(run_id: str) -> dict[str, Any]:
    with get_session_factory()() as session:
        run = study_repo.get_run(session, run_id)
        if run is None:
            return {}
        return dict((run.request_json or {}).get("client_context") or {})


# 【图挂起 -> Run 挂起】把图返回的中断信息存进 Run.request_json 的 _interrupt 字段，并把 Run 状态推进为 awaiting_confirmation。
# 这样即使刷新页面或重启后端，前端 GET /study/runs/{id} 依然能拿到中断卡片数据继续操作。
def _mark_awaiting_confirmation(run_id: str, interrupt_info: dict[str, Any]) -> None:
    with get_session_factory()() as session:
        run = study_repo.get_run(session, run_id)
        if run is None or run.status != RunStatus.RUNNING.value:
            return
        request = dict(run.request_json or {})
        request["_interrupt"] = dict(interrupt_info)
        run.request_json = request
        study_repo.transition_run(session, run, RunStatus.AWAITING_CONFIRMATION)
        session.commit()


# 【图终态统一映射】图内部如果因 Loop 提前失败或 Span 完整性错误写了 terminal_error_code，会在这里转成 Run failed；
# 正常走完图的（无论是 answered 还是 insufficient_evidence 拒答）都走 _finish_graph_completed。
def _finish_graph_outcome(
    run_id: str,
    state: dict[str, Any],
    emitter: EventEmitter,
    settings: Settings,
    scope: BookScope,
    *,
    support_audit: list[dict[str, str]] | None = None,
) -> None:
    """图终态落库：final_payload/消息/事件与直接 Loop 的 `_finish_run` 保持语义一致。"""
    loop_outcome = state.get("loop_outcome") or None
    if loop_outcome:
        result = AgentLoopResult(
            status=loop_outcome.get("status") or "failed",
            message=state.get("agent_draft") if loop_outcome.get("status") == "draft" else None,
            error_code=loop_outcome.get("error_code"),
            error_details=dict(loop_outcome.get("error_details") or {}),
            evidence_span_ids=list(loop_outcome.get("evidence_span_ids") or []),
            steps=int(loop_outcome.get("steps") or 0),
            usage=dict(loop_outcome.get("usage") or {}),
            exhausted_strategies=list(loop_outcome.get("exhausted_strategies") or []),
        )
        _finish_run(run_id, result, emitter, settings, scope)
        return
    if state.get("terminal_error_code"):
        result = AgentLoopResult(
            status="failed",
            error_code=str(state["terminal_error_code"]),
            evidence_span_ids=list(state.get("evidence") or []),
            steps=int(state.get("loop_steps") or 0),
            usage=dict(state.get("loop_usage") or {}),
            exhausted_strategies=list(state.get("exhausted_strategies") or []),
        )
        _finish_run(run_id, result, emitter, settings, scope)
        return
    _finish_graph_completed(
        run_id, state, emitter, settings, scope, support_audit=support_audit
    )


def _finish_graph_completed(
    run_id: str,
    state: dict[str, Any],
    emitter: EventEmitter,
    settings: Settings,
    scope: BookScope,
    *,
    support_audit: list[dict[str, str]] | None = None,
) -> None:
    final_payload = dict(state.get("final_payload") or {})
    if support_audit:
        final_payload["support_audit"] = list(support_audit)
    answer_text = str(state.get("answer_text") or "")
    evidence_ids = list(state.get("evidence") or [])
    citations_evidence = list(state.get("citations_evidence") or [])
    validated_answer = bool(state.get("validated_answer"))
    with get_session_factory()() as session:
        run = study_repo.get_run(session, run_id)
        if run is None or run.status != RunStatus.RUNNING.value:
            return
        session_id = run.session_id
        anchor_dict = (run.request_json or {}).get("anchor")
        if evidence_ids:
            _safe_emit(
                emitter,
                "evidence.collected",
                {"span_ids": evidence_ids, "count": len(evidence_ids)},
            )
        if validated_answer and final_payload:
            _safe_emit(
                emitter,
                "run.completed",
                {
                    "status": RunStatus.COMPLETED.value,
                    "answer_status": final_payload.get("status"),
                    "validated": True,
                },
            )
        else:
            _safe_emit(
                emitter,
                "run.completed",
                {"status": RunStatus.COMPLETED.value, "validated": False},
            )
        if validated_answer:
            content = _validated_message_content(
                answer=_answer_from_state(state),
                final_payload=final_payload,
                evidence_span_ids=evidence_ids,
                steps=int(state.get("loop_steps") or 0),
                usage=dict(state.get("loop_usage") or {}),
                **({"resumed_decision": final_payload.get("resumed_decision")} if final_payload.get("resumed_decision") else {}),
            )
        else:
            content = {
                "text": answer_text,
                "validated": False,
                "draft": True,
                "answer_status": final_payload.get("status"),
                "evidence_span_ids": evidence_ids,
                "claim_count": len(final_payload.get("answer_blocks") or []),
                "steps": int(state.get("loop_steps") or 0),
                "usage": dict(state.get("loop_usage") or {}),
                **({"resumed_decision": final_payload.get("resumed_decision")} if final_payload.get("resumed_decision") else {}),
            }
        if final_payload.get("discussion_mode"):
            citations_evidence = []
        study_repo.append_message(
            session,
            session_id=session_id,
            run_id=run_id,
            role="assistant",
            content=content,
            anchor=anchor_dict,
            citations=citations_evidence,
            origin="assistant",
        )
        study_repo.transition_run(
            session,
            run,
            RunStatus.COMPLETED,
            final_payload=final_payload or None,
        )
        session.commit()



def _validated_message_content(
    *,
    answer: Any,
    final_payload: dict[str, Any],
    evidence_span_ids: list[str],
    steps: int = 0,
    usage: dict[str, Any] | None = None,
    **extra: Any,
) -> dict[str, Any]:
    """校验通过的回答消息 content_json（8.7 v1.12）：含 answer_blocks 与讨论标记。"""
    discussion_mode = bool(final_payload.get("discussion_mode"))
    disclaimer = None
    general = getattr(answer, "general_discussion", None)
    if general is not None:
        disclaimer = getattr(general, "disclaimer", None)
    content: dict[str, Any] = {
        "text": _draft_message_text(answer),
        "validated": True,
        "draft": False,
        "answer_status": final_payload.get("status"),
        "evidence_span_ids": list(evidence_span_ids),
        "claim_count": len(final_payload.get("answer_blocks") or []),
        "answer_blocks": list(final_payload.get("answer_blocks") or []),
        "teaching": final_payload.get("teaching"),
        "discussion_mode": discussion_mode,
        "disclaimer": disclaimer,
        "steps": steps,
        "usage": dict(usage or {}),
    }
    content.update(extra)
    return content


def _disclaimer_for_state(state: dict[str, Any]) -> str | None:
    answer = state.get("answer") or {}
    if isinstance(answer, dict):
        general = answer.get("general_discussion")
        if isinstance(general, dict):
            value = general.get("disclaimer")
            return str(value) if value else None
    return None


def _answer_from_state(state: dict[str, Any]) -> Any:
    """从图状态恢复 StudyAnswer；缺失时用空答案占位（仅用于消息文本提取）。"""
    from app.domain.enums import AnswerStatus
    from app.domain.models import StudyAnswer

    raw = state.get("answer")
    if isinstance(raw, dict):
        try:
            return StudyAnswer.model_validate(raw)
        except Exception:  # noqa: BLE001
            pass
    return StudyAnswer(status=AnswerStatus.INSUFFICIENT_EVIDENCE)


def _finish_run(
    run_id: str,
    result: AgentLoopResult,
    emitter: EventEmitter,
    settings: Settings,
    scope: BookScope,
    *,
    support_audit: list[dict[str, str]] | None = None,
) -> None:
    """终态落库：状态机、证据事件、消息与 final_payload（8.7 v1.8）。

    顺序：先只读阶段算好 citations/final_payload，再发事件（独立连接写 `agent_events`），
    最后在单个写事务里写消息与状态并 commit——写事务期间不跨连接写事件，避免 SQLite 写锁互等。

    M15（v1.14）：直接 Loop 中 `propose_memory_write` 写入的 pending 提案会让 Run 进入
    `awaiting_confirmation`（与图路径一致），由 resume 的 approve／reject／edit_approve 收尾。
    """
    pending_proposals = list(result.memory_proposal_ids or [])
    if pending_proposals and result.status in {"draft", "needs_user_input"}:
        _enter_awaiting_confirmation(
            run_id,
            proposal_id=pending_proposals[0],
            emitter=emitter,
            result=result,
            scope=scope,
            settings=settings,
        )
        return
    with get_session_factory()() as session:
        run = study_repo.get_run(session, run_id)
        if run is None or run.status != RunStatus.RUNNING.value:
            return
        session_id = run.session_id
        anchor_dict = (run.request_json or {}).get("anchor")
        anchor = ReadingAnchor.model_validate(anchor_dict) if anchor_dict else None
        mode = StudyMode((run.request_json or {}).get("mode") or StudyMode.LOCATE.value)
        client_context = dict((run.request_json or {}).get("client_context") or {})
        discussion_requested = bool(client_context.get("discussion_mode"))
        teaching_context = teaching_service.teaching_context_for_run(
            session,
            mode=mode,
            query=str((run.request_json or {}).get("query") or ""),
            anchor=anchor,
            scope=scope,
            session_id=run.session_id,
            client_context=client_context,
            run_id=run.id,
        )
        try:
            citations = _evidence_citations(session, result.evidence_span_ids, scope)
        except ServiceError:
            citations = []
        final_payload: dict[str, Any] | None = None
        validated: dict[str, Any] | None = None
        if result.status == "needs_user_input":
            code = result.error_code or "CONTEXT_REQUIRED"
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
            missing_authors = list(packet.missing_authors)
            warnings = [code]
            if code == "NO_EVIDENCE" and teaching_context.get("continuation_requested"):
                warnings = [code, "continuation_not_available"]
            teaching = _build_teaching_for_mode(
                mode,
                teaching_context=teaching_context,
                packets=[packet],
                discussion_mode=discussion_requested,
            )
            final_payload = {
                "run_id": run_id,
                "status": AnswerStatus.NEEDS_USER_INPUT.value,
                "answer_blocks": [],
                "evidence_groups": [g.model_dump(mode="json") for g in packet.groups],
                "citations": citations,
                "teaching": teaching,
                "discussion_mode": False,
                "missing_authors": missing_authors,
                "memory_proposals": [],
                "warnings": warnings,
                "error_code": code,
            }
            final_payload = _declare_missing_authors(final_payload, packet, mode)
        # 【直接 Loop 路径也会做一次校验】注意：直接 Loop 并非完全不校验！这里会调 _validate_draft_answer 做一次结构与证据检查。
        # 校验通过 -> 构建 final_payload、发 answer.ready 和 run.completed(validated=True)；
        # 校验失败 -> 发 answer.validation_failed 和 run.completed(validated=False)，保留模型草稿原文（draft=True），final_payload 留空。
        # 与图路径的关键区别：直接 Loop 没有 repair 修复重试和 refine 补检索循环，校验不过不会重试，也不会转成拒答。
        elif result.status == "draft":
            validated = _validate_draft_answer(
                session,
                run_id=run_id,
                result=result,
                scope=scope,
                anchor=anchor,
                mode=mode,
                discussion_requested=discussion_requested,
                teaching_context=teaching_context,
            )
            if validated["ok"]:
                final_payload = validated["final_payload"]
                if final_payload.get("discussion_mode"):
                    citations = []
                else:
                    citations = validated["citations_evidence"]
                if support_audit:
                    final_payload["support_audit"] = list(support_audit)
            else:
                final_payload = None
        # 【SQLite 防锁互等的关键操作】上面用 session 做了只读查询，SQLAlchemy 会持有一个读事务（共享锁）。
        # 如果带着读锁不释放就去用另一个独立连接写事件表（写锁），很容易互相等锁触发 database is locked。
        # 先 rollback() 释放只读事务，再用独立连接发事件，最后另开短事务写消息和终态并 commit。
        # 只读阶段结束：释放任何隐式读事务后再跨连接发事件
        session.rollback()

    if result.evidence_span_ids:
        _safe_emit(
            emitter,
            "evidence.collected",
            {"span_ids": list(result.evidence_span_ids), "count": len(result.evidence_span_ids)},
        )
    if result.status == "draft":
        if validated and validated["ok"]:
            _safe_emit(
                emitter,
                "answer.ready",
                {
                    "status": validated["final_payload"]["status"],
                    "answer_status": validated["final_payload"]["status"],
                    "validated": True,
                    "citation_count": len(validated["citations"]),
                },
            )
            _safe_emit(
                emitter,
                "run.completed",
                {
                    "status": RunStatus.COMPLETED.value,
                    "answer_status": validated["final_payload"]["status"],
                    "validated": True,
                },
            )
        else:
            errors = (validated or {}).get("errors") or []
            _safe_emit(
                emitter,
                "answer.validation_failed",
                {
                    "attempt": 0,
                    "errors": [str(error.get("code")) for error in errors],
                    "fixable": all(bool(error.get("fixable")) for error in errors) if errors else False,
                },
            )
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
            if validated and validated["ok"]:
                study_repo.append_message(
                    session,
                    session_id=session_id,
                    run_id=run_id,
                    role="assistant",
                    content=_validated_message_content(
                        answer=validated["answer"],
                        final_payload=validated["final_payload"],
                        evidence_span_ids=list(result.evidence_span_ids),
                        steps=result.steps,
                        usage=result.usage,
                    ),
                    anchor=anchor_dict,
                    citations=citations,
                    origin="assistant",
                )
            else:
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


def _enter_awaiting_confirmation(
    run_id: str,
    *,
    proposal_id: str,
    emitter: EventEmitter,
    result: AgentLoopResult,
    scope: BookScope,
    settings: Settings,  # noqa: ARG001
) -> None:
    """M15：直接 Loop 产生 pending 提案 → `awaiting_confirmation` + `memory.proposed`。

    提案行已由 `propose_memory_write` 工具写入（pending）；此处只推进 Run 状态、
    保存中断信息并发事件。resume 的 approve／edit_approve／reject 会收尾并写最终消息。
    """
    info = {
        "kind": "await_confirmation",
        "proposal_id": proposal_id,
        "prompt": "请确认是否保存该记忆提案。",
    }
    with get_session_factory()() as session:
        run = study_repo.get_run(session, run_id)
        if run is None or run.status != RunStatus.RUNNING.value:
            return
        proposal = study_repo.get_memory_proposal(session, proposal_id)
        memory_type = proposal.memory_type if proposal is not None else "open_question"
        if result.evidence_span_ids:
            _safe_emit(
                emitter,
                "evidence.collected",
                {"span_ids": list(result.evidence_span_ids), "count": len(result.evidence_span_ids)},
            )
        _safe_emit(
            emitter,
            "memory.proposed",
            {"proposal_id": proposal_id, "memory_type": memory_type, "status": "pending"},
        )
        _safe_emit(
            emitter,
            "run.awaiting_confirmation",
            {
                "kind": "await_confirmation",
                "proposal_id": proposal_id,
                "candidates": [],
                "missing": [],
            },
        )
        request = dict(run.request_json or {})
        request["_interrupt"] = info
        request["_pending_draft"] = {
            "text": str((result.message or {}).get("content") or "").strip(),
            "evidence_span_ids": list(result.evidence_span_ids),
            "steps": result.steps,
            "usage": dict(result.usage or {}),
        }
        run.request_json = request
        study_repo.transition_run(session, run, RunStatus.AWAITING_CONFIRMATION)
        session.commit()


def _validate_edit_approve_payload(
    session: Session,
    proposal_id: str | None,
    body: ResumeCreate,
) -> None:
    """M17：edit_approve 的 payload 校验前置到状态推进之前（图/直接 Loop 同一口径）。

    - `edited_payload` 必须是对象且校验后得到完整 payload（不做隐式字段合并——直接 Loop
      的 `approve_proposal` 本来就是整包替换，图路径改为同一口径）；
    - 提案不存在 → 404 `PROPOSAL_NOT_FOUND`；已非 pending → 422 `invalid_status`；
    - payload 形状不合法 → 422 `INVALID_ARGUMENTS`（`details.reason=invalid_payload`）。
    校验失败不改变 Run 状态、不发事件、不写记忆。
    """
    from app.domain.memory import validate_memory_payload
    from app.repository import memory as memory_repo

    if body.decision != "edit_approve":
        return
    if not proposal_id:
        raise ServiceError(
            "INVALID_ARGUMENTS",
            "确认型中断需要 proposal_id。",
            422,
            {"reason": "proposal_mismatch"},
        )
    proposal = memory_repo.get_proposal(session, proposal_id)
    if proposal is None:
        raise ServiceError(
            "PROPOSAL_NOT_FOUND", "记忆提案不存在。", 404, {"proposal_id": proposal_id}
        )
    if proposal.status != "pending":
        raise ServiceError(
            "INVALID_ARGUMENTS",
            "仅 pending 提案可以批准。",
            422,
            {"reason": "invalid_status", "status": proposal.status},
        )
    validate_memory_payload(proposal.memory_type, body.edited_payload)


def _finish_direct_confirmation(
    session: Session,
    run: StudyRun,
    body: ResumeCreate,
) -> None:
    """直接 Loop 的确认型 resume 收尾（M15）：approve／edit_approve／reject。"""
    run_id = run.id
    request = dict(run.request_json or {})
    draft = dict(request.get("_pending_draft") or {})
    request.pop("_interrupt", None)
    request.pop("_pending_draft", None)
    run.request_json = request
    proposal_id = body.proposal_id
    warnings: list[str] = []
    proposal_status = "rejected"
    memory_id: str | None = None
    if body.decision == "reject":
        warnings.append("用户拒绝了记忆提案。")
        if proposal_id:
            memory_service.reject_proposal(session, proposal_id)
    else:
        if not proposal_id:
            raise ServiceError(
                "INVALID_ARGUMENTS",
                "确认型中断需要 proposal_id。",
                422,
                {"reason": "proposal_mismatch"},
            )
        proposal, memory = memory_service.approve_proposal(
            session,
            proposal_id,
            edited_payload=body.edited_payload if body.decision == "edit_approve" else None,
        )
        proposal_status = "approved"
        memory_id = memory.id
    payload = {
        "run_id": run_id,
        "status": AnswerStatus.INSUFFICIENT_EVIDENCE.value
        if body.decision == "reject"
        else AnswerStatus.ANSWERED.value,
        "answer_blocks": [],
        "evidence_groups": [],
        "citations": [],
        "teaching": None,
        "discussion_mode": False,
        "missing_authors": [],
        "memory_proposals": [{"proposal_id": proposal_id, "status": proposal_status}],
        "warnings": warnings,
        "resumed_decision": body.decision,
        "proposal_id": proposal_id,
    }
    if memory_id:
        payload["memory_id"] = memory_id
    text = (
        "已拒绝记忆提案，本次 Run 结束。"
        if body.decision == "reject"
        else "已批准记忆提案，已写入正式记忆。"
    )
    study_repo.append_message(
        session,
        session_id=run.session_id,
        run_id=run_id,
        role="assistant",
        content={
            "text": text,
            "validated": False,
            "draft": False,
            "resumed_decision": body.decision,
            "memory_proposal_id": proposal_id,
            **({"draft_text": draft.get("text")} if draft.get("text") else {}),
        },
        anchor=request.get("anchor"),
        origin="assistant",
    )
    study_repo.transition_run(session, run, RunStatus.COMPLETED, final_payload=payload)
    session.commit()
    _safe_emit(
        _emitter_for(run_id),
        "run.completed",
        {"status": RunStatus.COMPLETED.value, "resumed_decision": body.decision},
    )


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


# 【取消的三种状态分支】已经是终态 -> 幂等直接返回（重复点取消不报错）；
# running -> 在 manager 锁内只发取消信号（token），最终状态由正在干活的 worker 自己写，避免两个线程抢着改同一行；
# pending / awaiting_confirmation -> 还没跑或在等人审批，直接在事务里改成 cancelled 提交，然后再发事件。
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


# 【断点恢复入口】只允许从 awaiting_confirmation 状态恢复（终态重复 resume 做幂等返回，防止重复提交重复执行）。
# 先按 kind 严格校验用户选择（approve/edit_approve/reject 或 select + 合法 selected_choice），
# edit_approve 的内容在推进状态前就先校验好，避免状态已变成 running 才发现参数非法把 Run 卡死。
# 提交 running 后再发 run.resumed 事件；图开启时把用户决定交给 LangGraph Command(resume=...) 从断点重放节点。
def resume_run(
    session: Session,
    run_id: str,
    body: ResumeCreate,
    *,
    manager: Any | None = None,
) -> StudyRun:
    """显式 resume（spec 11.7，M12 替换 M11 占位）。

    - 非 awaiting_confirmation：已终态且已恢复过 → 幂等返回；否则 422；
    - 校验 proposal_id / decision / selected_choice / edited_payload；
    - 写 RUNNING → 发 run.resumed → 排队恢复图执行（同一 thread_id=run_id）。
    """
    run = study_repo.get_run(session, run_id)
    if run is None:
        raise ServiceError("RUN_NOT_FOUND", "学习 Run 不存在。", 404, {"run_id": run_id})
    if run.status != RunStatus.AWAITING_CONFIRMATION.value:
        if (
            run.status in study_repo.TERMINAL_STATUSES
            and run.final_payload
            and run.final_payload.get("resumed_decision")
        ):
            return run  # 重复 resume：幂等返回当前状态，不重复发事件
        raise ServiceError(
            "INVALID_ARGUMENTS",
            "仅 awaiting_confirmation 的 Run 可以 resume。",
            422,
            {"run_id": run_id, "status": run.status},
        )
    request = run.request_json or {}
    info = request.get("_interrupt")
    graph_enabled = bool(
        getattr(
            manager.settings if manager is not None else get_settings(),
            "study_graph_enabled",
            False,
        )
    )
    if not isinstance(info, dict):
        # M11 占位构造的 awaiting_confirmation（无 interrupt 信息）：
        # 图关闭时保持旧语义（仅 reject 立即完成）；图开启时缺少 checkpoint 无法恢复。
        if body.decision == "reject" and not graph_enabled:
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
            _finish_legacy_reject(session, run, body)
            return run
        if graph_enabled:
            raise ServiceError(
                "INVALID_ARGUMENTS",
                "Run 缺少中断信息，无法恢复。",
                422,
                {"reason": "checkpoint_missing", "run_id": run_id},
            )
        raise ServiceError(
            "INVALID_ARGUMENTS",
            "审批恢复需要 LangGraph（M12）接入后才可用；当前只支持 reject。",
            422,
            {"reason": "graph_not_available", "decision": body.decision},
        )
    if graph_enabled:
        settings_for_check = manager.settings if manager is not None else get_settings()
        if not settings_for_check.resolved_checkpoint_path.exists():
            raise ServiceError(
                "INVALID_ARGUMENTS",
                "checkpoint 已缺失，无法恢复该 Run。",
                422,
                {"reason": "checkpoint_missing", "run_id": run_id},
            )
    kind = str(info.get("kind") or "ask_user")
    proposal_id = info.get("proposal_id")
    if kind == "await_confirmation":
        if body.proposal_id is not None and body.proposal_id != proposal_id:
            raise ServiceError(
                "INVALID_ARGUMENTS",
                "proposal_id 与当前中断不一致。",
                422,
                {"reason": "proposal_mismatch", "proposal_id": body.proposal_id},
            )
        if body.decision not in {"approve", "edit_approve", "reject"}:
            raise ServiceError(
                "INVALID_ARGUMENTS",
                "确认型中断只接受 approve／edit_approve／reject。",
                422,
                {"reason": "invalid_decision", "decision": body.decision},
            )
        if body.decision == "edit_approve" and not isinstance(body.edited_payload, dict):
            raise ServiceError(
                "INVALID_ARGUMENTS",
                "edit_approve 需要 edited_payload。",
                422,
                {"reason": "invalid_decision", "decision": body.decision},
            )
        # M17 修复（Gate C 一致性）：edit_approve 的 payload 校验必须在状态推进前完成，
        # 否则非法编辑会让 Run 卡在 running（直接 Loop）或被图路径静默接受（extra 字段）。
        _validate_edit_approve_payload(session, str(proposal_id) if proposal_id else None, body)
        resume_value: Any = {
            "decision": body.decision,
            "edited_payload": body.edited_payload,
        }
    else:
        if body.decision != "select" or not body.selected_choice:
            raise ServiceError(
                "INVALID_ARGUMENTS",
                "澄清型中断只接受 select，且必须给出 selected_choice。",
                422,
                {"reason": "invalid_decision", "decision": body.decision},
            )
        candidates = info.get("candidates") or []
        valid = {
            str(value)
            for item in candidates
            for value in (item.get("block_id"), item.get("document_id"), item.get("author_key"))
            if value
        }
        if body.selected_choice not in valid:
            raise ServiceError(
                "INVALID_ARGUMENTS",
                "selected_choice 不在候选列表中。",
                422,
                {"reason": "invalid_decision", "selected_choice": body.selected_choice},
            )
        resume_value = {"decision": "select", "selected_choice": body.selected_choice}

    # 事务顺序：先写 RUNNING 并提交，再发 run.resumed（不跨连接写事件）。
    request = dict(request)
    request.pop("_interrupt", None)
    run.request_json = request
    study_repo.transition_run(session, run, RunStatus.RUNNING)
    session.commit()
    _safe_emit(
        _emitter_for(run_id),
        "run.resumed",
        {
            "resumed_from": RunStatus.AWAITING_CONFIRMATION.value,
            "decision": body.decision,
            "proposal_id": body.proposal_id if body.proposal_id is not None else proposal_id,
        },
    )
    if graph_enabled and manager is not None:
        manager.submit_resume(run_id, resume_value)
        return run
    if kind == "await_confirmation" and body.decision in {"approve", "edit_approve", "reject"}:
        # M15：直接 Loop 的确认型 resume（提案由 propose_memory_write 写入）。
        _finish_direct_confirmation(session, run, body)
        return run
    if body.decision == "reject":
        # 图开关关闭：reject 直接完成（兼容 M11/M12 占位语义）。
        _finish_legacy_reject(session, run, body)
        return run
    raise ServiceError(
        "INVALID_ARGUMENTS",
        "审批恢复需要 LangGraph（M12）接入后才可用。",
        422,
        {"reason": "graph_not_available", "decision": body.decision},
    )


def _finish_legacy_reject(session: Session, run: StudyRun, body: ResumeCreate) -> None:
    run_id = run.id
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
    study_repo.transition_run(session, run, RunStatus.COMPLETED, final_payload=payload)
    session.commit()
    _safe_emit(_emitter_for(run_id), "run.completed", {"status": RunStatus.COMPLETED.value})


async def resume_graph_run(
    run_id: str,
    *,
    resume_value: Any,
    settings: Settings,
    gateway: Any,
    token: CancellationToken,
) -> None:
    """恢复图执行（M12）：从 checkpoints.db 的 thread_id=run_id 继续。"""
    from app.agent import study_graph

    with get_session_factory()() as session:
        run = study_repo.get_run(session, run_id)
        if run is None:
            return
        session_id = run.session_id
        scope = BookScope.model_validate((run.request_json or {}).get("scope") or {})
    emitter = EventEmitter(
        run_id,
        SqliteEventStore(get_session_factory()),
        mirror=JsonlEventMirror(settings),
    )
    runtime = study_graph.build_runtime(
        settings=settings,
        gateway=gateway,
        emitter=emitter,
        run_id=run_id,
        session_id=session_id,
        cancel_token=token,
    )
    checkpoint_path = settings.resolved_checkpoint_path
    if not checkpoint_path.exists():
        _fail_resume_checkpoint_missing(run_id, emitter)
        return
    try:
        outcome = await study_graph.run_graph(runtime, resume_value=resume_value)
    except Exception:  # noqa: BLE001
        logger.exception("StudyGraph 恢复失败", extra={"run_id": run_id})
        result = AgentLoopResult(status="failed", error_code="INTERNAL_ERROR", steps=0)
        _finish_run(run_id, result, emitter, settings, scope)
        return
    if outcome.interrupted:
        _mark_awaiting_confirmation(run_id, outcome.interrupt or {})
        return
    support_audit = None
    if getattr(settings, "support_judge_enabled", False) and gateway is not None:
        support_audit = await _support_audit_for_state(
            outcome.state, gateway=gateway, scope=scope
        )
    _finish_graph_outcome(
        run_id, outcome.state, emitter, settings, scope, support_audit=support_audit
    )


def _fail_resume_checkpoint_missing(run_id: str, emitter: EventEmitter) -> None:
    with get_session_factory()() as session:
        run = study_repo.get_run(session, run_id)
        if run is None or run.status != RunStatus.RUNNING.value:
            return
        result = AgentLoopResult(status="failed", error_code="INTERNAL_ERROR", steps=0)
    _finish_run(run_id, result, emitter, get_settings(), BookScope())


# 【拒答后转一般性讨论】只有原 Run 已 completed 且答案是 insufficient_evidence / needs_user_input 时才允许发起。
# 注意它新建一个 discussion_mode=true 的全新 Run，绝不篡改原 Run 的记录——原问题的证据边界保持干净可追溯。
def general_discussion_run(
    session: Session,
    run_id: str,
    *,
    manager: RunManager,
    settings: Settings | None = None,
) -> StudyRun:
    """用户显式选择「转为一般性讨论」（spec 8.6、14.5，v1.12/M13b）。

    仅对已完成且 `insufficient_evidence`／`needs_user_input` 的 Run 可用；在同一会话
    创建新 Run（`client_context.discussion_mode=true`），原 Run 不被改写。
    """
    settings = settings or manager.settings
    run = study_repo.get_run(session, run_id)
    if run is None:
        raise ServiceError("RUN_NOT_FOUND", "学习 Run 不存在。", 404, {"run_id": run_id})
    if not manager.available():
        raise ServiceError(
            "PROVIDER_UNAVAILABLE", "模型尚未配置，无法发起一般性讨论。", 409
        )
    payload = run.final_payload or {}
    status = payload.get("status")
    if (
        run.status != RunStatus.COMPLETED.value
        or not isinstance(payload, dict)
        or status not in {
            AnswerStatus.INSUFFICIENT_EVIDENCE.value,
            AnswerStatus.NEEDS_USER_INPUT.value,
        }
    ):
        raise ServiceError(
            "INVALID_ARGUMENTS",
            "仅无证据拒答的已完成 Run 可以转为一般性讨论。",
            422,
            {"reason": "discussion_not_applicable", "run_id": run_id, "status": run.status},
        )
    study_session = study_repo.get_session(session, run.session_id)
    if study_session is None:
        raise ServiceError(
            "SESSION_NOT_FOUND", "学习会话不存在。", 404, {"session_id": run.session_id}
        )
    request = dict(run.request_json or {})
    mode_value = str(request.get("mode") or StudyMode.LOCATE.value)
    mode = StudyMode(mode_value)
    if mode not in SUPPORTED_MODES:
        raise ServiceError(
            "INVALID_ARGUMENTS",
            f"模式 {mode.value} 尚未接入。",
            422,
            {"mode": mode.value, "reason": "mode_not_available"},
        )
    client_context = dict(request.get("client_context") or {})
    client_context["discussion_mode"] = True
    client_context["discussion_source_run_id"] = run_id
    new_request = {
        "query": str(request.get("query") or ""),
        "mode": mode.value,
        "anchor": request.get("anchor"),
        "scope": request.get("scope") or {},
        "client_context": client_context,
    }
    new_run = study_repo.create_run(
        session,
        session_id=study_session.id,
        model_name=settings.model_name or "fake",
        prompt_version=_prompt_version(mode),
        request_json=new_request,
    )
    study_repo.append_message(
        session,
        session_id=study_session.id,
        run_id=new_run.id,
        role="user",
        content={"text": new_request["query"], "discussion_mode": True},
        anchor=request.get("anchor"),
        origin="user",
    )
    session.commit()
    manager.submit(new_run.id)
    return new_run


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
    "SUPPORTED_MODES",
    "cancel_run",
    "create_or_get_session",
    "events_url_for",
    "execute_run",
    "fail_run_unexpected",
    "general_discussion_run",
    "resume_run",
    "serialize_message",
    "serialize_run",
    "serialize_session",
    "submit_run",
    "trace_for_run",
]
