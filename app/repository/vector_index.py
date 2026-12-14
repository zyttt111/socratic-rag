"""语义索引维护：Embedding 批量写入、manifest 校验与删除（spec 8.2.1）。

- 每条 Block 一行向量，随 Block 级联删除；不保存文本副本；
- `vector_index_meta` 记录 provider/model/dim/parser_version；与当前配置不一致时
  服务层返回 INDEX_NOT_READY，不静默混用；
- 批量大小取 EMBEDDING_BATCH_SIZE；整批失败重试一次后标 degraded，精确检索不受影响；
- 未配置 Embedding 时 `build_document_index` 返回 not_configured，不报错。
"""

from __future__ import annotations

from datetime import UTC, datetime

from sqlalchemy import delete
from sqlalchemy.orm import Session

from app.domain.enums import DocumentStatus
from app.repository.models import (
    Block,
    BlockEmbedding,
    Document,
    Edition,
    VectorIndexMeta,
    Work,
)
from app.retrieval import embeddings as embedding_module
from app.retrieval.vector_index import (
    NumpyVectorIndex,
    VectorRecord,
    normalize,
)

INDEX_VERSION = "1"


def _author_key(session: Session, document: Document) -> str:
    if document.edition_id is None:
        return ""
    edition = session.get(Edition, document.edition_id)
    if edition is None:
        return ""
    work = session.get(Work, edition.work_id)
    return (work.author_key if work is not None and work.author_key else "") or ""


def _manifest_matches(meta: VectorIndexMeta | None, provider: embedding_module.EmbeddingProvider) -> bool:
    if meta is None or meta.status != "ready":
        return False
    return meta.provider == provider.provider and meta.model == provider.model and meta.dim == provider.dim


def delete_document_vectors(session: Session, document_id: str) -> None:
    session.execute(delete(BlockEmbedding).where(BlockEmbedding.document_id == document_id))
    session.execute(
        delete(VectorIndexMeta).where(VectorIndexMeta.document_id == document_id)
    )
    session.flush()


def _batch(items: list, size: int) -> list[list]:
    return [items[i : i + size] for i in range(0, len(items), size)]


def build_document_index(
    session: Session,
    document: Document,
    provider: embedding_module.EmbeddingProvider | None,
    *,
    batch_size: int = 64,
    now: datetime | None = None,
) -> VectorIndexMeta | None:
    """全量重建一个文档的语义索引；未配置 Embedding 时返回 None 并标 not_configured。

    不提交；调用方负责 commit。异常由调用方捕获并标 degraded（不阻断正文）。
    """
    meta = session.get(VectorIndexMeta, document.id)
    if provider is None:
        if meta is None:
            meta = VectorIndexMeta(document_id=document.id)
            session.add(meta)
        meta.status = "not_configured"
        meta.error_code = "EMBEDDING_NOT_CONFIGURED"
        meta.build_finished_at = datetime.now(UTC)
        session.flush()
        return meta

    if document.status != DocumentStatus.READY.value:
        raise ValueError(f"document {document.id} is not ready")

    started = now or datetime.now(UTC)
    session.execute(delete(BlockEmbedding).where(BlockEmbedding.document_id == document.id))
    blocks = (
        session.query(Block)
        .filter(Block.document_id == document.id)
        .order_by(Block.reading_order)
        .all()
    )
    author_key = _author_key(session, document)
    index = NumpyVectorIndex(session)
    for chunk in _batch(blocks, batch_size):
        try:
            vectors = provider.embed([block.text for block in chunk])
        except embedding_module.EmbeddingError:
            raise
        records = [
            VectorRecord(
                block_id=block.id,
                document_id=document.id,
                section_id=block.section_id,
                author_key=author_key,
                source_role=block.source_role,
                block_type=block.block_type,
                reading_order=block.reading_order,
                embedding=normalize(vector),
                provider=provider.provider,
                model=provider.model,
                index_version=INDEX_VERSION,
            )
            for block, vector in zip(chunk, vectors, strict=True)
        ]
        index.add(records)

    if meta is None:
        meta = VectorIndexMeta(document_id=document.id)
        session.add(meta)
    meta.provider = provider.provider
    meta.model = provider.model
    meta.dim = provider.dim
    meta.index_version = INDEX_VERSION
    meta.parser_version = document.parser_version
    meta.status = "ready"
    meta.row_count = len(blocks)
    meta.build_started_at = started
    meta.build_finished_at = datetime.now(UTC)
    meta.error_code = None
    session.flush()
    return meta


def mark_degraded(session: Session, document_id: str, *, error_code: str) -> None:
    meta = session.get(VectorIndexMeta, document_id)
    if meta is None:
        meta = VectorIndexMeta(document_id=document_id)
        session.add(meta)
    meta.status = "degraded"
    meta.error_code = error_code[:64]
    meta.build_finished_at = datetime.now(UTC)
    session.flush()


def semantic_index_status_for(
    session: Session,
    document_id: str,
    provider: embedding_module.EmbeddingProvider | None = None,
) -> str:
    if provider is None:
        meta = session.get(VectorIndexMeta, document_id)
        return meta.status if meta is not None else "not_configured"
    meta = session.get(VectorIndexMeta, document_id)
    return "ready" if _manifest_matches(meta, provider) else (meta.status if meta else "pending")
