"""书库与阅读 API（DEVELOPMENT_SPEC 14.3、14.4 节，7.7 删除、7.8 位置）。

写操作返回明确资源；读取不依赖 FTS/向量索引。
"""

import base64
import json
import time

from fastapi import APIRouter, Depends, Query
from fastapi.responses import Response
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.orm import Session

from app.api.deps import (
    author_payload,
    block_payload,
    document_payload,
    get_session,
    position_payload,
    require_document,
    require_ready_document,
    toc_payload,
    work_payload,
)
from app.config import get_settings
from app.domain.enums import DocumentStatus
from app.domain.spans import slice_span, verify_span
from app.repository import books as books_repo
from app.repository import exact_index, vector_index
from app.retrieval import embeddings
from app.services import covers
from app.services import deletions as deletion_log
from app.services import imports as import_service
from app.services.errors import ServiceError

router = APIRouter(tags=["books"])


def _encode_work_cursor(title: str, work_id: str) -> str:
    payload = json.dumps({"t": title, "i": work_id}, ensure_ascii=False, separators=(",", ":"))
    return base64.urlsafe_b64encode(payload.encode("utf-8")).decode("ascii")


def _decode_work_cursor(cursor: str) -> tuple[str, str]:
    try:
        payload = json.loads(base64.urlsafe_b64decode(cursor.encode("ascii")))
        return str(payload["t"]), str(payload["i"])
    except (ValueError, KeyError, UnicodeDecodeError) as exc:
        raise ServiceError("INVALID_ARGUMENTS", "游标不合法。", 422) from exc


# ---------------------------------------------------------------------------
# 列表
# ---------------------------------------------------------------------------


@router.get("/works")
def list_works(
    author_key: str | None = None,
    limit: int = Query(50, ge=1, le=200),
    cursor: str | None = None,
    include_empty: bool = False,
    session: Session = Depends(get_session),  # noqa: B008
):
    decoded = _decode_work_cursor(cursor) if cursor else None
    page = books_repo.list_works_page(
        session,
        cursor=decoded,
        limit=limit,
        author_key=author_key,
        require_ready=not include_empty,
    )
    has_more = len(page) > limit
    page = page[:limit]
    ready_ids = books_repo.ready_document_ids_by_work(session)
    items = [
        work_payload(session, work, ready_ids.get(work.id, []))
        for work in page
    ]
    next_cursor = _encode_work_cursor(page[-1].title, page[-1].id) if has_more and page else None
    return {"items": items, "next_cursor": next_cursor}


@router.get("/authors")
def list_authors(
    include_empty: bool = False,
    session: Session = Depends(get_session),  # noqa: B008
):
    rows = books_repo.authors_with_counts(session, include_empty=include_empty)
    return {
        "items": [
            author_payload(author, work_count=work_count, document_count=document_count)
            for author, work_count, document_count in rows
        ]
    }


@router.get("/documents")
def list_documents(session: Session = Depends(get_session)):  # noqa: B008
    return {
        "items": [
            document_payload(session, document)
            for document in books_repo.list_documents(session)
        ]
    }


# ---------------------------------------------------------------------------
# 文档元数据、PATCH 与删除
# ---------------------------------------------------------------------------


class DocumentPatch(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: str | None = Field(default=None, min_length=1, max_length=512)
    author_name: str | None = Field(default=None, min_length=1, max_length=256)
    language: str | None = Field(default=None, min_length=1, max_length=16)
    translator: str | None = Field(default=None, max_length=256)


@router.get("/documents/{document_id}")
def read_document(document_id: str, session: Session = Depends(get_session)):  # noqa: B008
    document = require_document(session, document_id)
    return document_payload(session, document, detail=True)


@router.get("/documents/{document_id}/cover")
def read_document_cover(document_id: str, session: Session = Depends(get_session)):  # noqa: B008
    """封面以文件派生，不进数据库（spec 7.2）。无封面返回 404，前端回退占位卡。"""
    document = require_document(session, document_id)
    found = covers.cover_file(get_settings(), document)
    if found is None:
        raise ServiceError("COVER_NOT_FOUND", "这本书没有可用的封面。", 404)
    path, media_type = found
    return Response(
        content=path.read_bytes(),
        media_type=media_type,
        headers={"Cache-Control": "private, max-age=86400"},
    )


@router.patch("/documents/{document_id}")
def patch_document(
    document_id: str,
    body: DocumentPatch,
    session: Session = Depends(get_session),  # noqa: B008
):
    document = require_document(session, document_id)
    if not body.model_dump(exclude_none=True):
        raise ServiceError("INVALID_ARGUMENTS", "没有可更新的字段。", 422)
    try:
        books_repo.update_document_metadata(
            session,
            document,
            title=body.title,
            author_name=body.author_name,
            language=body.language,
            translator=body.translator,
        )
    except ValueError as exc:
        raise ServiceError("INVALID_ARGUMENTS", str(exc), 422) from exc
    session.commit()
    return document_payload(session, document, detail=True)


@router.post("/documents/{document_id}/reindex")
def reindex_document(
    document_id: str,
    session: Session = Depends(get_session),  # noqa: B008
):
    """从 blocks 全量重建索引；幂等（spec 14.4.1）。

    精确索引失败返回 500；语义索引只在配置了 Embedding 时构建，失败标 degraded
    并计入响应，不阻断精确检索与正文。
    """
    document = require_document(session, document_id)
    if document.status != DocumentStatus.READY.value:
        raise ServiceError("DOCUMENT_NOT_READY", "书籍尚未完成导入。", 409)
    try:
        meta = exact_index.rebuild_document_index(session, document)
        session.commit()
    except Exception as exc:  # noqa: BLE001 - 失败要可诊断，但不破坏正文
        session.rollback()
        exact_index.mark_degraded(session, document_id, error_code="INDEX_BUILD_FAILED")
        session.commit()
        raise ServiceError(
            "INTERNAL_ERROR", "索引重建失败，请查看本地日志。", 500, {"document_id": document_id}
        ) from exc

    semantic_status = "not_configured"
    semantic_row_count = 0
    provider = embeddings.create_embedding_provider(get_settings())
    if provider is not None:
        try:
            vector_meta = vector_index.build_document_index(
                session, document, provider,
                batch_size=get_settings().embedding_batch_size,
            )
            session.commit()
            semantic_status = vector_meta.status if vector_meta else "pending"
            semantic_row_count = vector_meta.row_count if vector_meta else 0
        except Exception:  # noqa: BLE001 - 语义失败只降级
            session.rollback()
            vector_index.mark_degraded(session, document_id, error_code="INDEX_BUILD_FAILED")
            session.commit()
            semantic_status = "degraded"
    return {
        "document_id": document.id,
        "status": meta.status,
        "row_count": meta.row_count,
        "tokenizer": meta.tokenizer,
        "rebuilt_at": meta.build_finished_at.isoformat() if meta.build_finished_at else None,
        "semantic_index_status": semantic_status,
        "semantic_row_count": semantic_row_count,
    }


@router.delete("/documents/{document_id}")
def delete_document(
    document_id: str,
    delete_source: bool = False,
    session: Session = Depends(get_session),  # noqa: B008
):
    settings = get_settings()
    log_id = f"del_{time.time_ns()}"
    document = books_repo.get_document(session, document_id)
    if document is None:
        previous = deletion_log.find_deletion(settings, document_id)
        if previous is not None:
            # 已删文档的重复删除：幂等成功，沿用首次删除的日志编号
            return {
                "document_id": document_id,
                "deleted": True,
                "source_deleted": False,
                "partial": False,
                "warnings": [],
                "already_deleted": True,
                "log_id": previous.get("log_id"),
            }
        raise ServiceError("DOCUMENT_NOT_FOUND", "无法找到对应书籍。", 404)

    was_deleting = document.status == DocumentStatus.DELETING.value
    source_path = document.source_path
    result = books_repo.delete_document_rows(session, document_id)
    if result is None and not was_deleting:
        raise ServiceError("DOCUMENT_NOT_FOUND", "无法找到对应书籍。", 404)
    deletion_log.record_deletion(settings, document_id, log_id)

    warnings: list[str] = []
    covers.delete_cover(settings, document)
    source_deleted = False
    partial = False
    if delete_source:
        ok, reason = import_service.delete_source_file(settings, source_path)
        source_deleted = ok
        if not ok:
            partial = True
            warnings.append(reason or "删除源文件失败。")

    return {
        "document_id": document_id,
        "deleted": True,
        "source_deleted": source_deleted,
        "partial": partial,
        "warnings": warnings,
        "already_deleted": was_deleting,
        "log_id": log_id,
    }


# ---------------------------------------------------------------------------
# 目录与正文
# ---------------------------------------------------------------------------


@router.get("/documents/{document_id}/toc")
def read_toc(document_id: str, session: Session = Depends(get_session)):  # noqa: B008
    document = require_ready_document(session, document_id)
    return toc_payload(document)


@router.get("/documents/{document_id}/sections/{section_id}/blocks")
def read_section_blocks(
    document_id: str,
    section_id: str,
    limit: int = Query(50, ge=1, le=200),
    cursor: int | None = None,
    session: Session = Depends(get_session),  # noqa: B008
):
    document = require_ready_document(session, document_id)
    section = books_repo.get_section(session, document_id, section_id)
    if section is None:
        raise ServiceError("SECTION_NOT_FOUND", "章节不存在或不属于该文档。", 404)
    blocks, next_cursor = books_repo.list_section_blocks(
        session, document_id, section_id, cursor=cursor, limit=limit
    )
    links = books_repo.links_for_blocks(session, [block.id for block in blocks])
    return {
        "document_id": document_id,
        "section_id": section_id,
        "section_title": section.title,
        "items": [
            block_payload(document, block, section, links.get(block.id, []))
            for block in blocks
        ],
        "next_cursor": next_cursor,
    }


@router.get("/blocks/{block_id}")
def read_block(block_id: str, session: Session = Depends(get_session)):  # noqa: B008
    block = books_repo.get_block(session, block_id)
    if block is None:
        raise ServiceError("BLOCK_NOT_FOUND", "无法找到对应段落。", 404)
    document = require_document(session, block.document_id)
    if document.status != DocumentStatus.READY.value:
        raise ServiceError("DOCUMENT_NOT_READY", "书籍尚未完成导入。", 409)
    section = books_repo.get_section(session, document.id, block.section_id)
    if section is None:
        raise ServiceError("BLOCK_NOT_FOUND", "段落所属章节缺失。", 404)
    links = books_repo.links_for_blocks(session, [block.id])
    return block_payload(document, block, section, links.get(block.id, []))


@router.get("/spans/{span_id}")
def read_span(span_id: str, session: Session = Depends(get_session)):  # noqa: B008
    span = books_repo.get_span(session, span_id)
    if span is None:
        raise ServiceError("SPAN_NOT_FOUND", "无法找到对应原文证据。", 404)
    block = books_repo.get_block(session, span.block_id)
    if block is None:
        raise ServiceError("SPAN_NOT_FOUND", "证据所属段落缺失。", 404)
    document = require_document(session, block.document_id)
    if not verify_span(block.text, span.start, span.end, span.quote_hash):
        raise ServiceError(
            "SPAN_INTEGRITY_ERROR",
            "原文证据与当前文本不一致，已拒绝返回引文。",
            409,
            {"span_id": span.id},
        )
    section = books_repo.get_section(session, document.id, block.section_id)
    path, path_source = (
        books_repo.resolve_section_path(document, section)
        if section is not None
        else ([], "flat")
    )
    return {
        "id": span.id,
        "document_id": document.id,
        "block_id": block.id,
        "start": span.start,
        "end": span.end,
        "exact_text": slice_span(block.text, span.start, span.end),
        "quote_hash": span.quote_hash,
        "source_role": span.source_role,
        "section_id": block.section_id,
        "section_path": path,
        "section_path_source": path_source,
        "source_locator": block.source_locator or {},
    }


# ---------------------------------------------------------------------------
# 阅读位置（7.8）
# ---------------------------------------------------------------------------


class PositionBody(BaseModel):
    section_id: str = Field(min_length=1)
    block_id: str = Field(min_length=1)
    selection_start: int | None = Field(default=None, ge=0)
    selection_end: int | None = Field(default=None, ge=1)
    pinned: bool = False


@router.put("/documents/{document_id}/position")
def put_position(
    document_id: str,
    body: PositionBody,
    session: Session = Depends(get_session),  # noqa: B008
):
    require_ready_document(session, document_id)
    if (body.selection_start is None) != (body.selection_end is None):
        raise ServiceError("INVALID_ARGUMENTS", "选区偏移必须同时给出或同时为空。", 422)
    block = books_repo.get_block(session, body.block_id)
    if block is None or block.document_id != document_id:
        raise ServiceError("INVALID_ARGUMENTS", "位置 Block 不属于该书。", 422)
    if block.section_id != body.section_id:
        raise ServiceError("INVALID_ARGUMENTS", "位置章节与 Block 不一致。", 422)
    if body.selection_start is not None and body.selection_end is not None:
        try:
            slice_span(block.text, body.selection_start, body.selection_end)
        except ValueError as exc:
            raise ServiceError("INVALID_ARGUMENTS", f"选区偏移不合法：{exc}", 422) from exc

    row = books_repo.upsert_position(
        session,
        document_id=document_id,
        section_id=body.section_id,
        block_id=body.block_id,
        selection_start=body.selection_start,
        selection_end=body.selection_end,
        pinned=body.pinned,
    )
    session.commit()
    return position_payload(row, block)


@router.get("/documents/{document_id}/position")
def get_position(document_id: str, session: Session = Depends(get_session)):  # noqa: B008
    require_ready_document(session, document_id)
    row = books_repo.get_position_row(session, document_id)
    if row is None:
        return Response(status_code=204)
    block = books_repo.get_block(session, row.block_id) if row.block_id else None
    if (
        block is None
        or block.document_id != document_id
        or block.section_id != row.section_id
    ):
        raise ServiceError(
            "POSITION_STALE",
            "上次阅读位置已失效，请重新定位。",
            409,
            {"block_id": row.block_id, "section_id": row.section_id},
        )
    return position_payload(row, block)
