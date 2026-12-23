"""M18 三组评测 Runner（DEVELOPMENT_SPEC 17.5、17.8.3，v1.17）。

- Baseline A `direct_llm`：问题 + 孤立选段，无工具；
- Baseline B `naive_rag`：固定 Block 序列（无检索、无邻段扩展）直接拼接上下文；
- System C `full_system`：走现有 Study 服务全流程（真实工具、证据门禁、最终校验、引文渲染）。

三者共享 `RunOutcome`（`evals.metrics`），由 `run_eval.py` 统一计分。
离线测试与 `framework_only` 自检使用 `FakeModelGateway`；真实评测使用配置的
`MODEL_PROVIDER`（由 `run_eval.py` 注入）。
"""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass, field
from typing import Any

from app.config import Settings, get_settings
from app.domain.models import BookScope, ReadingAnchor
from app.harness.model_gateway import GatewayError, ModelGateway
from evals.metrics import RunOutcome
from evals.schema import GoldenCase


@dataclass
class CaseRunContext:
    """Runner 执行一个 Case 所需的确定性夹具上下文（已导入的数据库与 ID 映射）。"""

    # fixture_book -> document id / 首段 block id / 首个 section id
    document_id_by_book: dict[str, str]
    first_block_id_by_book: dict[str, str]
    first_section_id_by_book: dict[str, str]
    # fixture_book -> {block_id: text}
    block_text_by_book: dict[str, dict[str, str]]
    # block_id -> section_id；span_id -> exact_text
    block_section_by_id: dict[str, str]
    span_text_by_span: dict[str, str] = field(default_factory=dict)
    work_id_by_book: dict[str, str] = field(default_factory=dict)
    edition_id_by_book: dict[str, str] = field(default_factory=dict)
    # citation_validity 用的 Fixture 作品名与 edition_label（来自真实解析/落库）
    fixture_titles: dict[str, str] = field(default_factory=dict)
    fixture_edition_labels: dict[str, str] = field(default_factory=dict)


@dataclass
class RunnerConfig:
    """一次评测运行的模型/Embedding 配置快照（写进报告，不含密钥）。"""

    model_provider: str = ""
    model_name: str = ""
    embedding_provider: str = ""
    embedding_model: str = ""
    model_mode: str = "configured"  # fake | configured


@dataclass
class ScriptedGateway:
    """离线脚本化网关：不访问网络；输出可重复，仅用于评测框架自检（framework_only）。

    不产生任何 `span_id`，避免把脚本结果误认为真实模型效果。
    """

    case_id: str
    query: str
    provider: str = "fake"
    model: str = "scripted"
    calls: int = 0

    async def complete(self, request: Any) -> Any:  # noqa: ANN401
        from app.domain.harness import ModelResponse

        self.calls += 1
        content = f"[framework_only] {self.case_id}: {self.query}"
        return ModelResponse(
            assistant_message={"role": "assistant", "content": content},
            finish_reason="stop",
            usage={},
        )


def _scripted_for(case: GoldenCase) -> ScriptedGateway:
    return ScriptedGateway(case_id=case.id, query=case.query)


def _excerpt_for(case: GoldenCase, ctx: CaseRunContext) -> str:
    """孤立选段：Case 的 anchor Block 文本；无 anchor 用该书首段（不读取期望 Span）。"""
    book = case.fixture_book
    block_id = case.anchor.block_id if case.anchor is not None else ctx.first_block_id_by_book.get(book)
    if block_id is None:
        return ""
    return (ctx.block_text_by_book.get(book) or {}).get(block_id, "")


async def _ask_simple(
    gateway: Any,
    *,
    question: str,
    excerpt: str,
    system: str,
) -> tuple[str, float, dict[str, Any], int]:
    """最简单的单轮生成：问题 + 一段文本，不使用工具。"""
    from app.domain.harness import ModelRequest

    messages: list[dict[str, Any]] = [
        {"role": "system", "content": system},
        {"role": "user", "content": f"原文片段:\n{excerpt}\n\n问题:\n{question}"},
    ]
    started = time.monotonic()
    response = await gateway.complete(ModelRequest(messages=messages))
    latency = (time.monotonic() - started) * 1000
    text = str(response.assistant_message.get("content") or "")
    usage = dict(response.usage or {})
    return text, latency, usage, 1


# ---------------------------------------------------------------------------
# Baseline A：Direct LLM
# ---------------------------------------------------------------------------


async def run_direct_llm(
    case: GoldenCase,
    ctx: CaseRunContext,
    gateway: ModelGateway,
    *,
    framework_only: bool = False,
) -> RunOutcome:
    """Baseline A：不给工具、不做检索，只给问题与孤立选段。"""
    outcome = RunOutcome(runner="direct_llm", case_id=case.id)
    client: Any = _scripted_for(case) if framework_only else gateway
    try:
        text, latency, usage, calls = await _ask_simple(
            client,
            question=case.query,
            excerpt=_excerpt_for(case, ctx),
            system="你是哲学学习助手。请直接回答问题，不要编造原文。",
        )
    except GatewayError as exc:
        outcome.status = "error"
        outcome.error = f"{exc.code}: {exc.message}"
        return outcome
    outcome.status = "framework_only" if framework_only else "ok"
    outcome.answer_status = "answered" if text else "insufficient_evidence"
    outcome.text = text
    outcome.model_calls = calls
    outcome.latency_ms = latency
    outcome.usage = usage
    return outcome


# ---------------------------------------------------------------------------
# Baseline B：Naive RAG
# ---------------------------------------------------------------------------


def _naive_context(case: GoldenCase, ctx: CaseRunContext) -> tuple[str, list[str]]:
    """目标书库全部 Block 按阅读顺序拼接（固定大小截断，不检索、不按语义切分）。"""
    books = (
        list(case.scope.fixture_books)
        if case.scope is not None and case.scope.fixture_books
        else [case.fixture_book]
    )
    texts: list[str] = []
    block_ids: list[str] = []
    for book in books:
        for block_id, text in (ctx.block_text_by_book.get(book) or {}).items():
            if text:
                texts.append(text)
                block_ids.append(block_id)
    return "\n\n".join(texts)[:6000], block_ids


async def run_naive_rag(
    case: GoldenCase,
    ctx: CaseRunContext,
    gateway: ModelGateway,
    *,
    framework_only: bool = False,
) -> RunOutcome:
    """Baseline B：固定 Block 上下文 + 直接生成；不产生 Span 引文。"""
    outcome = RunOutcome(runner="naive_rag", case_id=case.id)
    client: Any = _scripted_for(case) if framework_only else gateway
    context, block_ids = _naive_context(case, ctx)
    outcome.retrieved_block_ids = list(block_ids)
    try:
        text, latency, usage, calls = await _ask_simple(
            client,
            question=case.query,
            excerpt=context,
            system="你是哲学学习助手。请根据给出的原文片段回答问题。",
        )
    except GatewayError as exc:
        outcome.status = "error"
        outcome.error = f"{exc.code}: {exc.message}"
        return outcome
    outcome.status = "framework_only" if framework_only else "ok"
    outcome.answer_status = "answered" if text else "insufficient_evidence"
    outcome.text = text
    outcome.model_calls = calls
    outcome.latency_ms = latency
    outcome.usage = usage
    return outcome


# ---------------------------------------------------------------------------
# System C：Full System（现有 Study 服务）
# ---------------------------------------------------------------------------


def _prepare_memory(case: GoldenCase, ctx: CaseRunContext, scope_dict: dict[str, Any]) -> None:
    """按 `memory_setup` 在评测库中准备记忆状态（临时库；不触碰用户数据）。"""
    from app.repository import db as repo_db
    from app.repository.models import Memory, MemoryProposal

    book = case.fixture_book
    work_id = ctx.work_id_by_book[book]
    payload = {
        "concept_name": "洞穴寓言",
        "work_id": work_id,
        "ai_summary": "洞穴寓言区分可见世界与理念世界。",
        "learner_paraphrase": "囚徒只见影子。",
    }
    with repo_db.get_session_factory()() as session:
        if case.memory_setup == "pending":
            session.add(
                MemoryProposal(
                    id=f"eval_prop_{case.id}",
                    memory_type="concept_card",
                    payload=payload,
                    evidence=[],
                    status="pending",
                    scope_work_id=work_id,
                    scope_document_id=ctx.document_id_by_book[book],
                )
            )
        elif case.memory_setup == "rejected":
            session.add(
                MemoryProposal(
                    id=f"eval_prop_{case.id}",
                    memory_type="concept_card",
                    payload=payload,
                    evidence=[],
                    status="rejected",
                    scope_work_id=work_id,
                    scope_document_id=ctx.document_id_by_book[book],
                )
            )
        else:
            status = "active" if case.memory_setup in {"approved", "promoted_note"} else "revoked"
            session.add(
                Memory(
                    id=f"eval_mem_{case.id}",
                    memory_type="concept_card",
                    status=status,
                    payload=payload,
                    evidence=[],
                    scope_work_id=work_id,
                    scope_document_id=ctx.document_id_by_book[book],
                )
            )
        session.commit()


async def _wait_terminal(run_id: str, *, timeout: float = 120.0) -> dict[str, Any]:
    from app.repository import study as study_repo
    from app.repository.db import get_session_factory

    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        with get_session_factory()() as session:
            run = study_repo.get_run(session, run_id)
            if run is not None and run.status in study_repo.TERMINAL_STATUSES:
                return {"status": run.status, "role": run.error_code}
        await asyncio.sleep(0.02)
    return {"status": "timeout", "role": "TIMEOUT"}


async def run_full_system(
    case: GoldenCase,
    ctx: CaseRunContext,
    gateway: ModelGateway,
    *,
    settings: Settings | None = None,
    framework_only: bool = False,
) -> RunOutcome:
    """System C：经现有 Study 服务创建会话/Run 并等待终态。

    评测不修改生产代码：使用临时 `RunManager`（单 worker 线程池）注入评测网关。
    真实模型（configured）下 `framework_only=False`；离线自检时为 True。
    """
    from app.domain.study import RunCreate, SessionCreate
    from app.harness.run_manager import RunManager
    from app.repository import study as study_repo
    from app.repository.db import get_session_factory
    from app.services import study as study_service

    settings = settings or get_settings()
    outcome = RunOutcome(runner="full_system", case_id=case.id)
    book = case.fixture_book
    document_id = ctx.document_id_by_book[book]
    anchor: ReadingAnchor | None = None
    if case.mode != "compare":
        block_id = case.anchor.block_id if case.anchor is not None else ctx.first_block_id_by_book[book]
        if block_id not in ctx.block_text_by_book.get(book, {}):
            outcome.status = "error"
            outcome.error = f"anchor block missing: {block_id}"
            return outcome
        anchor = ReadingAnchor(
            work_id=ctx.work_id_by_book[book],
            edition_id=ctx.edition_id_by_book[book],
            document_id=document_id,
            section_id=ctx.block_section_by_id.get(block_id, ""),
            block_id=block_id,
        )

    scope_dict: dict[str, Any] = {"document_ids": [document_id] if anchor is not None else []}
    if case.scope is not None:
        if case.scope.fixture_books:
            scope_dict["document_ids"] = [
                ctx.document_id_by_book[b] for b in case.scope.fixture_books
            ]
        if case.scope.author_keys:
            scope_dict["author_keys"] = list(case.scope.author_keys)
        if case.scope.section_id:
            scope_dict["section_id"] = case.scope.section_id
    if case.mode == "compare":
        scope_dict["author_keys"] = list(case.scope.author_keys) if case.scope else []
    client_context: dict[str, Any] = {}
    if case.discussion_mode:
        client_context["discussion_mode"] = True
    if case.category == "memory" and case.memory_setup is not None:
        _prepare_memory(case, ctx, scope_dict)

    client_gateway: Any = _scripted_for(case) if framework_only else gateway
    manager = RunManager(settings, gateway_factory=lambda: client_gateway)
    created = None
    try:
        with get_session_factory()() as session:
            created = study_service.create_or_get_session(
                session,
                SessionCreate(
                    anchor=anchor,
                    scope=BookScope.model_validate(scope_dict),
                    mode=case.mode,
                ),
            )
            session.commit()
            created_id = created.id
            run = study_service.submit_run(
                session,
                RunCreate(
                    session_id=created_id,
                    query=case.query,
                    mode=case.mode,
                    anchor=anchor,
                    scope=BookScope.model_validate(scope_dict),
                    client_context=client_context,
                ),
                manager=manager,
                settings=settings,
            )
            run_id = run.id
        terminal = await _wait_terminal(run_id)
    except Exception as exc:  # noqa: BLE001 - 评测层记录错误而不是崩溃
        outcome.status = "error"
        outcome.error = f"{type(exc).__name__}: {exc}"
        return outcome
    finally:
        manager.shutdown(wait=True)

    if created is None:
        outcome.status = "error"
        outcome.error = "session_not_created"
        return outcome

    with get_session_factory()() as session:
        row = study_repo.get_run(session, run_id)
        final_payload = dict((row.final_payload if row is not None else None) or {})
        messages = study_repo.messages_for_session(session, created_id)

    assistant = [m for m in messages if m.role == "assistant" and m.run_id == run_id]
    last = assistant[-1] if assistant else None
    content = dict(last.content_json or {}) if last is not None else {}

    outcome.answer_status = (
        final_payload.get("status")
        if final_payload
        else ("needs_user_input" if content.get("needs_user_input") else None)
    )
    outcome.text = str(content.get("text") or final_payload.get("text") or "")
    citations = list(final_payload.get("citations") or [])
    outcome.citations = citations
    outcome.cited_span_ids = [
        str(c.get("span_id")) for c in citations if c.get("span_id")
    ]
    blocks = list(final_payload.get("answer_blocks") or [])
    outcome.claim_types = [str(item.get("claim_type")) for item in blocks]
    outcome.claim_authors = [
        str(item.get("author_key")) for item in blocks if item.get("author_key")
    ]
    outcome.support_levels = [str(item.get("support")) for item in blocks]
    groups = list(final_payload.get("evidence_groups") or [])
    outcome.evidence_group_authors = [
        str(g.get("author_key")) for g in groups if g.get("author_key")
    ]
    outcome.group_coverages = {
        str(g.get("author_key")): str(g.get("coverage") or "")
        for g in groups
        if g.get("author_key")
    }
    outcome.missing_authors = list(final_payload.get("missing_authors") or [])
    outcome.discussion_mode = bool(final_payload.get("discussion_mode"))
    outcome.teaching = final_payload.get("teaching")
    outcome.tool_steps = int(content.get("steps") or 0)
    outcome.model_calls = int(content.get("steps") or 0)
    outcome.usage = dict(content.get("usage") or {})
    outcome.latency_ms = None  # Study 服务未暴露墙钟耗时；不编造
    outcome.status = "framework_only" if framework_only else "ok"
    if terminal.get("status") in {"failed", "timeout"}:
        outcome.status = "error"
        outcome.error = str(terminal.get("role") or "run_failed")
    return outcome


__all__ = [
    "CaseRunContext",
    "RunnerConfig",
    "ScriptedGateway",
    "run_direct_llm",
    "run_full_system",
    "run_naive_rag",
]
