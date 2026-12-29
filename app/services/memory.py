"""记忆服务：状态机、作用域、召回与概念卡（DEVELOPMENT_SPEC 13、14.7，v1.14）。

核心约束（CLAUDE.md 第 4 条）：
- 记忆写入只能是提案；Pending / Rejected / Cancelled / Revoked / Superseded 永不作为召回结果；
- 用户显式创建（含笔记「提升为记忆」）直接 `active`，写 `source_note_id`；
- 修订创建新版本（`supersedes_id`），旧版本 `superseded`，不物理覆盖；
- 召回按 `scope_work_id` 过滤，跨书不串记忆；记忆不得绕过证据门禁。

本模块不调用模型；`propose_memory_write` 工具与 14.7 API 都经由这里落库。
"""

from __future__ import annotations

from typing import Any

from sqlalchemy.orm import Session

from app.domain.memory import (
    MEMORY_ACTIVE,
    MEMORY_REVOKED,
    MEMORY_SUPERSEDED,
    PROPOSAL_APPROVED,
    PROPOSAL_CANCELLED,
    PROPOSAL_MEMORY_TYPES,
    PROPOSAL_PENDING,
    PROPOSAL_REJECTED,
    WRITABLE_MEMORY_TYPES,
    validate_memory_payload,
)
from app.importers.base import short_digest
from app.repository import books as books_repo
from app.repository import memory as memory_repo
from app.repository.models import (
    Concept,
    Memory,
    MemoryProposal,
    Note,
    Span,
)
from app.services.errors import ServiceError

MAX_RECALL_LIMIT = 20
DEFAULT_RECALL_LIMIT = 8


# ---------------------------------------------------------------------------
# evidence 形状统一（D94）
# ---------------------------------------------------------------------------


def normalize_evidence(items: list | None) -> list[dict[str, Any]]:
    """把 `evidence_json` 统一成 `[{"span_id", "status"}]`。

    兼容 M12 提案写入的纯字符串列表；无法识别的条目原样保留为对象，避免丢数据。
    """
    out: list[dict[str, Any]] = []
    for item in items or []:
        if isinstance(item, str):
            out.append({"span_id": item, "status": "active"})
        elif isinstance(item, dict):
            entry = dict(item)
            if "span_id" in entry and "status" not in entry:
                entry["status"] = "active"
            out.append(entry)
        else:
            out.append({"span_id": str(item), "status": "active"})
    return out


def evidence_span_ids(items: list | None) -> list[str]:
    ids: list[str] = []
    for entry in normalize_evidence(items):
        span_id = entry.get("span_id")
        if isinstance(span_id, str) and span_id not in ids:
            ids.append(span_id)
    return ids


def mark_evidence_stale(items: list | None, span_ids: set[str]) -> tuple[list | None, bool]:
    """删书标记：匹配 `span_id` 的条目置 `status=evidence_stale`，兼容字符串列表。"""
    if not items:
        return items, False
    changed = False
    updated: list[Any] = []
    for item in items:
        if isinstance(item, str):
            if item in span_ids:
                updated.append({"span_id": item, "status": "evidence_stale"})
                changed = True
            else:
                updated.append({"span_id": item, "status": "active"})
            continue
        if isinstance(item, dict):
            entry = dict(item)
            if entry.get("span_id") in span_ids and entry.get("status") != "evidence_stale":
                entry["status"] = "evidence_stale"
                changed = True
            elif "span_id" in entry and "status" not in entry:
                entry["status"] = "active"
            updated.append(entry)
            continue
        updated.append(item)
    return updated, changed


# ---------------------------------------------------------------------------
# scope 派生
# ---------------------------------------------------------------------------


def work_id_for_document(session: Session, document_id: str | None) -> str | None:
    if not document_id:
        return None
    return books_repo.work_id_for_document(session, document_id)


def work_id_for_span(session: Session, span_id: str) -> tuple[str | None, str | None]:
    """Span → (work_id, document_id)；Span 不存在返回 (None, None)。"""
    span = session.get(Span, span_id)
    if span is None:
        return None, None
    block = books_repo.get_block(session, span.block_id)
    if block is None:
        return None, None
    return work_id_for_document(session, block.document_id), block.document_id


def resolve_scope(
    session: Session,
    *,
    scope_work_id: str | None,
    scope_document_id: str | None,
    evidence: list[str] | None,
    payload: dict[str, Any] | None = None,
) -> tuple[str | None, str | None]:
    """确定显式 scope：显式入参优先，其次 payload.work_id，其次证据 Span 所属 Work。"""
    work_id = scope_work_id or (payload or {}).get("work_id") or None
    document_id = scope_document_id
    for span_id in evidence_span_ids(evidence):
        span_work, span_doc = work_id_for_span(session, span_id)
        if span_work:
            work_id = work_id or span_work
        if span_doc:
            document_id = document_id or span_doc
        if work_id and document_id:
            break
    return work_id, document_id


# ---------------------------------------------------------------------------
# 提案：写入 / 批准 / 拒绝 / 取消
# ---------------------------------------------------------------------------


# 【记忆安全闸门】记忆写入的唯一入口是“提案”（pending 状态），绝不直接写正式记忆表 memories。
# payload 先过 Pydantic 严格校验（validate_memory_payload），proposal_id 支持确定性生成保证图重放幂等。
def create_proposal(
    session: Session,
    *,
    run_id: str | None,
    memory_type: str,
    payload: dict[str, Any],
    evidence: list | None,
    scope_work_id: str | None = None,
    scope_document_id: str | None = None,
    source_note_id: str | None = None,
    proposal_id: str | None = None,
) -> MemoryProposal:
    """写入 pending 提案；不写正式记忆。`proposal_id` 缺省按 (run_id, 序号) 确定性派生。"""
    if memory_type not in PROPOSAL_MEMORY_TYPES:
        raise ServiceError(
            "INVALID_ARGUMENTS",
            f"该记忆类型不允许通过提案写入：{memory_type}",
            422,
            {"reason": "invalid_memory_type", "memory_type": memory_type},
        )
    normalized_payload = validate_memory_payload(memory_type, payload)
    normalized_evidence = normalize_evidence(evidence)
    work_id, document_id = resolve_scope(
        session,
        scope_work_id=scope_work_id,
        scope_document_id=scope_document_id,
        evidence=normalized_evidence,
        payload=normalized_payload,
    )
    if proposal_id is None:
        proposal_id = next_proposal_id(session, run_id)
    existing = memory_repo.get_proposal(session, proposal_id)
    if existing is not None:
        return existing  # 重放幂等（D70）
    row = MemoryProposal(
        id=proposal_id,
        run_id=run_id,
        memory_type=memory_type,
        payload=normalized_payload,
        evidence=normalized_evidence,
        status=PROPOSAL_PENDING,
        scope_work_id=work_id,
        scope_document_id=document_id,
        source_note_id=source_note_id,
    )
    return memory_repo.add_proposal(session, row)


def next_proposal_id(session: Session, run_id: str | None) -> str:
    """确定性提案 ID：`proposal_{run_id}_{n}`（n 从 1 递增）；无 run 时用时间戳。"""
    if not run_id:
        return f"proposal_{short_digest('adhoc', str(len(memory_repo.list_proposals(session, status=None))))}"
    n = 1
    while memory_repo.get_proposal(session, f"proposal_{run_id}_{n}") is not None:
        n += 1
    return f"proposal_{run_id}_{n}"


# 【批准提案】重复批准幂等返回已有记忆；只有 pending 才能批准；批准后写一条 status=active 的 Memory，
# ID 固定为 memory_{proposal.id}；若是概念卡（concept_card）还要同步 upsert 概念表（concepts）。
def approve_proposal(
    session: Session,
    proposal_id: str,
    *,
    edited_payload: dict[str, Any] | None = None,
) -> tuple[MemoryProposal, Memory]:
    """批准提案：校验 payload → 写 memories(active) → 概念卡 upsert concepts。"""
    proposal = _require_proposal(session, proposal_id)
    if proposal.status == PROPOSAL_APPROVED:
        memory = session.get(Memory, f"memory_{proposal.id}")
        if memory is None:
            raise ServiceError("MEMORY_NOT_FOUND", "已批准提案缺少对应记忆。", 404)
        return proposal, memory  # 重复批准幂等
    if proposal.status != PROPOSAL_PENDING:
        raise ServiceError(
            "INVALID_ARGUMENTS",
            "仅 pending 提案可以批准。",
            422,
            {"reason": "invalid_status", "status": proposal.status},
        )
    payload = edited_payload if edited_payload is not None else dict(proposal.payload or {})
    normalized = validate_memory_payload(proposal.memory_type, payload)
    normalized["source_proposal_id"] = proposal.id
    proposal.payload = normalized
    proposal.status = PROPOSAL_APPROVED
    proposal.decided_at = _now()
    work_id, document_id = resolve_scope(
        session,
        scope_work_id=proposal.scope_work_id,
        scope_document_id=proposal.scope_document_id,
        evidence=proposal.evidence,
        payload=normalized,
    )
    proposal.scope_work_id = work_id
    proposal.scope_document_id = document_id
    if proposal.memory_type == "concept_card" and normalized.get("concept_name"):
        concept = _upsert_concept_for_card(
            session,
            work_id=work_id,
            concept_id=normalized.get("concept_id"),
            concept_name=normalized["concept_name"],
            aliases=normalized.get("aliases") or [],
            verified=normalized.get("verification_status") == "verified",
        )
        normalized["concept_id"] = concept.id
        proposal.payload = normalized
    memory_id = f"memory_{proposal.id}"
    existing = session.get(Memory, memory_id)
    if existing is not None:
        return proposal, existing
    row = Memory(
        id=memory_id,
        memory_type=proposal.memory_type,
        status=MEMORY_ACTIVE,
        payload=normalized,
        evidence=normalize_evidence(proposal.evidence),
        scope_work_id=work_id,
        scope_document_id=document_id,
        source_note_id=proposal.source_note_id,
        source_proposal_id=proposal.id,
    )
    session.add(row)
    session.flush()
    return proposal, row


def reject_proposal(session: Session, proposal_id: str) -> MemoryProposal:
    return _decide_proposal(session, proposal_id, PROPOSAL_REJECTED, "拒绝")


def cancel_proposal(session: Session, proposal_id: str) -> MemoryProposal:
    return _decide_proposal(session, proposal_id, PROPOSAL_CANCELLED, "取消")


def _decide_proposal(
    session: Session, proposal_id: str, target: str, label: str
) -> MemoryProposal:
    proposal = _require_proposal(session, proposal_id)
    if proposal.status == target:
        return proposal  # 重复操作幂等
    if proposal.status != PROPOSAL_PENDING:
        raise ServiceError(
            "INVALID_ARGUMENTS",
            f"仅 pending 提案可以{label}。",
            422,
            {"reason": "invalid_status", "status": proposal.status},
        )
    proposal.status = target
    proposal.decided_at = _now()
    session.flush()
    return proposal


# ---------------------------------------------------------------------------
# 记忆：用户显式创建（含笔记提升） / 修订 / 撤销
# ---------------------------------------------------------------------------


def create_memory(
    session: Session,
    *,
    memory_type: str,
    payload: dict[str, Any],
    scope_work_id: str | None = None,
    scope_document_id: str | None = None,
    source_note_id: str | None = None,
    evidence: list | None = None,
    memory_id: str | None = None,
    source: str = "user",
) -> Memory:
    """用户显式创建记忆（直接 active）；笔记提升写 `source_note_id`（D100）。"""
    if memory_type not in WRITABLE_MEMORY_TYPES:
        raise ServiceError(
            "INVALID_ARGUMENTS",
            f"未知或不支持创建的 memory_type：{memory_type}",
            422,
            {"reason": "invalid_memory_type", "memory_type": memory_type},
        )
    if source != "user":
        raise ServiceError(
            "INVALID_ARGUMENTS",
            "显式创建的记忆只能来自用户操作。",
            422,
            {"reason": "invalid_source"},
        )
    if memory_type == "concept_card" and payload.get("verification_status") == "verified":
        raise ServiceError(
            "INVALID_ARGUMENTS",
            "显式创建的概念卡不能直接标记为 verified，需先以 draft 创建。",
            422,
            {"reason": "invalid_payload", "field": "verification_status"},
        )
    normalized = validate_memory_payload(memory_type, payload)
    normalized_evidence = normalize_evidence(evidence)

    note: Note | None = None
    if source_note_id:
        note = session.get(Note, source_note_id)
        if note is None:
            raise ServiceError(
                "INVALID_ARGUMENTS",
                "source_note_id 指向的笔记不存在。",
                422,
                {"reason": "invalid_source_note", "source_note_id": source_note_id},
            )
        note_work = note.work_id or work_id_for_document(session, note.document_id)
        if scope_work_id is not None and note_work is not None and scope_work_id != note_work:
            raise ServiceError(
                "INVALID_ARGUMENTS",
                "scope_work_id 与笔记所属作品不一致。",
                422,
                {"reason": "scope_mismatch", "note_work_id": note_work},
            )
        scope_work_id = scope_work_id or note_work
        scope_document_id = scope_document_id or note.document_id
        if not normalized_evidence:
            normalized_evidence = normalize_evidence(note.source_span_ids or [])

    work_id, document_id = resolve_scope(
        session,
        scope_work_id=scope_work_id,
        scope_document_id=scope_document_id,
        evidence=normalized_evidence,
        payload=normalized,
    )
    if memory_type == "concept_card" and normalized.get("concept_name"):
        concept = _upsert_concept_for_card(
            session,
            work_id=work_id,
            concept_id=normalized.get("concept_id"),
            concept_name=normalized["concept_name"],
            aliases=normalized.get("aliases") or [],
            verified=False,
        )
        normalized["concept_id"] = concept.id
        normalized["verification_status"] = "draft"
    if memory_id is None:
        seed = f"{memory_type}:{work_id}:{source_note_id}:{normalized.get('concept_name') or normalized.get('question') or normalized.get('summary') or normalized.get('text') or normalized.get('preference')}"
        memory_id = f"memory_{short_digest(seed)}"
    existing = session.get(Memory, memory_id)
    if existing is not None:
        return existing
    row = Memory(
        id=memory_id,
        memory_type=memory_type,
        status=MEMORY_ACTIVE,
        payload=normalized,
        evidence=normalized_evidence,
        scope_work_id=work_id,
        scope_document_id=document_id,
        source_note_id=source_note_id,
    )
    session.add(row)
    session.flush()
    return row


# 【版本链修订而非覆盖】修订一条 active 记忆时，不原地改内容，而是把旧的置为 superseded（已被取代，留作历史），
# 新建一条带 supersedes_id 指针的新 active 记忆。和 Git commit 链 / 数据库 MVCC 的思路很像，可审计可回溯。
def revise_memory(session: Session, memory_id: str, payload: dict[str, Any]) -> Memory:
    """修订：创建新版本（`supersedes_id`），旧版本置 `superseded`，保留历史（D97）。"""
    memory = require_memory(session, memory_id)
    if memory.status != MEMORY_ACTIVE:
        raise ServiceError(
            "INVALID_ARGUMENTS",
            "仅 active 记忆可以修订。",
            422,
            {"reason": "invalid_status", "status": memory.status},
        )
    normalized = validate_memory_payload(memory.memory_type, payload)
    if memory.memory_type == "concept_card":
        normalized["verification_status"] = "draft"
    memory.status = MEMORY_SUPERSEDED
    session.flush()
    new_id = f"memory_{short_digest(memory.id, normalized_payload_seed(normalized), _now().isoformat())}"
    row = Memory(
        id=new_id,
        memory_type=memory.memory_type,
        status=MEMORY_ACTIVE,
        payload=normalized,
        evidence=normalize_evidence(memory.evidence),
        supersedes_id=memory.id,
        scope_work_id=memory.scope_work_id,
        scope_document_id=memory.scope_document_id,
        source_note_id=memory.source_note_id,
        source_proposal_id=memory.source_proposal_id,
    )
    session.add(row)
    session.flush()
    return row


def normalized_payload_seed(payload: dict[str, Any]) -> str:
    import json

    return json.dumps(payload, ensure_ascii=False, sort_keys=True)


# 【撤销记忆】active -> revoked（撤销）后不再被召回；重复撤销幂等返回。注意历史 Run 已经引用过的内容不回滚，只是后续不再注入。
def revoke_memory(
    session: Session, memory_id: str, *, reason: str | None = None
) -> Memory:
    """撤销：`active → revoked`，不再召回；记录可选原因（payload.revoke_reason）。"""
    memory = require_memory(session, memory_id)
    if memory.status == MEMORY_REVOKED:
        return memory  # 重复撤销幂等
    if memory.status != MEMORY_ACTIVE:
        raise ServiceError(
            "INVALID_ARGUMENTS",
            "仅 active 记忆可以撤销。",
            422,
            {"reason": "invalid_status", "status": memory.status},
        )
    memory.status = MEMORY_REVOKED
    if reason:
        payload = dict(memory.payload or {})
        payload["revoke_reason"] = reason
        memory.payload = payload
    session.flush()
    return memory


# ---------------------------------------------------------------------------
# 召回（get_learner_memory 与 load_learner_context 同一口径，D98）
# ---------------------------------------------------------------------------


# 【记忆召回硬过滤】只召回 status=active 的记忆（pending/superseded/revoked 一律不给模型看），
# 且按 scope_work_id 过滤当前作品并附带全局记忆（include_global=True），防止把别的书的笔记串进当前讨论。
def recall_memories(
    session: Session,
    *,
    work_id: str | None = None,
    concept_id: str | None = None,
    include_unresolved: bool = True,
    limit: int = DEFAULT_RECALL_LIMIT,
) -> list[Memory]:
    """只返回 active；按 work 过滤（含全局）；不返回其他作品的无关记忆。"""
    if not 1 <= limit <= MAX_RECALL_LIMIT:
        raise ServiceError(
            "INVALID_ARGUMENTS",
            f"limit 必须在 1–{MAX_RECALL_LIMIT} 之间。",
            422,
        )
    rows = memory_repo.list_memories(
        session,
        status=MEMORY_ACTIVE,
        scope_work_id=work_id,
        concept_id=concept_id,
        include_global=True,
    )
    if not include_unresolved:
        rows = [row for row in rows if row.memory_type != "open_question"]
    return list(rows)[:limit]


# 【最小必要上下文】注入给模型的记忆只挑核心文本摘要字段（如 ai_summary / learner_paraphrase），不附带证据原文切片，控制 token 体积。
def recall_for_context(session: Session, *, work_id: str | None, limit: int = 8) -> list[dict]:
    """给模型上下文的最小字段：只含 active 记忆的类型、摘要与复述（不注入证据文本）。"""
    out: list[dict[str, Any]] = []
    for row in recall_memories(session, work_id=work_id, limit=limit):
        payload = row.payload or {}
        item: dict[str, Any] = {
            "memory_id": row.id,
            "memory_type": row.memory_type,
            "scope_work_id": row.scope_work_id,
        }
        if row.memory_type == "concept_card":
            item["concept_name"] = payload.get("concept_name")
            item["ai_summary"] = payload.get("ai_summary")
            item["learner_paraphrase"] = payload.get("learner_paraphrase")
            item["open_questions"] = payload.get("open_questions") or []
        elif row.memory_type == "misconception":
            item["summary"] = payload.get("summary")
            item["correction"] = payload.get("correction")
            item["resolved"] = payload.get("resolved", False)
        elif row.memory_type == "open_question":
            item["question"] = payload.get("question") or payload.get("query") or payload.get("summary")
            item["context"] = payload.get("context")
        elif row.memory_type == "learner_note":
            item["text"] = payload.get("text")
        elif row.memory_type == "teaching_preference":
            item["preference"] = payload.get("preference")
            item["value"] = payload.get("value")
        out.append(item)
    return out


# ---------------------------------------------------------------------------
# 概念与视图序列化
# ---------------------------------------------------------------------------


def _upsert_concept_for_card(
    session: Session,
    *,
    work_id: str | None,
    concept_id: str | None,
    concept_name: str,
    aliases: list[str],
    verified: bool,
) -> Concept:
    if not work_id:
        raise ServiceError(
            "INVALID_ARGUMENTS",
            "概念卡需要 work_id（或可由证据 Span 推导）。",
            422,
            {"reason": "invalid_payload", "field": "work_id"},
        )
    if concept_id:
        existing = memory_repo.get_concept(session, concept_id)
        if existing is not None:
            if aliases:
                existing.aliases = list(dict.fromkeys([*(existing.aliases or []), *aliases]))
            if verified:
                existing.status = "verified"
            session.flush()
            return existing
    derived_id = concept_id or f"concept_{short_digest(work_id, concept_name)}"
    concept = memory_repo.upsert_concept(
        session,
        concept_id=derived_id,
        work_id=work_id,
        canonical_name=concept_name,
        aliases=aliases,
        status="verified" if verified else "draft",
    )
    if verified and concept.status != "verified":
        concept.status = "verified"
        session.flush()
    return concept


def serialize_proposal(session: Session, row: MemoryProposal) -> dict[str, Any]:
    return {
        "id": row.id,
        "run_id": row.run_id,
        "memory_type": row.memory_type,
        "payload": row.payload,
        "evidence": normalize_evidence(row.evidence),
        "status": row.status,
        "scope_work_id": row.scope_work_id,
        "scope_document_id": row.scope_document_id,
        "source_note_id": row.source_note_id,
        "decided_at": row.decided_at.isoformat() if row.decided_at else None,
        "created_at": row.created_at.isoformat() if row.created_at else None,
    }


def serialize_memory(session: Session, row: Memory) -> dict[str, Any]:
    return {
        "id": row.id,
        "memory_type": row.memory_type,
        "status": row.status,
        "payload": row.payload,
        "evidence": normalize_evidence(row.evidence),
        "scope_work_id": row.scope_work_id,
        "scope_document_id": row.scope_document_id,
        "source_note_id": row.source_note_id,
        "source_proposal_id": row.source_proposal_id,
        "supersedes_id": row.supersedes_id,
        "superseded_by": memory_repo.find_superseded_by(session, row.id),
        "created_at": row.created_at.isoformat() if row.created_at else None,
        "updated_at": row.updated_at.isoformat() if row.updated_at else None,
    }


def serialize_concept(session: Session, row: Concept) -> dict[str, Any]:
    from app.retrieval import context as context_service

    cards = memory_repo.list_memories(
        session,
        memory_type="concept_card",
        status=MEMORY_ACTIVE,
        scope_work_id=row.work_id,
    )
    related = [
        memory
        for memory in cards
        if (memory.payload or {}).get("concept_id") == row.id
        or (memory.payload or {}).get("concept_name") == row.canonical_name
    ]
    open_questions: list[str] = []
    for memory in related:
        for question in (memory.payload or {}).get("open_questions") or []:
            if question not in open_questions:
                open_questions.append(question)
    # M20（D124）：出现位置按概念名＋别名即时候选扫描，不写 concept_mentions（D26）。
    mentions, truncated = context_service.concept_mention_occurrences(
        session,
        work_id=row.work_id,
        concept=row.canonical_name,
        aliases=row.aliases or [],
    )
    result: dict[str, Any] = {
        "id": row.id,
        "work_id": row.work_id,
        "canonical_name": row.canonical_name,
        "aliases": row.aliases or [],
        "status": row.status,
        "cards": [serialize_memory(session, memory) for memory in related],
        "open_questions": open_questions,
        "mentions": mentions,
    }
    if truncated:
        result["mentions_truncated"] = True
    return result


# ---------------------------------------------------------------------------
# 内部工具
# ---------------------------------------------------------------------------


def _now():
    from app.repository.study import _now as study_now

    return study_now()


def _require_proposal(session: Session, proposal_id: str) -> MemoryProposal:
    proposal = memory_repo.get_proposal(session, proposal_id)
    if proposal is None:
        raise ServiceError(
            "PROPOSAL_NOT_FOUND", "记忆提案不存在。", 404, {"proposal_id": proposal_id}
        )
    return proposal


def require_memory(session: Session, memory_id: str) -> Memory:
    memory = memory_repo.get_memory(session, memory_id)
    if memory is None:
        raise ServiceError("MEMORY_NOT_FOUND", "记忆不存在。", 404, {"memory_id": memory_id})
    return memory


def require_concept(session: Session, concept_id: str) -> Concept:
    concept = memory_repo.get_concept(session, concept_id)
    if concept is None:
        raise ServiceError("CONCEPT_NOT_FOUND", "概念不存在。", 404, {"concept_id": concept_id})
    return concept


__all__ = [
    "MAX_RECALL_LIMIT",
    "approve_proposal",
    "cancel_proposal",
    "create_memory",
    "create_proposal",
    "evidence_span_ids",
    "mark_evidence_stale",
    "next_proposal_id",
    "normalize_evidence",
    "recall_for_context",
    "recall_memories",
    "reject_proposal",
    "require_concept",
    "require_memory",
    "resolve_scope",
    "revise_memory",
    "revoke_memory",
    "serialize_concept",
    "serialize_memory",
    "serialize_proposal",
    "work_id_for_document",
    "work_id_for_span",
]
