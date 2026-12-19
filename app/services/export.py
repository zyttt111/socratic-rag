"""数据导出（DEVELOPMENT_SPEC 14.7、18.4，M15）。

- 带 `schema_version`，便于未来迁移；
- 只导出元数据、概念、笔记与记忆；不导出原书文件、源文件路径与密钥；
- `ai_summary` 与 `learner_paraphrase` 分字段保留，AI 来源笔记与用户笔记用 `origin` 区分；
- 默认只含 active 记忆与 pending 提案摘要；`include_history=True` 时包含
  superseded／revoked 记忆与全部提案。
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.domain.memory import MEMORY_ACTIVE
from app.repository import memory as memory_repo
from app.repository.models import Author, Edition, Note, Work

EXPORT_SCHEMA_VERSION = "1"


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
