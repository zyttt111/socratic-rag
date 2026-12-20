"""API 公共依赖与响应组装。

- `get_session`：每请求一个 SQLAlchemy Session，写端点自行 commit；
- `require_document`：统一 404／DELETING／NOT_READY 语义（spec 14.4）；
- 序列化函数集中在此，避免各路由各自拼字段。
"""

from collections.abc import Iterator

from sqlalchemy.orm import Session

from app.config import get_settings
from app.domain.enums import DocumentStatus
from app.importers.base import TocNode, section_id_for
from app.repository import books as books_repo
from app.repository.db import get_session_factory
from app.repository.models import (
    Author,
    Block,
    BlockLink,
    Document,
    Edition,
    ImportJob,
    Section,
    Work,
)
from app.services.covers import cover_file
from app.services.errors import ServiceError


def get_session() -> Iterator[Session]:
    session = get_session_factory()()
    try:
        yield session
    finally:
        session.close()


def require_document(session: Session, document_id: str) -> Document:
    document = books_repo.get_document(session, document_id)
    if document is None:
        raise ServiceError("DOCUMENT_NOT_FOUND", "无法找到对应书籍。", 404)
    if document.status == DocumentStatus.DELETING.value:
        raise ServiceError("DOCUMENT_DELETING", "书籍正在删除，暂不可读取。", 409)
    return document


def require_ready_document(session: Session, document_id: str) -> Document:
    document = require_document(session, document_id)
    if document.status != DocumentStatus.READY.value:
        raise ServiceError("DOCUMENT_NOT_READY", "书籍尚未完成导入。", 409)
    return document


def document_context(session: Session, document: Document) -> dict:
    edition = session.get(Edition, document.edition_id) if document.edition_id else None
    work = session.get(Work, edition.work_id) if edition else None
    return {
        "work_id": work.id if work else None,
        "work_title": work.title if work else None,
        "author_key": work.author_key if work else None,
        "author_name": work.author if work else None,
        "edition_id": edition.id if edition else None,
        "translator": edition.translator if edition else None,
    }


def quality_summary(document: Document) -> dict:
    report = document.quality_report or {}
    index_status = report.get("exact_index_status") or report.get("index_status", "pending")
    return {
        "block_count": report.get("block_count", 0),
        "section_count": report.get("section_count", 0),
        "author_resolution": report.get("author_resolution"),
        "note_role_resolution": report.get("note_role_resolution"),
        "index_status": index_status,
        "exact_index_status": index_status,
        "warning_count": len(report.get("warnings") or []),
    }


def document_payload(session: Session, document: Document, *, detail: bool = False) -> dict:
    context = document_context(session, document)
    payload = {
        "id": document.id,
        **context,
        "file_format": document.file_format,
        "parser_version": document.parser_version,
        "status": document.status,
        "cover_url": (
            f"/api/v1/documents/{document.id}/cover"
            if cover_file(get_settings(), document)
            else None
        ),
        "quality": quality_summary(document),
        "created_at": document.created_at.isoformat() if document.created_at else None,
        "updated_at": document.updated_at.isoformat() if document.updated_at else None,
    }
    if detail:
        payload["file_hash"] = document.file_hash
        payload["conversion_chain"] = document.conversion_chain
        payload["quality_report"] = document.quality_report or {}
        payload["toc_source"] = (document.toc_json or {}).get("source", "spine")
    return payload


def work_payload(session: Session, work: Work, ready_ids: list[str]) -> dict:
    author = session.get(Author, work.author_id) if work.author_id else None
    return {
        "id": work.id,
        "title": work.title,
        "author": work.author,
        "author_id": work.author_id,
        "author_key": work.author_key,
        "author_status": author.status if author else None,
        "language": work.language,
        "document_count": len(ready_ids),
        "document_ids": ready_ids,
    }


def author_payload(
    author: Author, *, work_count: int, document_count: int
) -> dict:
    return {
        "id": author.id,
        "canonical_name": author.canonical_name,
        "aliases": author.aliases_json or [],
        "status": author.status,
        "work_count": work_count,
        "document_count": document_count,
    }


def block_payload(
    document: Document,
    block: Block,
    section: Section,
    links: list[BlockLink],
) -> dict:
    path, path_source = books_repo.resolve_section_path(document, section)
    return {
        "id": block.id,
        "document_id": block.document_id,
        "section_id": block.section_id,
        "section_path": path,
        "section_path_source": path_source,
        "reading_order": block.reading_order,
        "block_type": block.block_type,
        "source_role": block.source_role,
        "text": block.text,
        "source_locator": block.source_locator or {},
        "links": [
            {"link_type": link.link_type, "target_block_id": link.target_block_id}
            for link in links
        ],
    }


def toc_payload(document: Document) -> dict:
    def convert(node: TocNode) -> dict:
        return {
            "title": node.title,
            "href": node.href,
            "fragment": node.fragment,
            "order": node.order,
            "section_id": (
                section_id_for(document.id, node.href) if node.href else None
            ),
            "children": [convert(child) for child in node.children],
        }

    source, nodes = books_repo.toc_nodes(document)
    return {
        "document_id": document.id,
        "toc_source": source,
        "nodes": [convert(node) for node in nodes],
    }


def position_payload(row, block: Block | None) -> dict:  # noqa: ANN001
    return {
        "document_id": row.document_id,
        "section_id": row.section_id,
        "block_id": row.block_id,
        "selection_start": row.selection_start,
        "selection_end": row.selection_end,
        "pinned": row.pinned,
        "updated_at": row.updated_at.isoformat() if row.updated_at else None,
        "block_text": block.text if block is not None else None,
    }


def job_payload(session: Session, job: ImportJob) -> dict:
    document = (
        books_repo.get_document(session, job.document_id) if job.document_id else None
    )
    quality = None
    warnings: list[str] = []
    if document is not None:
        report = document.quality_report or {}
        quality = quality_summary(document)
        warnings = list(report.get("warnings") or [])
        if document.status == DocumentStatus.FAILED.value and job.error_code:
            warnings = []
    return {
        "job_id": job.id,
        "document_id": job.document_id,
        "status": job.status,
        "stage": job.stage,
        "progress": job.progress,
        "error_code": job.error_code,
        "error_message": _error_message(job.error_code),
        "log_id": job.id,
        "duplicate": bool(job.duplicate),
        "quality": quality,
        "warnings": warnings,
        "created_at": job.created_at.isoformat() if job.created_at else None,
        "updated_at": job.updated_at.isoformat() if job.updated_at else None,
    }


_ERROR_MESSAGES = {
    "INVALID_EPUB": "EPUB 结构不完整，无法解析。",
    "UNSUPPORTED_FORMAT": "暂不支持该文件格式，请上传 EPUB 或 MOBI。",
    "EMPTY_DOCUMENT": "书籍解析后没有任何正文段落。",
    "ZIP_PATH_TRAVERSAL": "文件包含不安全的路径，已拒绝。",
    "ZIP_LIMIT_EXCEEDED": "文件解压后超过安全上限。",
    "DUPLICATE_DOCUMENT": "该文件已在书库中。",
    "CONVERTER_UNAVAILABLE": "MOBI 转换需要 Calibre：请安装并配置 CALIBRE_CONVERTER_PATH。",
    "CONVERSION_FAILED": "MOBI 转换失败，请确认文件未损坏后重试。",
    "DRM_PROTECTED": "该文件带 DRM 保护，已拒绝导入。",
    "UPLOAD_TOO_LARGE": "上传文件超过大小上限。",
    "IMPORT_INTERRUPTED": "服务重启导致导入中断，请重试。",
    "INTERNAL_ERROR": "导入失败，请查看本地日志后重试。",
}


def _error_message(code: str | None) -> str | None:
    if not code:
        return None
    return _ERROR_MESSAGES.get(code, "导入失败，请稍后重试。")
