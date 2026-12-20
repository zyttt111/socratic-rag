"""书籍库仓储层：ParsedBook 落库、作者/作品归属、读取查询与删除编排。

分层约定（DEVELOPMENT_SPEC 第 6.3、7.1、7.7、7.8 节）：
- 本模块只做事务与查询，不做 HTTP 错误映射；业务校验在 `app/services/`；
- `persist_parsed_book()` 是导入的唯一写入口，单事务完成 Work/Edition/Document/子行；
- 读取 API 不依赖 FTS/向量索引；
- `section_path` 一律由 `documents.toc_json` 推导（复用 `importers.index_plan`），
  不使用 `sections.parent_id`。
"""

import logging
from collections import defaultdict
from collections.abc import Sequence

from sqlalchemy import and_, delete, exists, func, or_, select, update
from sqlalchemy.orm import Session

from app.domain.enums import DocumentStatus, NoteStatus
from app.importers.base import (
    ParsedBook,
    TocNode,
    author_key_for,
    normalize_text,
    short_digest,
)
from app.importers.index_plan import section_path_for
from app.repository import exact_index, vector_index
from app.repository.models import (
    Author,
    Block,
    BlockLink,
    Document,
    DocumentTag,
    Edition,
    ImportJob,
    Memory,
    MemoryProposal,
    Note,
    ReadingPosition,
    Section,
    Span,
    Work,
)

AUTHOR_ID_PREFIX = "aut_"
WORK_ID_PREFIX = "work_"
EDITION_ID_PREFIX = "edition_"
LINK_ID_PREFIX = "lnk_"
POSITION_ID_PREFIX = "pos_"


def _title_key(title: str) -> str:
    """作品合并键：保守规范化 + casefold，不改标点/字符。"""
    return normalize_text(title).casefold()


def author_id_for(author_key: str) -> str:
    return f"{AUTHOR_ID_PREFIX}{short_digest(author_key)}"


def work_id_for(author_key: str, title: str) -> str:
    return f"{WORK_ID_PREFIX}{short_digest(author_key, _title_key(title))}"


def edition_id_for(work_id: str, file_hash: str) -> str:
    return f"{EDITION_ID_PREFIX}{short_digest(work_id, file_hash)}"


def position_id_for(document_id: str) -> str:
    return f"{POSITION_ID_PREFIX}{short_digest(document_id)}"


def link_id_for(source_block_id: str, target_block_id: str, link_type: str) -> str:
    return f"{LINK_ID_PREFIX}{short_digest(source_block_id, target_block_id, link_type)}"


def note_id_for(block_id: str, origin: str, created_marker: str) -> str:
    return f"note_{short_digest(block_id, origin, created_marker)}"


# ---------------------------------------------------------------------------
# 写入
# ---------------------------------------------------------------------------


def _upsert_author(
    session: Session,
    *,
    author_key: str,
    name: str,
    aliases: Sequence[str] = (),
    source: str = "opf_creator",
) -> str:
    author_id = author_id_for(author_key)
    author = session.get(Author, author_id)
    status = "fallback" if source == "fallback" else "active"
    if author is None:
        author = Author(
            id=author_id,
            canonical_name=name or author_key,
            aliases_json=list(aliases) or None,
            status=status,
        )
        session.add(author)
        session.flush()
        return author_id

    author.canonical_name = name or author.canonical_name
    merged = list(dict.fromkeys([*(author.aliases_json or []), *aliases]))
    author.aliases_json = merged or None
    if author.status == "fallback" and status == "active":
        author.status = "active"
    return author_id


def _work_for_import(
    session: Session, parsed: ParsedBook, author_id: str
) -> Work:
    work_id = work_id_for(parsed.author_key, parsed.title)
    work = session.get(Work, work_id)
    if work is None:
        work = Work(
            id=work_id,
            title=parsed.title,
            author=(parsed.author.name if parsed.author else parsed.author_key),
            author_id=author_id,
            author_key=parsed.author_key,
            language=parsed.language,
        )
        session.add(work)
        session.flush()
    else:
        # 重导入同一作品的另一版本：作者元数据以本次解析为准，work_id 不变
        work.author_id = author_id
        work.author_key = parsed.author_key
        if parsed.language:
            work.language = parsed.language
    return work


def _edition_for_import(session: Session, work: Work, parsed: ParsedBook) -> Edition:
    edition_id = edition_id_for(work.id, parsed.file_hash)
    edition = session.get(Edition, edition_id)
    if edition is None:
        edition = Edition(
            id=edition_id,
            work_id=work.id,
            translator="; ".join(parsed.contributors) or None,
            language=parsed.language,
        )
        session.add(edition)
        session.flush()
    else:
        edition.translator = "; ".join(parsed.contributors) or edition.translator
        edition.language = parsed.language or edition.language
    return edition


logger = logging.getLogger("app.repository.books")


def _quality_payload(parsed: ParsedBook, *, index_status: str | None = None) -> dict:
    report = parsed.quality.model_dump()
    # M6：精确索引状态来自 `exact_index_meta`；`index_status` 暂为兼容别名（7.4、A.6 D12）。
    status = index_status or "pending"
    report["index_status"] = status
    report["exact_index_status"] = status
    return report


def _toc_payload(parsed: ParsedBook) -> dict:
    return {
        "source": parsed.toc_source,
        "nodes": [node.model_dump(mode="json") for node in parsed.toc],
    }


def clear_document_children(session: Session, document_id: str) -> None:
    """删除派生子行（重试/重解析前调用）；DB 级联同时清理 Spans 与 BlockLinks。

    阅读位置不在此清理：旧 Block 失效时由读取 API 返回 POSITION_STALE。
    M6 起同时清理该文档的 FTS 行，避免旧 Block 命中残留（7.4.2）。
    """
    exact_index.delete_document_index(session, document_id)
    vector_index.delete_document_vectors(session, document_id)
    session.execute(delete(Block).where(Block.document_id == document_id))
    session.execute(delete(Section).where(Section.document_id == document_id))
    session.flush()


def persist_parsed_book(
    session: Session,
    parsed: ParsedBook,
    *,
    source_path: str,
    file_format: str = "epub",
    file_hash: str | None = None,
    conversion_chain: dict | None = None,
) -> Document:
    """把 ParsedBook 写入 Canonical Store；一个事务，失败由调用方回滚。

    若 `documents` 行已存在（失败重试），沿用同一 `document_id` 并重建子行。

    `file_hash` 用于 MOBI（M16，附录 A.18 D102）：Document 身份始终是**源文件**的
    SHA-256，而 `parsed` 来自转换后的 EPUB，`parsed.file_hash` 是转换产物哈希。
    不传时沿用 `parsed.file_hash`（EPUB 路径）。
    """
    if parsed.author is not None:
        author_id = _upsert_author(
            session,
            author_key=parsed.author_key,
            name=parsed.author.name,
            aliases=parsed.author.aliases,
            source=parsed.author.source,
        )
    else:
        author_id = _upsert_author(
            session, author_key=parsed.author_key, name=parsed.author_key, source="fallback"
        )

    work = _work_for_import(session, parsed, author_id)
    edition = _edition_for_import(session, work, parsed)

    document = session.get(Document, parsed.document_id)
    if document is None:
        document = Document(id=parsed.document_id)
        session.add(document)
    document.edition_id = edition.id
    document.file_hash = file_hash or parsed.file_hash
    document.file_format = file_format
    document.source_path = source_path
    document.parser_version = parsed.parser_version
    document.conversion_chain = conversion_chain
    document.quality_report = _quality_payload(parsed)
    document.toc_json = _toc_payload(parsed)
    document.status = DocumentStatus.READY.value
    session.flush()

    clear_document_children(session, document.id)

    for parsed_section in parsed.sections:
        session.add(
            Section(
                id=parsed_section.id,
                document_id=document.id,
                parent_id=None,  # TOC 分组节点只存在于 toc_json（6.3.1）
                title=parsed_section.title,
                reading_order=parsed_section.reading_order,
                source_href=parsed_section.source_href,
            )
        )
    # 显式 flush：ORM 未声明 Section/Block 之间关系，不依赖 UOW 排序，
    # 必须在插入 BlockLink 之前保证外键目标已存在。
    session.flush()

    for parsed_block in parsed.blocks:
        session.add(
            Block(
                id=parsed_block.id,
                section_id=parsed_block.section_id,
                document_id=document.id,
                text=parsed_block.text,
                text_hash=parsed_block.text_hash,
                reading_order=parsed_block.reading_order,
                block_type=parsed_block.block_type.value,
                source_role=parsed_block.source_role.value,
                source_locator=parsed_block.source_locator,
            )
        )
    session.flush()

    links = [
        link
        for link in parsed.links
        if link.external_href is None and link.target_block_id is not None
    ]
    for parsed_link in links:
        session.add(
            BlockLink(
                id=link_id_for(
                    parsed_link.source_block_id,
                    parsed_link.target_block_id,
                    parsed_link.link_type,
                ),
                source_block_id=parsed_link.source_block_id,
                target_block_id=parsed_link.target_block_id,
                link_type=parsed_link.link_type,
            )
        )

    session.flush()

    # M6：精确索引是派生数据，与正文同一事务构建；失败如实标 degraded（7.4.2）。
    try:
        exact_index.rebuild_document_index(session, document)
    except Exception:  # noqa: BLE001 - 索引失败不阻断正文
        logger.exception("exact index build failed", extra={"document_id": document.id})
        exact_index.mark_degraded(session, document.id, error_code="INDEX_BUILD_FAILED")
    document.quality_report = _quality_payload(
        parsed, index_status=exact_index.index_status_for(session, document.id)
    )

    session.flush()
    return document


# ---------------------------------------------------------------------------
# 读取
# ---------------------------------------------------------------------------


def get_document(session: Session, document_id: str) -> Document | None:
    return session.get(Document, document_id)


def list_documents(session: Session) -> list[Document]:
    return list(
        session.scalars(select(Document).order_by(Document.created_at.desc(), Document.id))
    )


def list_works(session: Session) -> list[Work]:
    return list(session.scalars(select(Work).order_by(Work.title, Work.id)))


def list_works_page(
    session: Session,
    *,
    cursor: tuple[str, str] | None,
    limit: int,
    author_key: str | None = None,
    require_ready: bool = True,
) -> list[Work]:
    """按 `(title, id)` keyset 分页；多取一条由调用方判断是否有下一页。

    `cursor` 是上一页最后一条的 `(title, id)`。不能只用 id 比较：排序键是标题，
    字符串 ID 序与标题序不一致会丢行。
    `require_ready=True` 在 SQL 层过滤无 ready 文档的孤立 Work（spec 7.7），
    避免 Python 层跳过后页长不足。
    """
    statement = select(Work).order_by(Work.title, Work.id)
    if require_ready:
        statement = statement.where(
            exists(
                select(1)
                .select_from(Edition)
                .join(Document, Document.edition_id == Edition.id)
                .where(
                    Edition.work_id == Work.id,
                    Document.status == DocumentStatus.READY.value,
                )
            )
        )
    if author_key is not None:
        statement = statement.where(Work.author_key == author_key)
    if cursor is not None:
        last_title, last_id = cursor
        statement = statement.where(
            or_(
                Work.title > last_title,
                and_(Work.title == last_title, Work.id > last_id),
            )
        )
    statement = statement.limit(limit + 1)
    return list(session.scalars(statement))


def list_works_by_author_key(session: Session, author_key: str) -> list[Work]:
    return list(
        session.scalars(
            select(Work).where(Work.author_key == author_key).order_by(Work.title, Work.id)
        )
    )


def list_authors(session: Session) -> list[Author]:
    return list(
        session.scalars(select(Author).order_by(Author.canonical_name, Author.id))
    )


def ready_document_ids_by_work(session: Session) -> dict[str, list[str]]:
    mapping: dict[str, list[str]] = defaultdict(list)
    rows = session.execute(
        select(Work.id, Document.id)
        .join(Edition, Edition.work_id == Work.id)
        .join(Document, Document.edition_id == Edition.id)
        .where(Document.status == DocumentStatus.READY.value)
    ).all()
    for work_id, document_id in rows:
        mapping[work_id].append(document_id)
    return mapping


def document_counts_by_author(
    session: Session, *, include_empty: bool = False
) -> tuple[dict[str, int], dict[str, int]]:
    """返回 (作者 → ready 文档数, 作者 → 作品数)。

    `include_empty=False` 时只统计有 ready 文档的作品，与 `/works` 的默认过滤一致；
    孤立元数据（作品全部文档已删）不出现在书库聚合里（spec 7.7）。
    """
    works = list_works(session)
    doc_counts = ready_document_ids_by_work(session)
    author_docs: dict[str, int] = defaultdict(int)
    author_works: dict[str, int] = defaultdict(int)
    for work in works:
        if not work.author_id:
            continue
        ready = len(doc_counts.get(work.id, []))
        if ready == 0 and not include_empty:
            continue
        author_works[work.author_id] += 1
        author_docs[work.author_id] += ready
    return dict(author_docs), dict(author_works)


def authors_with_counts(
    session: Session, *, include_empty: bool = False
) -> list[tuple[Author, int, int]]:
    """作者 + (ready 文档数, 作品数)；默认跳过没有任何 ready 文档的作者。"""
    doc_counts, work_counts = document_counts_by_author(session, include_empty=include_empty)
    out: list[tuple[Author, int, int]] = []
    for author in list_authors(session):
        work_count = work_counts.get(author.id, 0)
        document_count = doc_counts.get(author.id, 0)
        if not include_empty and document_count == 0:
            continue
        out.append((author, work_count, document_count))
    return out


def get_section(session: Session, document_id: str, section_id: str) -> Section | None:
    section = session.get(Section, section_id)
    if section is None or section.document_id != document_id:
        return None
    return section


def toc_nodes(document: Document) -> tuple[str, list[TocNode]]:
    payload = document.toc_json or {}
    nodes = [TocNode.model_validate(node) for node in payload.get("nodes", [])]
    return payload.get("source", "spine"), nodes


def resolve_section_path(document: Document, section: Section) -> tuple[list[str], str]:
    """按 6.3.1 推导展示路径；找不到 TOC 节点时退回 flat。"""
    if not section.source_href:
        return [section.title], "flat"
    _, nodes = toc_nodes(document)
    path = section_path_for(section.source_href, section.title, nodes)
    if not nodes or not any(node.href == section.source_href for node in _flatten(nodes)):
        return path, "flat"
    return path, "toc"


def _flatten(nodes: list[TocNode]) -> list[TocNode]:
    flat: list[TocNode] = []
    for node in nodes:
        flat.append(node)
        flat.extend(_flatten(node.children))
    return flat


def list_section_blocks(
    session: Session,
    document_id: str,
    section_id: str,
    *,
    cursor: int | None = None,
    limit: int = 50,
) -> tuple[list[Block], int | None]:
    statement = select(Block).where(
        Block.document_id == document_id, Block.section_id == section_id
    )
    if cursor is not None:
        statement = statement.where(Block.reading_order > cursor)
    statement = statement.order_by(Block.reading_order).limit(limit + 1)
    rows = list(session.scalars(statement))
    has_more = len(rows) > limit
    rows = rows[:limit]
    next_cursor = rows[-1].reading_order if has_more and rows else None
    return rows, next_cursor


def get_block(session: Session, block_id: str) -> Block | None:
    return session.get(Block, block_id)


def get_span(session: Session, span_id: str) -> Span | None:
    return session.get(Span, span_id)


def links_for_blocks(session: Session, block_ids: Sequence[str]) -> dict[str, list[BlockLink]]:
    if not block_ids:
        return {}
    rows = session.scalars(
        select(BlockLink)
        .where(BlockLink.source_block_id.in_(list(block_ids)))
        .order_by(BlockLink.source_block_id, BlockLink.link_type)
    )
    out: dict[str, list[BlockLink]] = defaultdict(list)
    for link in rows:
        out[link.source_block_id].append(link)
    return dict(out)


def work_id_for_document(session: Session, document_id: str) -> str | None:
    """按 document → edition → work 解析工作 ID；不信任客户端传值（spec 14.8）。"""
    document = session.get(Document, document_id)
    if document is None or not document.edition_id:
        return None
    edition = session.get(Edition, document.edition_id)
    return edition.work_id if edition is not None else None


def get_job(session: Session, job_id: str) -> ImportJob | None:
    return session.get(ImportJob, job_id)


def latest_job_for_document(session: Session, document_id: str) -> ImportJob | None:
    # SQLite CURRENT_TIMESTAMP 只有秒级精度，同一秒内创建的 Job 会并列；
    # id 由 time_ns 派生成递增字符串，作为确定性的次序兜底。
    return session.scalars(
        select(ImportJob)
        .where(ImportJob.document_id == document_id)
        .order_by(ImportJob.created_at.desc(), ImportJob.id.desc())
        .limit(1)
    ).first()


# ---------------------------------------------------------------------------
# 位置
# ---------------------------------------------------------------------------


def get_position_row(session: Session, document_id: str) -> ReadingPosition | None:
    return session.scalars(
        select(ReadingPosition).where(ReadingPosition.document_id == document_id)
    ).first()


def upsert_position(
    session: Session,
    *,
    document_id: str,
    section_id: str,
    block_id: str,
    selection_start: int | None,
    selection_end: int | None,
    pinned: bool,
) -> ReadingPosition:
    row = get_position_row(session, document_id)
    if row is None:
        row = ReadingPosition(
            id=position_id_for(document_id), document_id=document_id
        )
        session.add(row)
    row.section_id = section_id
    row.block_id = block_id
    row.selection_start = selection_start
    row.selection_end = selection_end
    row.pinned = pinned
    session.flush()
    return row


# ---------------------------------------------------------------------------
# 删除（spec 7.7）
# ---------------------------------------------------------------------------


def _mark_json_evidence_stale(items: list | None, span_ids: set[str]) -> tuple[list | None, bool]:
    """兼容旧字符串列表与 M15 对象列表（D94）；规则由 `app/services/memory.py` 统一。"""
    from app.services.memory import mark_evidence_stale as _mark_evidence

    return _mark_evidence(items, span_ids)


def mark_evidence_stale(session: Session, span_ids: set[str]) -> int:
    """把记忆中引用已删 Span 的证据标记为 evidence_stale；记忆本体不删除。"""
    if not span_ids:
        return 0
    changed_count = 0
    for memory in session.scalars(select(Memory)):
        evidence, changed = _mark_json_evidence_stale(memory.evidence, span_ids)
        if changed:
            memory.evidence = evidence
            changed_count += 1
    for proposal in session.scalars(select(MemoryProposal)):
        evidence, changed = _mark_json_evidence_stale(proposal.evidence, span_ids)
        if changed:
            proposal.evidence = evidence
            changed_count += 1
    return changed_count


def mark_notes_source_stale(session: Session, document_id: str) -> int:
    result = session.execute(
        update(Note)
        .where(Note.document_id == document_id, Note.status == NoteStatus.ACTIVE.value)
        .values(status=NoteStatus.SOURCE_STALE.value)
    )
    return result.rowcount or 0


def collect_span_ids(session: Session, document_id: str) -> set[str]:
    return set(
        session.scalars(
            select(Span.id).where(
                Span.block_id.in_(select(Block.id).where(Block.document_id == document_id))
            )
        )
    )


def delete_document_rows(session: Session, document_id: str) -> dict | None:
    """执行 7.7 的数据库部分：标记 deleting → 标记 stale → 删除 Document。

    返回统计；文档不存在返回 None。已处于 `deleting` 时继续完成（幂等）。
    源文件删除、索引清理由 `app.services.imports` 编排。
    """
    document = session.get(Document, document_id)
    if document is None:
        return None

    if document.status != DocumentStatus.DELETING.value:
        document.status = DocumentStatus.DELETING.value
        session.commit()

    span_ids = collect_span_ids(session, document_id)
    stale_memories = mark_evidence_stale(session, span_ids)
    stale_notes = mark_notes_source_stale(session, document_id)

    # M6：同一事务删除 FTS 行与 meta；M7：同步删除语义向量与 manifest。
    exact_index.delete_document_index(session, document_id)
    vector_index.delete_document_vectors(session, document_id)

    session.delete(document)
    session.commit()
    return {
        "stale_memories": stale_memories,
        "stale_notes": stale_notes,
        "span_count": len(span_ids),
    }


# ---------------------------------------------------------------------------
# 元数据修正（PATCH 最小子集）
# ---------------------------------------------------------------------------


def update_document_metadata(
    session: Session,
    document: Document,
    *,
    title: str | None = None,
    author_name: str | None = None,
    language: str | None = None,
    translator: str | None = None,
) -> Document:
    edition = session.get(Edition, document.edition_id)
    if edition is None:
        raise ValueError("document edition is missing")
    work = session.get(Work, edition.work_id)
    if work is None:
        raise ValueError("document work is missing")

    if title:
        work.title = normalize_text(title)

    if author_name:
        clean_name = normalize_text(author_name)
        new_key = author_key_for(clean_name)
        if new_key:
            new_author_id = _upsert_author(
                session, author_key=new_key, name=clean_name, source="user_edited"
            )
            work.author = clean_name
            work.author_key = new_key
            work.author_id = new_author_id

    if language:
        work.language = language
        edition.language = language

    if translator is not None:
        edition.translator = normalize_text(translator) or None

    session.flush()
    return document


def count_child_rows(session: Session, document_id: str) -> dict[str, int]:
    return {
        "sections": session.scalar(
            select(func.count()).select_from(Section).where(Section.document_id == document_id)
        )
        or 0,
        "blocks": session.scalar(
            select(func.count()).select_from(Block).where(Block.document_id == document_id)
        )
        or 0,
    }


def list_tags(session: Session, document_id: str) -> list[DocumentTag]:
    return list(
        session.scalars(
            select(DocumentTag).where(DocumentTag.document_id == document_id)
        )
    )
