"""向量索引：Protocol 与 numpy 暴力 cosine 适配器（spec 8.2.1、A.2、A.7 D15）。

- 向量以 float32 小端字节存储在 `block_embeddings`，文本不重复保存；
- 范围过滤先由 Repository 固定为文档 ID 列表，索引层不猜测范围；
- 默认 numpy 暴力检索；万级 Block 足够，`sqlite-vec` 只能作为可选后端；
- 删除向量记录后，精确检索与正文读取完全不受影响。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol

import numpy as np
from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from app.repository.models import BlockEmbedding


@dataclass(frozen=True)
class VectorRecord:
    block_id: str
    document_id: str
    section_id: str | None
    author_key: str
    source_role: str
    block_type: str
    reading_order: int
    embedding: np.ndarray  # float32，已归一化
    provider: str = ""
    model: str = ""
    index_version: str = "1"


@dataclass(frozen=True)
class VectorHit:
    block_id: str
    document_id: str
    score: float  # cosine 相似度，越大越相关


class VectorIndex(Protocol):
    def add(self, records: list[VectorRecord]) -> None: ...
    def search(
        self,
        query: np.ndarray,
        *,
        document_ids: list[str],
        limit: int,
        exclude_block_ids: list[str] | None = None,
        section_id: str | None = None,
        source_roles: list[str] | None = None,
    ) -> list[VectorHit]: ...
    def delete_document(self, document_id: str) -> None: ...


def encode_vector(vector: np.ndarray) -> bytes:
    return np.asarray(vector, dtype=np.float32).tobytes()


def decode_vector(payload: bytes) -> np.ndarray:
    return np.frombuffer(payload, dtype=np.float32)


def normalize(vector: np.ndarray) -> np.ndarray:
    vector = np.asarray(vector, dtype=np.float32)
    norm = float(np.linalg.norm(vector)) or 1.0
    return vector / norm


class NumpyVectorIndex:
    """默认适配器：从 SQLite 读取范围内的向量，numpy 批量 cosine。"""

    def __init__(self, session: Session):
        self._session = session

    def add(self, records: list[VectorRecord]) -> None:
        for record in records:
            self._session.add(
                BlockEmbedding(
                    block_id=record.block_id,
                    document_id=record.document_id,
                    section_id=record.section_id,
                    author_key=record.author_key,
                    source_role=record.source_role,
                    block_type=record.block_type,
                    reading_order=record.reading_order,
                    provider=record.provider,
                    model=record.model,
                    dim=record.embedding.shape[0],
                    index_version=record.index_version,
                    embedding=encode_vector(record.embedding),
                )
            )
        self._session.flush()

    def delete_document(self, document_id: str) -> None:
        self._session.execute(
            delete(BlockEmbedding).where(BlockEmbedding.document_id == document_id)
        )
        self._session.flush()

    def search(
        self,
        query: np.ndarray,
        *,
        document_ids: list[str],
        limit: int,
        exclude_block_ids: list[str] | None = None,
        section_id: str | None = None,
        source_roles: list[str] | None = None,
    ) -> list[VectorHit]:
        if not document_ids or limit <= 0:
            return []
        statement = select(
            BlockEmbedding.block_id,
            BlockEmbedding.document_id,
            BlockEmbedding.embedding,
        ).where(BlockEmbedding.document_id.in_(document_ids))
        if section_id is not None:
            statement = statement.where(BlockEmbedding.section_id == section_id)
        if source_roles:
            statement = statement.where(BlockEmbedding.source_role.in_(source_roles))
        if exclude_block_ids:
            statement = statement.where(BlockEmbedding.block_id.notin_(exclude_block_ids))
        rows = self._session.execute(statement).all()
        if not rows:
            return []

        query_vector = normalize(query)
        matrix = np.stack([decode_vector(row[2]) for row in rows])
        # 向量写入时已归一化；为稳妥再按行归一，避免外部导入的脏数据。
        norms = np.linalg.norm(matrix, axis=1, keepdims=True)
        norms[norms == 0.0] = 1.0
        scores = (matrix / norms) @ query_vector
        order = np.argsort(-scores)[:limit]
        return [
            VectorHit(
                block_id=rows[int(index)][0],
                document_id=rows[int(index)][1],
                score=float(scores[int(index)]),
            )
            for index in order
        ]
