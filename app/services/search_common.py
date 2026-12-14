"""M6 精确检索：词法、范围与区间基础件（内部使用）。

`app/services/search.py` 在 M7 拆成三层：本模块保留可复用的范围解析、
Block/作者批量装载与区间扫描；精确／语义／RRF 各自由上层组合。
"""

from __future__ import annotations

import json
from dataclasses import dataclass

from sqlalchemy import text
from sqlalchemy.orm import Session

from app.domain.enums import DocumentStatus, SourceRole
from app.domain.models import BookScope
from app.repository import books as books_repo
from app.repository.models import Block, Document, Edition, ExactIndexMeta, Section, Work
from app.retrieval import lexical
from app.services.errors import ServiceError

MAX_LIMIT = 10  # spec 10.1 / 14.4.1 硬上限

_SCOPE_SECTION = " AND section_id = :section_id"
_SCOPE_ROLES = " AND source_role IN (SELECT value FROM json_each(:source_roles))"
_SCOPE_DOCS = "document_id IN (SELECT value FROM json_each(:document_ids))"


@dataclass
class ScopeResolution:
    document_ids: list[str]
    skipped_document_ids: list[str]


def documents_for_scope(session: Session, scope: BookScope) -> list[Document]:
    """解析 `BookScope` 为确定的 ready 文档列表（交集 + 只取 ready，spec 8.2）。"""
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


def resolve_scope(session: Session, scope: BookScope) -> ScopeResolution:
    """精确检索的范围解析：只保留有就绪 FTS 索引的文档。"""
    documents = documents_for_scope(session, scope)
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
            "精确检索索引尚未建立，请先重建索引。",
            409,
            {"document_ids": document_ids},
        )
    return ScopeResolution(document_ids=ready, skipped_document_ids=skipped)


def visible_roles(scope: BookScope) -> list[str]:
    return [role.value for role in scope.source_roles] or [SourceRole.PRIMARY_TEXT.value]


def fts_candidates(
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


def match_interval(
    text: str, query_tokens: tuple[str, ...]
) -> tuple[int, int, list[str]] | None:
    """在原文上确定性定位命中区间；返回 (start, end, matched_terms) 或 None。"""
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


def load_hit_context(
    session: Session, block_ids: list[str]
) -> tuple[dict[str, Block], dict[str, Document], dict[str, str], dict[str, Section]]:
    blocks = {
        block.id: block
        for block in session.query(Block).filter(Block.id.in_(block_ids)).all()
    }
    documents = {
        document.id: document
        for document in session.query(Document)
        .filter(Document.id.in_({block.document_id for block in blocks.values()}))
        .all()
    }
    edition_ids = {doc.edition_id for doc in documents.values() if doc.edition_id}
    editions = (
        {
            edition.id: edition
            for edition in session.query(Edition).filter(Edition.id.in_(edition_ids)).all()
        }
        if edition_ids
        else {}
    )
    work_ids = {edition.work_id for edition in editions.values()}
    works = (
        {work.id: work for work in session.query(Work).filter(Work.id.in_(work_ids)).all()}
        if work_ids
        else {}
    )
    authors: dict[str, str] = {}
    for doc_id, document in documents.items():
        edition = editions.get(document.edition_id) if document.edition_id else None
        work = works.get(edition.work_id) if edition else None
        authors[doc_id] = (work.author_key if work and work.author_key else "") or ""
    sections = {
        section.id: section
        for section in session.query(Section)
        .filter(Section.id.in_({block.section_id for block in blocks.values()}))
        .all()
    }
    return blocks, documents, authors, sections


def section_context(document: Document, section: Section | None) -> tuple[list[str], str]:
    if section is None:
        return [], "flat"
    return books_repo.resolve_section_path(document, section)


def partial_note(skipped_document_ids: list[str], label: str = "索引") -> list[str]:
    if not skipped_document_ids:
        return []
    return [
        f"{len(skipped_document_ids)} 本范围内的书{label}未就绪，已跳过；可运行 reindex 重建。"
    ]
