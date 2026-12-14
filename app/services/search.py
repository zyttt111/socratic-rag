"""精确检索服务（DEVELOPMENT_SPEC 7.4.2、8.2、10.3、14.4.1；M6）。

分层：
- 范围解析（Repository）：把 `BookScope` 固定为文档 ID 列表；检索层不猜范围；
- 召回（FTS）：只负责候选 Block 与排名；
- 区间与引文（Repository）：在原文上确定性扫描，按坐标切片 `exact_text`；
- 只读：不写 `spans`，不写任何业务数据。

错误语义：
- 范围内没有 ready 文档 → `NO_EVIDENCE`；
- 有 ready 文档但没有任何就绪索引 → `INDEX_NOT_READY`；
- 部分文档未索引 → 返回已索引结果 + `partial_index=true`；
- 查询为空、超限 → `INVALID_ARGUMENTS`；
- 命中为空 → 正常成功、空 `items`。
"""

from __future__ import annotations

import json
from dataclasses import dataclass

from sqlalchemy import text
from sqlalchemy.orm import Session

from app.domain.enums import DocumentStatus, SourceRole
from app.domain.models import BookScope, ExactSearchResult, RetrievalHit
from app.domain.spans import slice_span
from app.repository import books as books_repo
from app.repository.models import Block, Document, Edition, ExactIndexMeta, Section, Work
from app.retrieval import lexical
from app.services.errors import ServiceError

MAX_LIMIT = 10  # spec 10.1 / 14.4.1 硬上限


@dataclass
class ScopeResolution:
    document_ids: list[str]
    skipped_document_ids: list[str]


def _documents_for_scope(session: Session, scope: BookScope) -> list[Document]:
    """解析 `BookScope` 为确定的 ready 文档列表。

    各维度按交集过滤：`document_ids` ∩ `author_keys` ∩ `work_ids`，再叠加 `section_id`。
    空 `document_ids` 表示全库，但只取 `ready`（spec 8.2）。
    """
    query = (
        session.query(Document)
        .join(Edition, Document.edition_id == Edition.id, isouter=True)
        .join(Work, Edition.work_id == Work.id, isouter=True)
        .filter(Document.status == DocumentStatus.READY.value)
    )
    if scope.document_ids:
        query = query.filter(Document.id.in_(scope.document_ids))
    if scope.author_keys:
        query = query.filter(Work.author_key.in_(scope.author_keys))
    if scope.work_ids:
        query = query.filter(Edition.work_id.in_(scope.work_ids))
    return list(query.order_by(Document.id).all())


def _resolve_scope(session: Session, scope: BookScope) -> ScopeResolution:
    documents = _documents_for_scope(session, scope)
    if not documents:
        raise ServiceError("NO_EVIDENCE", "当前书库没有可用于检索的书籍。", 400)

    document_ids = [document.id for document in documents]
    metas = {
        meta.document_id: meta
        for meta in session.query(ExactIndexMeta)
        .filter(ExactIndexMeta.document_id.in_(document_ids))
        .all()
    }
    ready = [
        doc_id
        for doc_id in document_ids
        if metas.get(doc_id) is not None and metas[doc_id].status == "ready"
    ]
    skipped = [doc_id for doc_id in document_ids if doc_id not in ready]
    if not ready:
        raise ServiceError(
            "INDEX_NOT_READY",
            "检索索引尚未建立，请先重建索引。",
            409,
            {"document_ids": document_ids},
        )
    return ScopeResolution(
        document_ids=ready,
        skipped_document_ids=skipped,
    )


_SCOPE_SECTION = " AND section_id = :section_id"
_SCOPE_ROLES = " AND source_role IN (SELECT value FROM json_each(:source_roles))"
_SCOPE_DOCS = "document_id IN (SELECT value FROM json_each(:document_ids))"


def _fts_candidates(
    session: Session,
    *,
    match_expression: str,
    document_ids: list[str],
    section_id: str | None,
    source_roles: list[str],
    limit: int,
) -> list[tuple[str, float]]:
    sql = (
        f"SELECT block_id, bm25(search_exact_index) AS score "
        f"FROM search_exact_index WHERE search_exact_index MATCH :expr "
        f"AND {_SCOPE_DOCS}"
    )
    params: dict[str, object] = {
        "expr": match_expression,
        "document_ids": json.dumps(document_ids),
        "limit": limit,
    }
    if section_id is not None:
        sql += _SCOPE_SECTION
        params["section_id"] = section_id
    sql += _SCOPE_ROLES
    params["source_roles"] = json.dumps(source_roles)
    sql += " ORDER BY score, rowid LIMIT :limit"
    rows = session.execute(text(sql), params).all()
    return [(row[0], float(row[1])) for row in rows]


def _match_interval(
    text: str, query_tokens: tuple[str, ...]
) -> tuple[int, int, list[str]] | None:
    """在原文上确定性定位命中区间；返回 (start, end, matched_terms) 或 None。

    CJK token 与原文 2-gram 精确匹配；英文 token（casefold）允许前缀匹配，
    与 FTS 的 `*` 语义一致。偏移永远映射回原文。
    """
    offsets = lexical.token_offsets(text)
    best: tuple[int, int, str] | None = None
    matched: list[str] = []
    for query_token in query_tokens:
        for start, end, term in offsets:
            if term == query_token or (term.startswith(query_token) and query_token.isascii()):
                if query_token not in matched:
                    matched.append(query_token)
                if best is None or start < best[0]:
                    best = (start, end, term)
                break
    if best is None:
        return None
    return best[0], best[1], matched


def _load_documents(session: Session, document_ids: set[str]) -> dict[str, Document]:
    return {
        document.id: document
        for document in session.query(Document)
        .filter(Document.id.in_(document_ids))
        .all()
    }


def _author_keys(session: Session, documents: dict[str, Document]) -> dict[str, str]:
    edition_ids = {doc.edition_id for doc in documents.values() if doc.edition_id}
    if not edition_ids:
        return {}
    editions = {
        edition.id: edition
        for edition in session.query(Edition).filter(Edition.id.in_(edition_ids)).all()
    }
    work_ids = {edition.work_id for edition in editions.values()}
    works = {
        work.id: work
        for work in session.query(Work).filter(Work.id.in_(work_ids)).all()
    }
    out: dict[str, str] = {}
    for doc_id, document in documents.items():
        edition = editions.get(document.edition_id) if document.edition_id else None
        work = works.get(edition.work_id) if edition else None
        out[doc_id] = (work.author_key if work and work.author_key else "") or ""
    return out


def search_exact(
    session: Session,
    *,
    scope: BookScope,
    query: str,
    limit: int,
) -> ExactSearchResult:
    """执行精确检索；返回已验证的候选区间，不持久化 Span。"""
    if not 1 <= limit <= MAX_LIMIT:
        raise ServiceError(
            "INVALID_ARGUMENTS", f"limit 必须在 1–{MAX_LIMIT} 之间。", 422, {"limit": limit}
        )
    try:
        compiled = lexical.compile_query(query)
    except lexical.QueryTooComplexError as exc:
        raise ServiceError("INVALID_ARGUMENTS", str(exc), 422) from exc
    if compiled.is_empty:
        raise ServiceError("INVALID_ARGUMENTS", "查询不能为空。", 422)

    resolution = _resolve_scope(session, scope)
    roles = [role.value for role in scope.source_roles] or [SourceRole.PRIMARY_TEXT.value]
    # 过取一倍：个别索引行可能对应已失效 Block，跳过时仍尽量凑满 limit。
    fetch_limit = min(limit * 2, max(limit, 2 * MAX_LIMIT))
    candidates = _fts_candidates(
        session,
        match_expression=compiled.match_expression,
        document_ids=resolution.document_ids,
        section_id=scope.section_id,
        source_roles=roles,
        limit=fetch_limit,
    )
    if not candidates:
        return ExactSearchResult(
            query=compiled.query,
            partial_index=bool(resolution.skipped_document_ids),
            skipped_document_ids=resolution.skipped_document_ids,
        )

    block_ids = [block_id for block_id, _ in candidates]
    blocks = {
        block.id: block
        for block in session.query(Block).filter(Block.id.in_(block_ids)).all()
    }
    documents = _load_documents(session, {block.document_id for block in blocks.values()})
    authors = _author_keys(session, documents)
    sections = {
        section.id: section
        for section in session.query(Section)
        .filter(Section.id.in_({block.section_id for block in blocks.values()}))
        .all()
    }

    items: list[RetrievalHit] = []
    for rank, (block_id, _score) in enumerate(candidates, start=1):
        if len(items) >= limit:
            break
        block = blocks.get(block_id)
        if block is None:  # 索引行残留（Block 已删）时静默跳过，由重建清理
            continue
        interval = _match_interval(block.text, compiled.tokens)
        if interval is None:
            continue
        start, end, matched_terms = interval
        document = documents.get(block.document_id)
        if document is None:
            continue
        section = sections.get(block.section_id)
        path, path_source = (
            books_repo.resolve_section_path(document, section)
            if section is not None
            else ([], "flat")
        )
        items.append(
            RetrievalHit(
                block_id=block.id,
                span_id=None,
                document_id=block.document_id,
                author_key=authors.get(block.document_id, ""),
                section_path=path,
                section_path_source=path_source,
                block_type=block.block_type,
                source_role=block.source_role,
                match_start=start,
                match_end=end,
                exact_text=slice_span(block.text, start, end),
                exact_rank=rank,
                # 排名分数：越大越相关；M7 的 RRF 会替换这一路分数。
                combined_score=1.0 / rank,
                matched_terms=matched_terms,
            )
        )

    notes: list[str] = []
    if resolution.skipped_document_ids:
        notes.append(
            f"{len(resolution.skipped_document_ids)} 本范围内的书索引未就绪，已跳过；"
            "可运行 reindex 重建。"
        )
    return ExactSearchResult(
        query=compiled.query,
        items=items,
        partial_index=bool(resolution.skipped_document_ids),
        skipped_document_ids=resolution.skipped_document_ids,
        notes=notes,
    )
