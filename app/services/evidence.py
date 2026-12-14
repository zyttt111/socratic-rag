"""证据服务：Span 物化、读取与 EvidencePacket 组装（DEVELOPMENT_SPEC 8.2.2、8.4、10.5）。

全项目唯一的 `spans` 写入口。调用方只能给 Block 内坐标与来源身份，
`quote_hash` 与 `exact_text` 都由本模块按 `blocks.text` 现算（CLAUDE.md 第 1 条）。
检索（M6/M7）是只读路径，不会经过这里；`read_span` 与 `POST /spans` 才会物化。
"""

from __future__ import annotations

from dataclasses import dataclass, field

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.domain.enums import DocumentStatus, SourceRole
from app.domain.models import (
    BookScope,
    EvidenceGroup,
    EvidenceItem,
    EvidencePacket,
    ReadingAnchor,
    SpanView,
)
from app.domain.spans import slice_span, text_hash, verify_span
from app.importers.base import short_digest
from app.repository import books as books_repo
from app.repository.models import Block, Document, Edition, Section, Span, Work
from app.services.errors import ServiceError

SPAN_ID_PREFIX = "span_"
MAX_PACKET_ITEMS = 32


def span_id_for(block_id: str, start: int, end: int, source_role: str) -> str:
    """确定性 Span ID：同一坐标与来源身份永远得到同一 ID（8.2.2）。"""
    return f"{SPAN_ID_PREFIX}{short_digest(block_id, str(start), str(end), source_role)}"


@dataclass
class BlockContext:
    block: Block
    document: Document
    section: Section | None
    edition: Edition | None
    work: Work | None
    section_path: list[str] = field(default_factory=list)
    section_path_source: str = "flat"

    @property
    def author_key(self) -> str:
        return (self.work.author_key or "") if self.work else ""

    @property
    def author_name(self) -> str:
        return (self.work.author or "") if self.work else ""

    @property
    def work_title(self) -> str:
        return (self.work.title or "") if self.work else ""


def load_block_context(session: Session, blocks: list[Block]) -> dict[str, BlockContext]:
    """批量装载 Block 的文档、版本、作品与章节路径。"""
    if not blocks:
        return {}
    documents = {
        document.id: document
        for document in session.query(Document)
        .filter(Document.id.in_({block.document_id for block in blocks}))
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
    sections = {
        section.id: section
        for section in session.query(Section)
        .filter(Section.id.in_({block.section_id for block in blocks}))
        .all()
    }
    out: dict[str, BlockContext] = {}
    for block in blocks:
        document = documents.get(block.document_id)
        if document is None:
            continue
        edition = editions.get(document.edition_id) if document.edition_id else None
        work = works.get(edition.work_id) if edition is not None else None
        section = sections.get(block.section_id)
        path, path_source = (
            books_repo.resolve_section_path(document, section) if section else ([], "flat")
        )
        out[block.id] = BlockContext(
            block=block,
            document=document,
            section=section,
            edition=edition,
            work=work,
            section_path=path,
            section_path_source=path_source,
        )
    return out


def require_ready_block(session: Session, block_id: str) -> tuple[Block, Document]:
    block = books_repo.get_block(session, block_id)
    if block is None:
        raise ServiceError("BLOCK_NOT_FOUND", "无法找到对应段落。", 404)
    document = session.get(Document, block.document_id)
    if document is None:
        raise ServiceError("BLOCK_NOT_FOUND", "段落所属书籍缺失。", 404)
    if document.status == DocumentStatus.DELETING.value:
        raise ServiceError("DOCUMENT_DELETING", "书籍正在删除，暂不可读取。", 409)
    if document.status != DocumentStatus.READY.value:
        raise ServiceError("DOCUMENT_NOT_READY", "书籍尚未完成导入。", 409)
    return block, document


def _integrity_error(block_id: str, start: int, end: int) -> ServiceError:
    return ServiceError(
        "SPAN_INTEGRITY_ERROR",
        "证据坐标或哈希与当前原文不一致，已拒绝返回引文。",
        409,
        {"block_id": block_id, "start": start, "end": end},
    )


def _find_by_identity(
    session: Session, block_id: str, start: int, end: int, source_role: str
) -> Span | None:
    return session.scalars(
        select(Span).where(
            Span.block_id == block_id,
            Span.start == start,
            Span.end == end,
            Span.source_role == source_role,
        )
    ).first()


def materialize_span(
    session: Session,
    *,
    block_id: str,
    start: int,
    end: int,
    source_role: str | None = None,
    created_by_run_id: str | None = None,
) -> Span:
    """校验坐标并按身份去重写入 Span；重复调用返回同一行（spec 8.2.2）。

    不 commit：调用方决定事务边界（API 在返回前 commit，工具在 Run 内 commit）。
    """
    block, _document = require_ready_block(session, block_id)
    role = source_role or block.source_role
    if role != block.source_role:
        raise ServiceError(
            "INVALID_ARGUMENTS",
            "source_role 与段落来源身份不一致。",
            422,
            {"block_id": block_id, "source_role": role, "block_source_role": block.source_role},
        )
    if start < 0 or end < 0 or start >= end or end > len(block.text):
        raise _integrity_error(block_id, start, end)

    span_id = span_id_for(block_id, start, end, role)
    existing = session.get(Span, span_id) or _find_by_identity(session, block_id, start, end, role)
    if existing is not None:
        return existing

    span = Span(
        id=span_id,
        block_id=block_id,
        start=start,
        end=end,
        quote_hash=text_hash(block.text[start:end]),
        source_role=role,
        created_by_run_id=created_by_run_id,
    )
    try:
        with session.begin_nested():
            session.add(span)
    except IntegrityError:
        existing = _find_by_identity(session, block_id, start, end, role)
        if existing is not None:
            return existing
        raise _integrity_error(block_id, start, end) from None
    return span


def span_view(session: Session, span: Span) -> SpanView:
    """读取并校验 Span；哈希不一致返回 SPAN_INTEGRITY_ERROR，不返回近似文本。"""
    block = books_repo.get_block(session, span.block_id)
    if block is None:
        raise ServiceError("SPAN_NOT_FOUND", "证据所属段落缺失。", 404)
    if not verify_span(block.text, span.start, span.end, span.quote_hash):
        raise ServiceError(
            "SPAN_INTEGRITY_ERROR",
            "原文证据与当前文本不一致，已拒绝返回引文。",
            409,
            {"span_id": span.id, "block_id": span.block_id},
        )
    document = session.get(Document, block.document_id)
    if document is None:
        raise ServiceError("SPAN_NOT_FOUND", "证据所属书籍缺失。", 404)
    if document.status == DocumentStatus.DELETING.value:
        raise ServiceError("DOCUMENT_DELETING", "书籍正在删除，暂不可读取。", 409)
    if document.status != DocumentStatus.READY.value:
        raise ServiceError("DOCUMENT_NOT_READY", "书籍尚未完成导入。", 409)
    section = books_repo.get_section(session, document.id, block.section_id)
    path, path_source = (
        books_repo.resolve_section_path(document, section) if section else ([], "flat")
    )
    try:
        exact_text = slice_span(block.text, span.start, span.end)
    except ValueError:
        raise ServiceError(
            "SPAN_INTEGRITY_ERROR",
            "原文证据坐标越界，已拒绝返回引文。",
            409,
            {"span_id": span.id, "block_id": span.block_id},
        ) from None
    return SpanView(
        span_id=span.id,
        block_id=block.id,
        document_id=document.id,
        start=span.start,
        end=span.end,
        exact_text=exact_text,
        quote_hash=span.quote_hash,
        source_role=SourceRole(span.source_role),
        section_id=block.section_id,
        section_path=path,
        section_path_source=path_source,
        source_locator=block.source_locator or {},
    )


def read_span(
    session: Session,
    *,
    span_id: str | None = None,
    block_id: str | None = None,
    start: int | None = None,
    end: int | None = None,
    source_role: str | None = None,
    created_by_run_id: str | None = None,
) -> SpanView:
    """`read_span` 工具（spec 10.5）：既有 span_id，或 block_id+start+end 物化后读取。"""
    has_coords = block_id is not None or start is not None or end is not None
    if span_id is not None and has_coords:
        existing = session.get(Span, span_id)
        if existing is None:
            raise ServiceError("SPAN_NOT_FOUND", "无法找到对应原文证据。", 404)
        if (
            block_id != existing.block_id
            or start != existing.start
            or end != existing.end
            or (source_role is not None and source_role != existing.source_role)
        ):
            raise ServiceError(
                "INVALID_ARGUMENTS",
                "span_id 与给定的坐标不一致。",
                422,
                {"span_id": span_id},
            )
        return span_view(session, existing)

    if span_id is not None:
        span = session.get(Span, span_id)
        if span is None:
            raise ServiceError("SPAN_NOT_FOUND", "无法找到对应原文证据。", 404)
        return span_view(session, span)

    if block_id is None or start is None or end is None:
        raise ServiceError(
            "INVALID_ARGUMENTS",
            "必须提供 span_id，或 block_id/start/end 三个坐标。",
            422,
        )
    span = materialize_span(
        session,
        block_id=block_id,
        start=start,
        end=end,
        source_role=source_role,
        created_by_run_id=created_by_run_id,
    )
    return span_view(session, span)


def _missing_author_coverage(
    session: Session, author_keys: list[str]
) -> dict[str, str]:
    """点名作者在书库中的覆盖度：有 ready 作品 → no_relevant_passage，否则 not_in_library。"""
    existing = set(
        session.scalars(
            select(Work.author_key)
            .join(Edition, Edition.work_id == Work.id)
            .join(Document, Document.edition_id == Edition.id)
            .where(
                Work.author_key.in_(author_keys),
                Document.status == DocumentStatus.READY.value,
            )
        ).all()
    )
    return {
        key: ("no_relevant_passage" if key in existing else "not_in_library")
        for key in author_keys
    }


def _empty_groups(
    session: Session, *, scope: BookScope, missing_author_keys: list[str]
) -> list[EvidenceGroup]:
    """无证据时的作者组：点名作者按书库覆盖度给出空组（spec 8.4）。"""
    requested = list(dict.fromkeys([*missing_author_keys, *(scope.author_keys or [])]))
    coverage = _missing_author_coverage(session, requested) if requested else {}
    return [
        EvidenceGroup(
            author_key=key,
            author_name="",
            work_ids=[],
            items=[],
            coverage=coverage.get(key, "no_relevant_passage"),
        )
        for key in requested
    ]


def build_evidence_packet(
    session: Session,
    *,
    span_ids: list[str],
    scope: BookScope,
    anchor: ReadingAnchor | None = None,
    missing_author_keys: list[str] | None = None,
) -> EvidencePacket:
    """由既有 Span 组装按作者分组的 EvidencePacket（spec 8.4）。

    只接受已存在的 Span：未知 Span 直接报错，不跳过、不新建。
    """
    truncated = len(span_ids) > MAX_PACKET_ITEMS
    selected = span_ids[:MAX_PACKET_ITEMS]
    notes: list[str] = []
    if truncated:
        notes.append(f"证据超过 {MAX_PACKET_ITEMS} 条，已按输入顺序截断。")

    spans: list[Span] = []
    for span_id in selected:
        span = session.get(Span, span_id)
        if span is None:
            raise ServiceError(
                "SPAN_NOT_FOUND", "无法找到对应原文证据。", 404, {"span_id": span_id}
            )
        spans.append(span)
    if not spans:
        groups = _empty_groups(
            session, scope=scope, missing_author_keys=list(missing_author_keys or [])
        )
        return EvidencePacket(
            anchor=anchor,
            scope=scope,
            groups=groups,
            section_context=[],
            retrieval_notes=notes,
            missing_authors=[
                group.author_key for group in groups if group.coverage == "not_in_library"
            ],
            truncated=False,
        )

    blocks = [block for block in (books_repo.get_block(session, s.block_id) for s in spans)]
    if any(block is None for block in blocks):
        raise ServiceError("SPAN_NOT_FOUND", "证据所属段落缺失。", 404)
    contexts = load_block_context(session, [block for block in blocks if block is not None])

    by_author: dict[str, list[EvidenceItem]] = {}
    author_meta: dict[str, tuple[str, set[str]]] = {}
    for span in spans:
        context = contexts.get(span.block_id)
        if context is None:
            raise ServiceError(
                "SPAN_NOT_FOUND", "证据所属书籍缺失。", 404, {"span_id": span.id}
            )
        if not verify_span(context.block.text, span.start, span.end, span.quote_hash):
            raise ServiceError(
                "SPAN_INTEGRITY_ERROR",
                "原文证据与当前文本不一致，已拒绝组装证据。",
                409,
                {"span_id": span.id, "block_id": span.block_id},
            )
        try:
            exact_text = slice_span(context.block.text, span.start, span.end)
        except ValueError:
            raise ServiceError(
                "SPAN_INTEGRITY_ERROR",
                "原文证据坐标越界，已拒绝组装证据。",
                409,
                {"span_id": span.id, "block_id": span.block_id},
            ) from None
        key = context.author_key
        item = EvidenceItem(
            span_id=span.id,
            document_id=context.document.id,
            author_key=key,
            work_title=context.work_title,
            section_path=context.section_path,
            block_id=context.block.id,
            start=span.start,
            end=span.end,
            exact_text=exact_text,
            source_role=SourceRole(span.source_role),
        )
        by_author.setdefault(key, []).append(item)
        name, work_ids = author_meta.get(key, (context.author_name, set()))
        if context.edition is not None:
            work_ids.add(context.edition.work_id)
        author_meta[key] = (name or context.author_name, work_ids)

    requested = list(dict.fromkeys([*(missing_author_keys or []), *(scope.author_keys or [])]))
    coverage = _missing_author_coverage(session, requested) if requested else {}

    ordered_keys: list[str] = []
    for key in [*requested, *by_author.keys()]:
        if key not in ordered_keys:
            ordered_keys.append(key)

    groups: list[EvidenceGroup] = []
    for key in ordered_keys:
        items = by_author.get(key, [])
        name, work_ids = author_meta.get(key, ("", set()))
        if items:
            cov = "found"
        elif key in coverage:
            cov = coverage[key]
        else:
            cov = "no_relevant_passage"
        groups.append(
            EvidenceGroup(
                author_key=key,
                author_name=name,
                work_ids=sorted(work_ids),
                items=items,
                coverage=cov,
            )
        )

    section_context: list[str] = []
    if anchor is not None:
        anchor_block = books_repo.get_block(session, anchor.block_id)
        if anchor_block is not None and anchor_block.document_id == anchor.document_id:
            anchor_context = load_block_context(session, [anchor_block]).get(anchor_block.id)
            if anchor_context is not None:
                section_context = anchor_context.section_path

    return EvidencePacket(
        anchor=anchor,
        scope=scope,
        groups=groups,
        section_context=section_context,
        retrieval_notes=notes,
        missing_authors=[group.author_key for group in groups if group.coverage == "not_in_library"],
        truncated=truncated,
    )
