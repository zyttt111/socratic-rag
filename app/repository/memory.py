"""记忆仓储（M15，DEVELOPMENT_SPEC 13、14.7）。

只做查询与持久化；状态流转、payload 校验与 scope 派生在 `app/services/memory.py`。
"""

from __future__ import annotations

from collections.abc import Sequence

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from app.domain.memory import (
    MEMORY_ACTIVE,
    MEMORY_REVOKED,
    MEMORY_SUPERSEDED,
    PROPOSAL_APPROVED,
    PROPOSAL_CANCELLED,
    PROPOSAL_PENDING,
    PROPOSAL_REJECTED,
)
from app.repository.models import Concept, ConceptMention, Memory, MemoryProposal

# ---------------------------------------------------------------------------
# 提案
# ---------------------------------------------------------------------------


def get_proposal(session: Session, proposal_id: str) -> MemoryProposal | None:
    return session.get(MemoryProposal, proposal_id)


def list_proposals(
    session: Session,
    *,
    status: str | None = PROPOSAL_PENDING,
    run_id: str | None = None,
    memory_type: str | None = None,
    scope_work_id: str | None = None,
    limit: int | None = None,
) -> Sequence[MemoryProposal]:
    statement = select(MemoryProposal)
    if status is not None:
        statement = statement.where(MemoryProposal.status == status)
    if run_id:
        statement = statement.where(MemoryProposal.run_id == run_id)
    if memory_type:
        statement = statement.where(MemoryProposal.memory_type == memory_type)
    if scope_work_id:
        statement = statement.where(MemoryProposal.scope_work_id == scope_work_id)
    statement = statement.order_by(MemoryProposal.created_at.desc(), MemoryProposal.id)
    if limit is not None:
        statement = statement.limit(limit)
    return list(session.scalars(statement))


def add_proposal(session: Session, row: MemoryProposal) -> MemoryProposal:
    session.add(row)
    session.flush()
    return row


# ---------------------------------------------------------------------------
# 记忆
# ---------------------------------------------------------------------------


def get_memory(session: Session, memory_id: str) -> Memory | None:
    return session.get(Memory, memory_id)


def list_memories(
    session: Session,
    *,
    memory_type: str | None = None,
    status: str | None = None,
    scope_work_id: str | None = None,
    concept_id: str | None = None,
    include_global: bool = False,
    limit: int | None = None,
) -> Sequence[Memory]:
    """按类型／状态／作品过滤。`scope_work_id` 给出时默认只返回该作品的行；
    `include_global=True` 时同时包含 `scope_work_id IS NULL` 的全局记忆（召回口径）。"""
    statement = select(Memory)
    if memory_type:
        statement = statement.where(Memory.memory_type == memory_type)
    if status:
        statement = statement.where(Memory.status == status)
    if scope_work_id:
        if include_global:
            statement = statement.where(
                or_(Memory.scope_work_id == scope_work_id, Memory.scope_work_id.is_(None))
            )
        else:
            statement = statement.where(Memory.scope_work_id == scope_work_id)
    statement = statement.order_by(Memory.created_at.desc(), Memory.id)
    rows = list(session.scalars(statement))
    if concept_id:
        rows = [
            row
            for row in rows
            if (row.payload or {}).get("concept_id") == concept_id
        ]
    if limit is not None:
        rows = rows[:limit]
    return rows


def find_superseded_by(session: Session, memory_id: str) -> str | None:
    return session.scalar(
        select(Memory.id).where(Memory.supersedes_id == memory_id).limit(1)
    )


def add_memory(session: Session, row: Memory) -> Memory:
    session.add(row)
    session.flush()
    return row


# ---------------------------------------------------------------------------
# 概念（身份表：名称 / 别名 / work）
# ---------------------------------------------------------------------------


def get_concept(session: Session, concept_id: str) -> Concept | None:
    return session.get(Concept, concept_id)


def list_concepts(session: Session, *, work_id: str | None = None) -> Sequence[Concept]:
    statement = select(Concept)
    if work_id:
        statement = statement.where(Concept.work_id == work_id)
    statement = statement.order_by(Concept.canonical_name, Concept.id)
    return list(session.scalars(statement))


def find_concept_by_name(session: Session, *, work_id: str, name: str) -> Concept | None:
    return session.scalar(
        select(Concept).where(
            Concept.work_id == work_id, Concept.canonical_name == name
        )
    )


def upsert_concept(
    session: Session,
    *,
    concept_id: str,
    work_id: str,
    canonical_name: str,
    aliases: list[str] | None = None,
    status: str = "draft",
) -> Concept:
    existing = find_concept_by_name(session, work_id=work_id, name=canonical_name)
    if existing is not None:
        if aliases:
            merged = list(dict.fromkeys([*(existing.aliases or []), *aliases]))
            existing.aliases = merged
        session.flush()
        return existing
    row = Concept(
        id=concept_id,
        work_id=work_id,
        canonical_name=canonical_name,
        aliases=list(dict.fromkeys(aliases or [])),
        status=status,
    )
    session.add(row)
    session.flush()
    return row


def list_concept_mentions(session: Session, concept_id: str) -> Sequence[ConceptMention]:
    return list(
        session.scalars(
            select(ConceptMention)
            .where(ConceptMention.concept_id == concept_id)
            .order_by(ConceptMention.created_at, ConceptMention.id)
        )
    )


__all__ = [
    "PROPOSAL_APPROVED",
    "PROPOSAL_CANCELLED",
    "PROPOSAL_PENDING",
    "PROPOSAL_REJECTED",
    "MEMORY_ACTIVE",
    "MEMORY_REVOKED",
    "MEMORY_SUPERSEDED",
    "add_memory",
    "add_proposal",
    "find_concept_by_name",
    "find_superseded_by",
    "get_concept",
    "get_memory",
    "get_proposal",
    "list_concept_mentions",
    "list_concepts",
    "list_memories",
    "list_proposals",
    "upsert_concept",
]
