"""精确检索索引维护（DEVELOPMENT_SPEC 7.4.2、14.4.1，M6）。

职责：
- 从 `blocks` 与文档元数据构建／重建 FTS5 行（同一事务，可按 document 幂等重入）；
- 维护 `exact_index_meta` 的真实状态；
- 删除文档时清理该文档的索引行。

FTS5 虚表 `search_exact_index` 不映射为 ORM；这里用 SQLAlchemy 的 text() 直接执行。
`shadow` 列由 `app.retrieval.lexical` 生成，查询端必须调用同一函数。
"""

from datetime import UTC, datetime

from sqlalchemy import text
from sqlalchemy.orm import Session

from app.domain.enums import DocumentStatus
from app.repository.models import Block, Document, Edition, ExactIndexMeta, Work
from app.retrieval import lexical

TOKENIZER = "cjk-bigram+unicode61"
INDEX_VERSION = "1"
FTS_TABLE = "search_exact_index"

_DELETE_BY_DOCUMENT = text(f"DELETE FROM {FTS_TABLE} WHERE document_id = :document_id")
_DELETE_ROW = text(f"DELETE FROM {FTS_TABLE} WHERE block_id = :block_id")
_INSERT_ROW = text(
    f"INSERT INTO {FTS_TABLE} "
    "(block_id, document_id, section_id, author_key, source_role, block_type, "
    "reading_order, shadow) "
    "VALUES (:block_id, :document_id, :section_id, :author_key, :source_role, "
    ":block_type, :reading_order, :shadow)"
)
_COUNT_BY_DOCUMENT = text(
    f"SELECT COUNT(*) FROM {FTS_TABLE} WHERE document_id = :document_id"
)


def _document_author_key(session: Session, document: Document) -> str:
    if document.edition_id is None:
        return ""
    edition = session.get(Edition, document.edition_id)
    if edition is None:
        return ""
    work = session.get(Work, edition.work_id)
    return (work.author_key if work is not None and work.author_key else "") or ""


def _sync_quality_status(session: Session, document_id: str, status: str) -> None:
    """把索引状态同步进 `documents.quality_report`，供质量报告与前端如实展示。"""
    document = session.get(Document, document_id)
    if document is None:
        return
    report = dict(document.quality_report or {})
    report["index_status"] = status
    report["exact_index_status"] = status
    document.quality_report = report


def delete_document_index(session: Session, document_id: str) -> None:
    """删除该文档全部 FTS 行与 meta 行；不提交，由调用方的事务统一提交。"""
    session.execute(_DELETE_BY_DOCUMENT, {"document_id": document_id})
    session.execute(
        text("DELETE FROM exact_index_meta WHERE document_id = :document_id"),
        {"document_id": document_id},
    )


def delete_block_index(session: Session, block_id: str) -> None:
    session.execute(_DELETE_ROW, {"block_id": block_id})


def rebuild_document_index(
    session: Session,
    document: Document,
    *,
    now: datetime | None = None,
) -> ExactIndexMeta:
    """全量重建一个文档的索引，并 upsert meta。幂等：重复调用结果一致。

    不提交；调用方负责 commit。异常由调用方捕获并标 degraded（不阻断正文）。
    """
    if document.status != DocumentStatus.READY.value:
        raise ValueError(f"document {document.id} is not ready")

    started = now or datetime.now(UTC)
    session.execute(_DELETE_BY_DOCUMENT, {"document_id": document.id})

    author_key = _document_author_key(session, document)
    blocks = session.query(Block).filter(Block.document_id == document.id).all()
    for block in blocks:
        session.execute(
            _INSERT_ROW,
            {
                "block_id": block.id,
                "document_id": document.id,
                "section_id": block.section_id or "",
                "author_key": author_key,
                "source_role": block.source_role,
                "block_type": block.block_type,
                "reading_order": block.reading_order,
                "shadow": lexical.shadow_text(block.text),
            },
        )

    finished = datetime.now(UTC)
    row_count = int(
        session.execute(_COUNT_BY_DOCUMENT, {"document_id": document.id}).scalar() or 0
    )
    meta = session.get(ExactIndexMeta, document.id)
    if meta is None:
        meta = ExactIndexMeta(document_id=document.id)
        session.add(meta)
    meta.status = "ready"
    meta.row_count = row_count
    meta.tokenizer = TOKENIZER
    meta.index_version = INDEX_VERSION
    meta.build_started_at = started
    meta.build_finished_at = finished
    meta.error_code = None
    session.flush()
    _sync_quality_status(session, document.id, "ready")
    return meta


def mark_degraded(
    session: Session,
    document_id: str,
    *,
    error_code: str,
    detail: str = "",  # noqa: ARG001 - 保留给本地日志，不落库
) -> None:
    """索引失败：meta 标 degraded，正文仍可用；错误码只记录代码。"""
    meta = session.get(ExactIndexMeta, document_id)
    if meta is None:
        meta = ExactIndexMeta(document_id=document_id)
        session.add(meta)
    meta.status = "degraded"
    meta.tokenizer = TOKENIZER
    meta.index_version = INDEX_VERSION
    meta.error_code = error_code[:64]
    meta.build_finished_at = datetime.now(UTC)
    session.flush()
    _sync_quality_status(session, document_id, "degraded")


def index_status_for(session: Session, document_id: str) -> str:
    meta = session.get(ExactIndexMeta, document_id)
    return meta.status if meta is not None else "pending"
