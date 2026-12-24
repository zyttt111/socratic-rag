"""数据导出（DEVELOPMENT_SPEC 14.7、18.4，M15／M20）。

- 带 `schema_version`，便于未来迁移；
- 只导出元数据、概念、笔记与记忆；不导出原书文件、源文件路径与密钥；
- `ai_summary` 与 `learner_paraphrase` 分字段保留，AI 来源笔记与用户笔记用 `origin` 区分；
- 默认只含 active 记忆与 pending 提案摘要；`include_history=True` 时包含
  superseded／revoked 记忆与全部提案；
- `settings` 只含非敏感配置（M20，D123）：模型／Embedding provider 与模型名、检索上限；
- `format=markdown`（M20，D122）输出带 schema version 的分层 Markdown，与 JSON 同源。
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import get_settings
from app.domain.memory import MEMORY_ACTIVE
from app.repository import memory as memory_repo
from app.repository.models import Author, Edition, Note, Work

EXPORT_SCHEMA_VERSION = "1"
SUPPORTED_EXPORT_FORMATS = ("json", "markdown")

_MEMORY_TYPE_LABELS = {
    "concept_card": "概念卡",
    "learner_note": "学习笔记",
    "misconception": "误解纠正",
    "open_question": "未决问题",
    "teaching_preference": "教学偏好",
    "reading_position": "阅读位置",
}
_NOTE_TYPE_LABELS = {
    "excerpt": "摘录",
    "annotation": "批注",
    "question": "问题",
    "ai_summary": "AI 摘要",
}


def export_payload(session: Session, *, include_history: bool = False) -> dict[str, Any]:
    works = list(session.scalars(select(Work).order_by(Work.title, Work.id)))
    authors = list(session.scalars(select(Author).order_by(Author.canonical_name, Author.id)))
    editions = list(session.scalars(select(Edition).order_by(Edition.id)))
    notes = list(session.scalars(select(Note).order_by(Note.created_at, Note.id)))

    memories = memory_repo.list_memories(
        session, status=None if include_history else MEMORY_ACTIVE
    )
    proposals = memory_repo.list_proposals(
        session, status=None if include_history else "pending"
    )
    concepts = memory_repo.list_concepts(session)

    return {
        "schema_version": EXPORT_SCHEMA_VERSION,
        "exported_at": datetime.now(UTC).isoformat(),
        "settings": export_settings(),
        "works": [
            {
                "id": work.id,
                "title": work.title,
                "author": work.author,
                "author_id": work.author_id,
                "author_key": work.author_key,
                "language": work.language,
            }
            for work in works
        ],
        "authors": [
            {
                "id": author.id,
                "canonical_name": author.canonical_name,
                "aliases": author.aliases_json or [],
                "status": author.status,
            }
            for author in authors
        ],
        "editions": [
            {
                "id": edition.id,
                "work_id": edition.work_id,
                "translator": edition.translator,
                "publisher": edition.publisher,
                "pub_date": edition.pub_date,
                "language": edition.language,
                "citation_scheme": edition.citation_scheme,
            }
            for edition in editions
        ],
        "concepts": [
            {
                "id": concept.id,
                "work_id": concept.work_id,
                "canonical_name": concept.canonical_name,
                "aliases": concept.aliases or [],
                "status": concept.status,
            }
            for concept in concepts
        ],
        "notes": [_note_row(note) for note in notes],
        "memories": [_memory_row(memory) for memory in memories],
        "memory_proposals": [_proposal_row(proposal) for proposal in proposals],
    }


def export_settings() -> dict[str, Any]:
    """导出的非敏感设置（D123）：永不包含密钥、数据目录路径与 Calibre 路径。"""
    settings = get_settings()
    return {
        "model_provider": settings.model_provider or None,
        "model_name": settings.model_name or None,
        "embedding_provider": settings.embedding_provider or None,
        "embedding_model": settings.embedding_model or None,
        "embedding_dim": settings.embedding_dim,
        "retrieval_limit": settings.retrieval_limit,
        "retrieval_rrf_k": settings.retrieval_rrf_k,
    }


def render_markdown(payload: dict[str, Any], *, include_history: bool = False) -> str:
    """把 `export_payload` 的输出渲染成分层 Markdown（D122）。

    AI 摘要与用户复述、AI 来源笔记与用户笔记始终分层展示；只消费 payload 里的字段，
    不额外查询数据库，保证 JSON 与 Markdown 同源。
    """
    lines: list[str] = []
    lines.append("# philosophy-reader 数据导出")
    lines.append("")
    lines.append(f"- schema_version: {payload.get('schema_version')}")
    lines.append(f"- exported_at: {payload.get('exported_at')}")
    lines.append(f"- include_history: {'true' if include_history else 'false'}")
    lines.append("")
    lines.append("> 本导出不包含原书文件、源文件路径与密钥。")
    lines.append("")

    _render_works(lines, payload)
    _render_concepts(lines, payload)
    _render_memories(lines, payload)
    _render_notes(lines, payload)
    if include_history:
        _render_proposals(lines, payload)
    _render_settings(lines, payload)
    return "\n".join(lines).rstrip() + "\n"


def _render_works(lines: list[str], payload: dict[str, Any]) -> None:
    works = payload.get("works") or []
    editions = payload.get("editions") or []
    lines.append("## 作品")
    lines.append("")
    if not works:
        lines.append("_暂无作品。_")
        lines.append("")
        return
    editions_by_work: dict[str, list[dict[str, Any]]] = {}
    for edition in editions:
        editions_by_work.setdefault(str(edition.get("work_id")), []).append(edition)
    for work in works:
        title = work.get("title") or "（未命名作品）"
        author = work.get("author") or "未知作者"
        lines.append(f"### {title}")
        lines.append("")
        lines.append(f"- 作者：{author}")
        if work.get("language"):
            lines.append(f"- 语言：{work['language']}")
        lines.append(f"- work_id：{work.get('id')}")
        for edition in editions_by_work.get(str(work.get("id")), []):
            translator = edition.get("translator")
            label = f"版本 {edition.get('id')}"
            if translator:
                label += f"（译者：{translator}）"
            lines.append(f"- {label}")
        lines.append("")


def _render_concepts(lines: list[str], payload: dict[str, Any]) -> None:
    concepts = payload.get("concepts") or []
    lines.append("## 概念")
    lines.append("")
    if not concepts:
        lines.append("_暂无概念。_")
        lines.append("")
        return
    for concept in concepts:
        lines.append(f"### {concept.get('canonical_name')}")
        lines.append("")
        aliases = concept.get("aliases") or []
        if aliases:
            lines.append(f"- 别名：{'、'.join(str(alias) for alias in aliases)}")
        lines.append(f"- 状态：{concept.get('status')}")
        lines.append(f"- work_id：{concept.get('work_id')}")
        lines.append("")


def _render_memories(lines: list[str], payload: dict[str, Any]) -> None:
    memories = payload.get("memories") or []
    lines.append("## 记忆")
    lines.append("")
    if not memories:
        lines.append("_暂无记忆。_")
        lines.append("")
        return
    for memory in memories:
        memory_type = str(memory.get("memory_type") or "")
        label = _MEMORY_TYPE_LABELS.get(memory_type, memory_type)
        lines.append(f"### [{label}] {memory.get('id')}")
        lines.append("")
        lines.append(f"- 状态：{memory.get('status')}")
        if memory.get("scope_work_id"):
            lines.append(f"- 作用域作品：{memory['scope_work_id']}")
        if memory.get("scope_document_id"):
            lines.append(f"- 作用域文档：{memory['scope_document_id']}")
        if memory.get("source_note_id"):
            lines.append(f"- 来源笔记：{memory['source_note_id']}")
        lines.append("")
        if memory_type == "concept_card":
            _render_concept_card(lines, memory)
        else:
            _render_payload_fields(lines, memory.get("payload") or {})
        lines.append("")


def _render_concept_card(lines: list[str], memory: dict[str, Any]) -> None:
    payload = memory.get("payload") or {}
    lines.append("**概念卡**")
    lines.append("")
    lines.append(f"- 概念名：{payload.get('concept_name', '')}")
    if payload.get("aliases"):
        lines.append(f"- 别名：{'、'.join(str(a) for a in payload['aliases'])}")
    if payload.get("original_terms"):
        lines.append(f"- 原词：{'、'.join(str(t) for t in payload['original_terms'])}")
    if payload.get("definition_span_ids"):
        lines.append(f"- 定义证据：{'、'.join(str(s) for s in payload['definition_span_ids'])}")
    lines.append(f"- 确认状态：{payload.get('verification_status', 'draft')}")
    lines.append("")
    lines.append("**AI 摘要**")
    lines.append("")
    lines.append(str(payload.get("ai_summary") or "—"))
    lines.append("")
    lines.append("**我的复述**")
    lines.append("")
    lines.append(str(payload.get("learner_paraphrase") or "—"))
    lines.append("")
    questions = payload.get("open_questions") or []
    if questions:
        lines.append("**未决问题**")
        lines.append("")
        for question in questions:
            lines.append(f"- {question}")
        lines.append("")


def _render_payload_fields(lines: list[str], payload: dict[str, Any]) -> None:
    if not payload:
        lines.append("_无内容。_")
        return
    for key, value in payload.items():
        if isinstance(value, list):
            rendered = "、".join(str(item) for item in value)
        elif isinstance(value, bool):
            rendered = "true" if value else "false"
        elif value is None:
            rendered = "—"
        else:
            rendered = str(value)
        lines.append(f"- {key}：{rendered}")


def _render_notes(lines: list[str], payload: dict[str, Any]) -> None:
    notes = payload.get("notes") or []
    lines.append("## 笔记")
    lines.append("")
    if not notes:
        lines.append("_暂无笔记。_")
        lines.append("")
        return
    ai_notes = [note for note in notes if note.get("origin") == "ai"]
    user_notes = [note for note in notes if note.get("origin") != "ai"]
    for heading, group in (("AI 生成的笔记", ai_notes), ("用户笔记", user_notes)):
        if not group:
            continue
        lines.append(f"### {heading}")
        lines.append("")
        for note in group:
            note_type = str(note.get("note_type") or "")
            type_label = _NOTE_TYPE_LABELS.get(note_type, note_type)
            lines.append(f"#### [{type_label}] {note.get('id')}")
            lines.append("")
            lines.append(f"- 状态：{note.get('status')}")
            lines.append(f"- 来源：{'AI 生成' if note.get('origin') == 'ai' else '我写的'}")
            if note.get("work_id"):
                lines.append(f"- 作品：{note['work_id']}")
            if note.get("document_id"):
                lines.append(f"- 文档：{note['document_id']}")
            lines.append("")
            lines.append(str(note.get("body_md") or ""))
            lines.append("")


def _render_proposals(lines: list[str], payload: dict[str, Any]) -> None:
    proposals = payload.get("memory_proposals") or []
    lines.append("## 记忆提案（历史）")
    lines.append("")
    if not proposals:
        lines.append("_暂无提案。_")
        lines.append("")
        return
    for proposal in proposals:
        memory_type = str(proposal.get("memory_type") or "")
        label = _MEMORY_TYPE_LABELS.get(memory_type, memory_type)
        lines.append(f"### [{label}] {proposal.get('id')}")
        lines.append("")
        lines.append(f"- 状态：{proposal.get('status')}")
        lines.append("")
        _render_payload_fields(lines, proposal.get("payload") or {})
        lines.append("")


def _render_settings(lines: list[str], payload: dict[str, Any]) -> None:
    settings = payload.get("settings") or {}
    lines.append("## 非敏感设置")
    lines.append("")
    if not settings:
        lines.append("_暂无设置。_")
        lines.append("")
        return
    for key, value in settings.items():
        rendered = "—" if value is None else str(value)
        lines.append(f"- {key}：{rendered}")
    lines.append("")


def _note_row(note: Note) -> dict[str, Any]:
    return {
        "id": note.id,
        "document_id": note.document_id,
        "work_id": note.work_id,
        "block_id": note.block_id,
        "selection_start": note.selection_start,
        "selection_end": note.selection_end,
        "note_type": note.note_type,
        "origin": note.origin,
        "body_md": note.body_md,
        "source_run_id": note.source_run_id,
        "source_span_ids": note.source_span_ids or [],
        "status": note.status,
        "created_at": note.created_at.isoformat() if note.created_at else None,
    }


def _memory_row(memory) -> dict[str, Any]:  # noqa: ANN001
    payload = dict(memory.payload or {})
    row: dict[str, Any] = {
        "id": memory.id,
        "memory_type": memory.memory_type,
        "status": memory.status,
        "payload": payload,
        "evidence": memory.evidence or [],
        "scope_work_id": memory.scope_work_id,
        "scope_document_id": memory.scope_document_id,
        "source_note_id": memory.source_note_id,
        "source_proposal_id": memory.source_proposal_id,
        "supersedes_id": memory.supersedes_id,
        "created_at": memory.created_at.isoformat() if memory.created_at else None,
        "updated_at": memory.updated_at.isoformat() if memory.updated_at else None,
    }
    # AI 摘要与用户复述在导出中始终分开（13.3、13.5）。
    if memory.memory_type == "concept_card":
        row["ai_summary"] = payload.get("ai_summary")
        row["learner_paraphrase"] = payload.get("learner_paraphrase")
    return row


def _proposal_row(proposal) -> dict[str, Any]:  # noqa: ANN001
    return {
        "id": proposal.id,
        "run_id": proposal.run_id,
        "memory_type": proposal.memory_type,
        "payload": proposal.payload,
        "evidence": proposal.evidence or [],
        "status": proposal.status,
        "scope_work_id": proposal.scope_work_id,
        "scope_document_id": proposal.scope_document_id,
        "source_note_id": proposal.source_note_id,
        "decided_at": proposal.decided_at.isoformat() if proposal.decided_at else None,
        "created_at": proposal.created_at.isoformat() if proposal.created_at else None,
    }
