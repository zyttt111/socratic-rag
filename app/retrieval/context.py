"""上下文工具：阅读锚点消歧、邻段读取与概念出现候选（DEVELOPMENT_SPEC 8.3、10.2、10.6、10.7）。

这些函数是 M9 Tool Runtime 的实现来源，也由 M8 的 REST 端点在确定性路径上调用：
不调用模型、不创建 Span（`read_neighbors` 返回 `span_ids: []`），只读 `ready` 文档。
"""

from __future__ import annotations

import re
from collections.abc import Iterable

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.domain.enums import BlockType, DocumentStatus
from app.domain.models import (
    AnchorCandidate,
    BookScope,
    ConceptMention,
    ConceptMentionsResult,
    ContextResolution,
    NeighborBlock,
    NeighborNote,
    NeighborResult,
    ReadingAnchor,
)
from app.repository import books as books_repo
from app.repository import notes as notes_repo
from app.repository.models import Block, Document, Edition, Note, Section, Work
from app.services import search_common
from app.services.errors import ServiceError

BODY_BLOCK_TYPES = {
    BlockType.PARAGRAPH.value,
    BlockType.HEADING.value,
    BlockType.QUOTE.value,
}
MAX_NEIGHBORS = 10
MAX_CHARS = 20_000
DEFAULT_MAX_CHARS = 12_000
MAX_ALIASES = 8
MAX_MENTIONS = 10
MAX_CONCEPT_MENTION_ROWS = 50  # 概念页出现位置（M20，D124）
NOTE_LIMIT = 20
MENTION_WINDOW = 16  # 定义/限定语境只在邻近文本内判断

_DEFINITION_CUES = ("是", "指", "所谓", "定义", "称为", "即是", "乃是", "义为", "意指")
_QUALIFICATION_CUES = ("不是", "并非", "只能", "仅仅", "只是", "唯有", "除非")


def _require_document(session: Session, document_id: str) -> Document:
    document = session.get(Document, document_id)
    if document is None:
        raise ServiceError("DOCUMENT_NOT_FOUND", "无法找到对应书籍。", 404)
    if document.status == DocumentStatus.DELETING.value:
        raise ServiceError("DOCUMENT_DELETING", "书籍正在删除，暂不可读取。", 409)
    if document.status != DocumentStatus.READY.value:
        raise ServiceError("DOCUMENT_NOT_READY", "书籍尚未完成导入。", 409)
    return document


def _anchor_from_block(
    session: Session, document: Document, block: Block, **selection: int | None
) -> ReadingAnchor:
    edition = session.get(Edition, document.edition_id) if document.edition_id else None
    work = session.get(Work, edition.work_id) if edition is not None else None
    return ReadingAnchor(
        work_id=work.id if work else "",
        edition_id=edition.id if edition else "",
        document_id=document.id,
        section_id=block.section_id,
        block_id=block.id,
        selection_start=selection.get("selection_start"),
        selection_end=selection.get("selection_end"),
    )


def _first_body_block(session: Session, document_id: str) -> Block | None:
    """第一章第一个正文 Block；优先段落，没有段落时退回章节标题。"""
    paragraph = session.scalars(
        select(Block)
        .where(Block.document_id == document_id)
        .where(Block.block_type == BlockType.PARAGRAPH.value)
        .order_by(Block.reading_order)
        .limit(1)
    ).first()
    if paragraph is not None:
        return paragraph
    return session.scalars(
        select(Block)
        .where(Block.document_id == document_id)
        .order_by(Block.reading_order)
        .limit(1)
    ).first()


def _candidate_for_block(session: Session, block: Block) -> AnchorCandidate:
    document = session.get(Document, block.document_id)
    section = books_repo.get_section(session, block.document_id, block.section_id)
    path, _ = (
        books_repo.resolve_section_path(document, section) if document and section else ([], "flat")
    )
    edition = session.get(Edition, document.edition_id) if document and document.edition_id else None
    work = session.get(Work, edition.work_id) if edition is not None else None
    return AnchorCandidate(
        work_id=work.id if work else None,
        work_title=work.title if work else None,
        document_id=block.document_id,
        section_id=block.section_id,
        block_id=block.id,
        section_path=path,
    )


def resolve_reading_context(
    session: Session,
    *,
    anchor: ReadingAnchor | None = None,
    document_id: str | None = None,
) -> ContextResolution:
    """确认阅读上下文（spec 10.2、7.8 恢复顺序）。

    - 显式 Anchor 优先，必须唯一且自洽，否则 `CONTEXT_REQUIRED`；
    - 无 Anchor 但有 `document_id` 时回退到该书最近位置；位置失效按 7.8 返回 `POSITION_STALE`；
    - 连位置都没有时落到第一章第一个正文 Block（7.8 最后一档）；
    - 无 Anchor 且无文档提示（会话模式）返回空 `document_ids` 的书库范围。
    """
    if anchor is not None:
        document = _require_document(session, anchor.document_id)
        block = books_repo.get_block(session, anchor.block_id)
        if block is None or block.document_id != anchor.document_id:
            raise ServiceError(
                "CONTEXT_REQUIRED",
                "阅读锚点指向的段落不属于该书籍，请重新选择位置。",
                409,
                {"candidates": [], "missing": ["block_id"]},
            )
        corrected = _candidate_for_block(session, block)
        if anchor.section_id != block.section_id:
            raise ServiceError(
                "CONTEXT_REQUIRED",
                "阅读锚点的章节与段落实际所属章节不一致，请确认位置。",
                409,
                {"candidates": [corrected.model_dump()], "missing": ["section_id"]},
            )
        return ContextResolution(
            resolved_anchor=_anchor_from_block(
                session,
                document,
                block,
                selection_start=anchor.selection_start,
                selection_end=anchor.selection_end,
            ),
            resolved_scope=BookScope(document_ids=[document.id]),
            candidates=[corrected],
        )

    if document_id is not None:
        document = _require_document(session, document_id)
        position = books_repo.get_position_row(session, document.id)
        if position is not None:
            block = books_repo.get_block(session, position.block_id)
            stale = block is None or block.document_id != document.id
            if not stale and block is not None and block.section_id != position.section_id:
                stale = True
            if stale or block is None:
                raise ServiceError(
                    "POSITION_STALE",
                    "上次阅读位置已失效，请重新定位。",
                    409,
                    {"document_id": document.id},
                )
            return ContextResolution(
                resolved_anchor=_anchor_from_block(
                    session,
                    document,
                    block,
                    selection_start=position.selection_start,
                    selection_end=position.selection_end,
                ),
                resolved_scope=BookScope(document_ids=[document.id]),
                candidates=[_candidate_for_block(session, block)],
            )
        first = _first_body_block(session, document.id)
        if first is not None:
            # 7.8 恢复顺序的最后一档：无位置时落到第一章第一个正文 Block。
            return ContextResolution(
                resolved_anchor=_anchor_from_block(session, document, first),
                resolved_scope=BookScope(document_ids=[document.id]),
                candidates=[_candidate_for_block(session, first)],
            )
        raise ServiceError(
            "CONTEXT_REQUIRED",
            "该书没有可用正文段落，请重新导入或选择其他书籍。",
            409,
            {"candidates": [], "missing": ["block_id"]},
        )

    return ContextResolution(resolved_anchor=None, resolved_scope=BookScope(), candidates=[])


def _validate_neighbor_args(before: int, after: int, max_chars: int) -> None:
    if not 0 <= before <= MAX_NEIGHBORS or not 0 <= after <= MAX_NEIGHBORS:
        raise ServiceError(
            "INVALID_ARGUMENTS", f"before/after 必须在 0–{MAX_NEIGHBORS} 之间。", 422
        )
    if not 1 <= max_chars <= MAX_CHARS:
        raise ServiceError(
            "INVALID_ARGUMENTS", f"max_chars 必须在 1–{MAX_CHARS} 之间。", 422
        )


def _fetch_side(
    session: Session,
    block: Block,
    *,
    direction: str,
    count: int,
) -> tuple[list[Block], bool]:
    """取相邻正文 Block；多取一条用于判断 has_more。"""
    ordering = (
        Block.reading_order.desc() if direction == "before" else Block.reading_order
    )
    statement = (
        select(Block)
        .where(Block.document_id == block.document_id)
        .where(Block.block_type.in_(BODY_BLOCK_TYPES))
        .where(Block.source_role == block.source_role)
    )
    if direction == "before":
        statement = statement.where(Block.reading_order < block.reading_order)
    else:
        statement = statement.where(Block.reading_order > block.reading_order)
    rows = list(session.scalars(statement.order_by(ordering).limit(count + 1)))
    has_more = len(rows) > count
    rows = rows[:count]
    if direction == "before":
        rows = list(reversed(rows))
    return rows, has_more


def read_neighbors(
    session: Session,
    *,
    document_id: str,
    block_id: str,
    before: int = 2,
    after: int = 3,
    include_notes: bool = True,
    max_chars: int = DEFAULT_MAX_CHARS,
) -> NeighborResult:
    """按阅读顺序扩展邻段（spec 8.3、10.6）；当前 Block 完整保留。"""
    _validate_neighbor_args(before, after, max_chars)
    document = _require_document(session, document_id)
    anchor = books_repo.get_block(session, block_id)
    if anchor is None or anchor.document_id != document.id:
        raise ServiceError("BLOCK_NOT_FOUND", "锚点段落不属于该书籍。", 404)

    prev_blocks, has_more_before = _fetch_side(
        session, anchor, direction="before", count=before
    )
    next_blocks, has_more_after = _fetch_side(
        session, anchor, direction="after", count=after
    )

    # 预算分配：当前 Block 先占满；其余按阅读距离由近及远（后段优先于同距离前段）。
    budget = max_chars - len(anchor.text)
    included_prev: list[Block] = []
    included_next: list[Block] = []
    dropped = 0
    for distance in range(1, max(before, after) + 1):
        for block, target in (
            (next_blocks[distance - 1] if distance <= len(next_blocks) else None, included_next),
            (prev_blocks[-distance] if distance <= len(prev_blocks) else None, included_prev),
        ):
            if block is None:
                continue
            if len(block.text) <= budget:
                budget -= len(block.text)
                target.append(block)
            else:
                dropped += 1

    ordered = [*included_prev, anchor, *included_next]
    truncated = bool(dropped) or budget < 0
    messages: list[str] = []
    if budget < 0:
        messages.append("当前段落超过 max_chars，已完整保留并标记截断。")
    if dropped:
        messages.append(f"{dropped} 个相邻段落因超出 max_chars 未返回。")

    section = books_repo.get_section(session, document.id, anchor.section_id)
    path, path_source = (
        books_repo.resolve_section_path(document, section) if section else ([], "flat")
    )
    blocks = [
        NeighborBlock(
            block_id=block.id,
            reading_order=block.reading_order,
            block_type=block.block_type,
            source_role=block.source_role,
            text=block.text,
            is_anchor=block.id == anchor.id,
        )
        for block in ordered
    ]

    notes: list[NeighborNote] = []
    if include_notes and ordered:
        block_ids = {block.id for block in ordered}
        rows = notes_repo.list_notes(
            session, document_id=document.id, status="active"
        )
        for note in rows:
            if note.block_id in block_ids and len(notes) < NOTE_LIMIT:
                notes.append(_note_payload(note))

    return NeighborResult(
        document_id=document.id,
        section_id=anchor.section_id,
        section_path=path,
        section_path_source=path_source,
        anchor_block_id=anchor.id,
        blocks=blocks,
        notes=notes,
        truncated=truncated,
        has_more_before=has_more_before,
        has_more_after=has_more_after,
        messages=messages,
    )


def _note_payload(note: Note) -> NeighborNote:
    return NeighborNote(
        note_id=note.id,
        block_id=note.block_id,
        note_type=note.note_type,
        origin=note.origin,
        status=note.status,
        body_md=note.body_md,
        selection_start=note.selection_start,
        selection_end=note.selection_end,
    )


def _compile_terms(concept: str, aliases: Iterable[str]) -> list[re.Pattern[str]]:
    cleaned = concept.strip()
    if not cleaned:
        raise ServiceError("INVALID_ARGUMENTS", "concept 不能为空。", 422)
    alias_list = [alias.strip() for alias in aliases if alias and alias.strip()]
    if len(alias_list) > MAX_ALIASES:
        raise ServiceError(
            "INVALID_ARGUMENTS", f"别名不能超过 {MAX_ALIASES} 个。", 422
        )
    terms = list(dict.fromkeys([cleaned, *alias_list]))
    return [re.compile(re.escape(term), re.IGNORECASE) for term in terms]


def _classify_mention(text: str, start: int, end: int, requested: str) -> str | None:
    window_start = max(0, start - MENTION_WINDOW)
    window_end = min(len(text), end + MENTION_WINDOW)
    window = text[window_start:window_end]
    after = text[end:window_end]
    before = text[window_start:start]
    has_definition = any(cue in window for cue in _DEFINITION_CUES) and any(
        cue in after for cue in _DEFINITION_CUES
    )
    has_qualification = any(cue in before for cue in _QUALIFICATION_CUES)
    if requested == "definition_candidate":
        return "definition_candidate" if has_definition else None
    if requested == "qualification":
        return "qualification" if has_qualification else None
    if has_definition:
        return "definition_candidate"
    if has_qualification:
        return "qualification"
    return "occurrence"


def find_concept_mentions(
    session: Session,
    *,
    scope: BookScope,
    concept: str,
    aliases: Iterable[str] | None = None,
    mention_kind: str = "any",
    limit: int = 8,
) -> ConceptMentionsResult:
    """概念出现候选（spec 10.7）：只读扫描，不写概念表、不建 Span。"""
    if mention_kind not in {"any", "occurrence", "definition_candidate", "qualification"}:
        raise ServiceError("INVALID_ARGUMENTS", f"未知 mention_kind：{mention_kind}", 422)
    if not 1 <= limit <= MAX_MENTIONS:
        raise ServiceError(
            "INVALID_ARGUMENTS", f"limit 必须在 1–{MAX_MENTIONS} 之间。", 422
        )
    patterns = _compile_terms(concept, aliases or [])
    documents = search_common.documents_for_scope(session, scope)
    if not documents:
        raise ServiceError("NO_EVIDENCE", "当前书库没有可用于检索的书籍。", 400)

    contexts = _document_author_context(session, documents)
    items: list[ConceptMention] = []
    truncated = False
    for document in documents:
        statement = select(Block).where(Block.document_id == document.id)
        if scope.section_id is not None:
            statement = statement.where(Block.section_id == scope.section_id)
        if scope.source_roles:
            statement = statement.where(
                Block.source_role.in_([role.value for role in scope.source_roles])
            )
        blocks = list(session.scalars(statement.order_by(Block.reading_order)))
        section_paths = _section_paths(session, document, blocks)
        for block in blocks:
            for pattern in patterns:
                for match in pattern.finditer(block.text):
                    kind = _classify_mention(
                        block.text, match.start(), match.end(), mention_kind
                    )
                    if kind is None:
                        continue
                    if len(items) >= limit:
                        truncated = True
                        break
                    items.append(
                        ConceptMention(
                            block_id=block.id,
                            document_id=document.id,
                            author_key=contexts.get(document.id, ""),
                            section_path=section_paths.get(block.section_id, []),
                            match_start=match.start(),
                            match_end=match.end(),
                            exact_text=block.text[match.start() : match.end()],
                            matched_term=match.group(0),
                            mention_kind=kind,
                        )
                    )
                if truncated:
                    break
            if truncated:
                break
        if truncated:
            break

    notes = []
    if truncated:
        notes.append(f"候选超过 {limit} 条，已截断。")
    notes.append("P0 只返回出现候选，不自动判定定义；请结合邻段原文复核。")
    return ConceptMentionsResult(
        concept=concept.strip(),
        items=items,
        truncated=truncated,
        notes=notes,
    )


def concept_mention_occurrences(
    session: Session,
    *,
    work_id: str,
    concept: str,
    aliases: Iterable[str] | None = None,
    limit: int = MAX_CONCEPT_MENTION_ROWS,
) -> tuple[list[dict], bool]:
    """概念出现位置（M20，spec 14.7，D124）：按概念名＋别名扫描所属 Work 的 ready 文档。

    只读、不写 `concept_mentions`、不物化 Span（延续 D26）；无 ready 文档或未命中返回空。
    返回 `(rows, truncated)`；每行含 block／document／章节路径与 Block 内偏移。
    """
    from app.importers.base import short_digest

    patterns = _compile_terms(concept, aliases or [])
    documents = search_common.documents_for_scope(session, BookScope(work_ids=[work_id]))
    rows: list[dict] = []
    truncated = False
    for document in documents:
        blocks = list(
            session.scalars(
                select(Block)
                .where(Block.document_id == document.id)
                .order_by(Block.reading_order)
            )
        )
        section_paths = _section_paths(session, document, blocks)
        for block in blocks:
            for pattern in patterns:
                for match in pattern.finditer(block.text):
                    if len(rows) >= limit:
                        truncated = True
                        break
                    kind = _classify_mention(
                        block.text, match.start(), match.end(), "any"
                    )
                    if kind is None:
                        continue
                    rows.append(
                        {
                            "id": f"mention_{short_digest(block.id, str(match.start()), str(match.end()))}",
                            "span_id": None,
                            "block_id": block.id,
                            "document_id": document.id,
                            "section_id": block.section_id,
                            "section_path": section_paths.get(block.section_id, []),
                            "match_start": match.start(),
                            "match_end": match.end(),
                            "exact_text": block.text[match.start() : match.end()],
                            "matched_term": match.group(0),
                            "mention_kind": kind,
                            "verification_status": "candidate",
                        }
                    )
                if truncated:
                    break
            if truncated:
                break
        if truncated:
            break
    return rows, truncated


def _document_author_context(
    session: Session, documents: list[Document]
) -> dict[str, str]:
    edition_ids = {doc.edition_id for doc in documents if doc.edition_id}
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
    out: dict[str, str] = {}
    for document in documents:
        edition = editions.get(document.edition_id) if document.edition_id else None
        work = works.get(edition.work_id) if edition is not None else None
        out[document.id] = (work.author_key or "") if work else ""
    return out


def _section_paths(
    session: Session, document: Document, blocks: list[Block]
) -> dict[str, list[str]]:
    section_ids = {block.section_id for block in blocks}
    sections = (
        {section.id: section for section in session.query(Section).filter(Section.id.in_(section_ids)).all()}
        if section_ids
        else {}
    )
    out: dict[str, list[str]] = {}
    for section_id, section in sections.items():
        path, _ = books_repo.resolve_section_path(document, section)
        out[section_id] = path
    return out
