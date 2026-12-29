"""检索服务：精确（M6）与语义／Hybrid（M7），共享范围解析与切片基础件。

- 精确检索只读 FTS，返回候选区间与后端切片；
- 语义检索走 Embedding + numpy cosine，命中默认整 Block；
- Hybrid 用 RRF（`RETRIEVAL_RRF_K`）合并两路；Embedding 不可用时降级 Exact 并标注，
  不谎称 Hybrid 成功（spec 8.2.1、A.7 D18）；
- 所有 `exact_text` 都由 Repository 按坐标切片，影子/向量文本不生成引文。
"""

from __future__ import annotations

import unicodedata
from dataclasses import dataclass

import numpy as np
from sqlalchemy.orm import Session

from app.config import Settings, get_settings
from app.domain.models import BookScope, ExactSearchResult, RetrievalHit, SearchResult
from app.domain.spans import slice_span
from app.repository.models import VectorIndexMeta
from app.retrieval import embeddings as embedding_module
from app.retrieval import lexical
from app.retrieval.vector_index import NumpyVectorIndex, VectorHit
from app.services import search_common
from app.services.errors import ServiceError
from app.services.search_common import MAX_LIMIT

EXACT_FETCH_FACTOR = 2


@dataclass
class _Interval:
    start: int
    end: int
    matched_terms: list[str]


def _validate_limit(limit: int) -> None:
    if not 1 <= limit <= MAX_LIMIT:
        raise ServiceError(
            "INVALID_ARGUMENTS", f"limit 必须在 1–{MAX_LIMIT} 之间。", 422, {"limit": limit}
        )


def _compile(query: str) -> lexical.CompiledQuery:
    try:
        compiled = lexical.compile_query(query)
    except lexical.QueryTooComplexError as exc:
        raise ServiceError("INVALID_ARGUMENTS", str(exc), 422) from exc
    if compiled.is_empty:
        raise ServiceError("INVALID_ARGUMENTS", "查询不能为空。", 422)
    return compiled


def _semantic_query(query: str) -> str:
    """语义检索的查询归一化：不经过 FTS bigram 词法。

    单字中文（“仁”“道”）在语义检索里是合法输入；`compile_query` 的单字拒绝
    只属于 bigram 精确检索（v1.7，D52）。这里只做去空白、NFKC 与长度上限。
    """
    cleaned = unicodedata.normalize("NFKC", query.strip())
    if not cleaned:
        raise ServiceError("INVALID_ARGUMENTS", "查询不能为空。", 422)
    if len(cleaned) > lexical.MAX_QUERY_CHARS:
        raise ServiceError(
            "INVALID_ARGUMENTS",
            f"查询超过 {lexical.MAX_QUERY_CHARS} 字符上限。",
            422,
        )
    return cleaned


# 【检索结果组装】所有 search 工具返回的 hit 里 span_id 一律是 None！因为检索命中的是 Block/区间，还没物化成证据；
# exact_text 是从原 Block 按坐标切出来的，提醒模型要引用必须先调 read_span。
def _assemble(
    session: Session,
    *,
    ordered_block_ids: list[str],
    intervals: dict[str, _Interval],
    exact_ranks: dict[str, int],
    semantic_ranks: dict[str, int],
    combined_scores: dict[str, float],
) -> list[RetrievalHit]:
    """把候选按给定顺序组装为 RetrievalHit；`exact_text` 一律从原文切片。"""
    blocks, documents, authors, sections = search_common.load_hit_context(
        session, ordered_block_ids
    )
    items: list[RetrievalHit] = []
    for block_id in ordered_block_ids:
        block = blocks.get(block_id)
        document = documents.get(block.document_id) if block is not None else None
        if block is None or document is None:
            continue
        interval = intervals.get(block_id)
        if interval is None:
            # 语义命中默认整 Block；空文本 Block 不产生引文。
            if not block.text:
                continue
            interval = _Interval(0, len(block.text), [])
        if interval.start >= interval.end:
            continue
        path, path_source = search_common.section_context(document, sections.get(block.section_id))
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
                match_start=interval.start,
                match_end=interval.end,
                exact_text=slice_span(block.text, interval.start, interval.end),
                exact_rank=exact_ranks.get(block_id),
                semantic_rank=semantic_ranks.get(block_id),
                combined_score=combined_scores.get(block_id, 0.0),
                matched_terms=interval.matched_terms,
            )
        )
    return items


# 【过取（over-fetch）】FTS 先多取 EXACT_FETCH_FACTOR=2 倍的候选，防止过滤无效块或坐标映射失败后凑不够用户要的 limit。
def _exact_candidates(
    session: Session,
    scope: BookScope,
    compiled: lexical.CompiledQuery,
    limit: int,
    exclude_block_ids: list[str] | None = None,
) -> tuple[search_common.ScopeResolution, list[RetrievalHit]]:
    resolution = search_common.resolve_scope(session, scope)
    roles = search_common.visible_roles(scope)
    # 过取一倍：个别索引行可能对应已失效 Block，跳过时仍尽量凑满 limit。
    fetch_limit = min(limit * EXACT_FETCH_FACTOR, max(limit, EXACT_FETCH_FACTOR * MAX_LIMIT))
    rows = search_common.fts_candidates(
        session,
        match_expression=compiled.match_expression,
        document_ids=resolution.document_ids,
        section_id=scope.section_id,
        source_roles=roles,
        limit=fetch_limit,
    )
    blocks, _, _, _ = search_common.load_hit_context(session, [block_id for block_id, _ in rows])
    excluded = set(exclude_block_ids or [])
    ordered_ids: list[str] = []
    intervals: dict[str, _Interval] = {}
    exact_ranks: dict[str, int] = {}
    for block_id, _score in rows:
        block = blocks.get(block_id)
        if block is None or block_id in excluded:
            continue
        interval = search_common.match_interval(block.text, compiled.tokens)
        if interval is None:
            continue
        start, end, matched_terms = interval
        ordered_ids.append(block_id)
        intervals[block_id] = _Interval(start, end, matched_terms)
        exact_ranks[block_id] = len(ordered_ids)
    items = _assemble(
        session,
        ordered_block_ids=ordered_ids[:limit],
        intervals=intervals,
        exact_ranks=exact_ranks,
        semantic_ranks={},
        combined_scores={block_id: 1.0 / rank for block_id, rank in exact_ranks.items()},
    )
    return resolution, items


def search_exact(
    session: Session,
    *,
    scope: BookScope,
    query: str,
    limit: int,
    exclude_block_ids: list[str] | None = None,
) -> ExactSearchResult:
    """M6 精确检索：返回已验证的候选区间，不持久化 Span。"""
    _validate_limit(limit)
    compiled = _compile(query)
    resolution, items = _exact_candidates(session, scope, compiled, limit, exclude_block_ids)
    return ExactSearchResult(
        query=compiled.query,
        items=items,
        partial_index=bool(resolution.skipped_document_ids),
        skipped_document_ids=resolution.skipped_document_ids,
        notes=search_common.partial_note(resolution.skipped_document_ids),
    )


# 【模型一致性护栏】只有向量索引 manifest 里记录的 provider/model/dim 与当前配置的 Embedding 完全一致且 status=ready，
# 才允许语义检索！换过 Embedding 模型或维度后旧向量直接拒用（向量空间不同，强行算余弦相似度毫无意义）。
def _semantic_scope(
    session: Session,
    scope: BookScope,
    provider: embedding_module.EmbeddingProvider,
    *,
    allow_empty: bool = False,
) -> search_common.ScopeResolution:
    """语义范围：只保留 manifest 与当前配置一致、status=ready 的文档。

    `allow_empty=True` 时（Hybrid 内部）不抛 INDEX_NOT_READY，由调用方决定降级；
    独立语义检索保持 409 语义。
    """
    documents = search_common.documents_for_scope(session, scope)
    if not documents:
        raise ServiceError("NO_EVIDENCE", "当前书库没有可用于检索的书籍。", 400)
    document_ids = [document.id for document in documents]
    metas = {
        meta.document_id: meta
        for meta in session.query(VectorIndexMeta)
        .filter(VectorIndexMeta.document_id.in_(document_ids))
        .all()
    }
    ready: list[str] = []
    for doc_id in document_ids:
        meta = metas.get(doc_id)
        if (
            meta is not None
            and meta.status == "ready"
            and meta.provider == provider.provider
            and meta.model == provider.model
            and meta.dim == provider.dim
        ):
            ready.append(doc_id)
    skipped = [doc_id for doc_id in document_ids if doc_id not in ready]
    if not ready and not allow_empty:
        raise ServiceError(
            "INDEX_NOT_READY",
            "语义索引尚未建立或与当前模型不一致，请先重建索引。",
            409,
            {"document_ids": document_ids},
        )
    return search_common.ScopeResolution(document_ids=ready, skipped_document_ids=skipped)


def _semantic_scope_partial(
    session: Session, scope: BookScope, provider: embedding_module.EmbeddingProvider
) -> search_common.ScopeResolution:
    return _semantic_scope(session, scope, provider, allow_empty=True)


# 【降级结果包装】当语义检索不可用（Embedding 服务挂了/索引未就绪）时降级走精确检索，返回 mode='exact' 和 degraded_reason，
# 明确告诉调用方“这次是降级结果”，绝不假装自己是语义检索结果。
def _exact_degraded_result(exact: ExactSearchResult, *, note: str) -> SearchResult:
    """Embedding 不可用时把精确检索结果包装为降级响应，绝不标成 hybrid/semantic 成功。"""
    return SearchResult(
        query=exact.query,
        mode="exact",
        items=exact.items,
        partial_index=exact.partial_index,
        skipped_document_ids=exact.skipped_document_ids,
        degraded_reason="embedding_unavailable",
        notes=exact.notes + [note],
    )


def _semantic_hits(
    session: Session,
    scope: BookScope,
    query: str,
    limit: int,
    provider: embedding_module.EmbeddingProvider,
    exclude_block_ids: list[str] | None = None,
) -> tuple[search_common.ScopeResolution, list[VectorHit]]:
    resolution = _semantic_scope(session, scope, provider)
    hits = _semantic_hits_for(
        session, scope, query, limit, provider, resolution.document_ids, exclude_block_ids
    )
    return resolution, hits


def _semantic_hits_for(
    session: Session,
    scope: BookScope,
    query: str,
    limit: int,
    provider: embedding_module.EmbeddingProvider,
    document_ids: list[str],
    exclude_block_ids: list[str] | None = None,
) -> list[VectorHit]:
    query_vector = np.asarray(provider.embed([query])[0], dtype=np.float32)
    return NumpyVectorIndex(session).search(
        query_vector,
        document_ids=document_ids,
        limit=limit,
        exclude_block_ids=exclude_block_ids,
        section_id=scope.section_id,
        source_roles=search_common.visible_roles(scope),
    )


def search_semantic(
    session: Session,
    *,
    scope: BookScope,
    query: str,
    limit: int,
    provider: embedding_module.EmbeddingProvider | None = None,
    exclude_block_ids: list[str] | None = None,
) -> SearchResult:
    """M7 语义检索：整 Block 命中，`exact_text` 仍由原文切片。

    查询只做归一化，不做 FTS 分词；单字中文查询合法（v1.7，D52）。
    """
    _validate_limit(limit)
    cleaned = _semantic_query(query)
    provider = provider or embedding_module.create_embedding_provider()
    if provider is None:
        raise ServiceError(
            "INDEX_NOT_READY", "Embedding 未配置，语义检索不可用。", 409
        )
    try:
        resolution, vector_hits = _semantic_hits(
            session, scope, cleaned, limit, provider, exclude_block_ids
        )
    except embedding_module.EmbeddingError:
        # 仅捕获 Embedding 服务调用失败；索引未就绪/范围错误等 ServiceError 原样抛出。
        try:
            exact = search_exact(
                session,
                scope=scope,
                query=cleaned,
                limit=limit,
                exclude_block_ids=exclude_block_ids,
            )
        except ServiceError as exc:
            raise ServiceError(
                "PROVIDER_UNAVAILABLE",
                "Embedding 服务调用失败且精确检索降级不可用。",
                503,
            ) from exc
        return _exact_degraded_result(
            exact, note="Embedding 服务调用失败，已降级为精确检索；未使用语义召回。"
        )
    semantic_ranks = {hit.block_id: rank + 1 for rank, hit in enumerate(vector_hits)}
    items = _assemble(
        session,
        ordered_block_ids=[hit.block_id for hit in vector_hits],
        intervals={},
        exact_ranks={},
        semantic_ranks=semantic_ranks,
        combined_scores={hit.block_id: hit.score for hit in vector_hits},
    )
    return SearchResult(
        query=cleaned,
        mode="semantic",
        items=items,
        partial_index=bool(resolution.skipped_document_ids),
        skipped_document_ids=resolution.skipped_document_ids,
        notes=search_common.partial_note(resolution.skipped_document_ids, "语义索引"),
    )


# 【RRF 倒数排名融合】公式 score(d) = sum(1 / (k + rank_i))，rank 从 1 开始，k 默认 60。
# 为什么不用原始分数直接相加？BM25 分数可能是十几分，cosine 相似度在 0~1 之间，量纲完全不同没法直接比；
# RRF 只看“在各自榜单里排第几”，天然免疫量纲差异。排得越靠前贡献越大，两路都靠前的文档总分最高。
def _rrf_merge(
    exact_items: list[RetrievalHit],
    semantic_items: list[RetrievalHit],
    k: int,
) -> tuple[dict[str, float], dict[str, int], dict[str, int]]:
    fused: dict[str, float] = {}
    exact_ranks: dict[str, int] = {}
    semantic_ranks: dict[str, int] = {}
    for item in exact_items:
        if item.exact_rank is None:
            continue
        exact_ranks[item.block_id] = item.exact_rank
        fused[item.block_id] = fused.get(item.block_id, 0.0) + 1.0 / (k + item.exact_rank)
    for item in semantic_items:
        if item.semantic_rank is None:
            continue
        semantic_ranks[item.block_id] = item.semantic_rank
        fused[item.block_id] = fused.get(item.block_id, 0.0) + 1.0 / (k + item.semantic_rank)
    return fused, exact_ranks, semantic_ranks


# 【混合检索】精确路用 CJK bigram 编译后的关键词查询，语义路用 NFKC 归一化后的自然语言原句（给 Embedding 吃自然语言更准）。
# 降级矩阵：没配置 Embedding -> 降级精确（embedding_unavailable）；向量索引未就绪 -> 降级精确（semantic_index_not_ready）；
# 查询向量化接口报错 -> 降级精确（embedding_unavailable）。
def search_hybrid(
    session: Session,
    *,
    scope: BookScope,
    query: str,
    limit: int,
    provider: embedding_module.EmbeddingProvider | None = None,
    settings: Settings | None = None,
) -> SearchResult:
    """M7 Hybrid：RRF 合并；Embedding 不可用时降级 Exact 并标注。"""
    _validate_limit(limit)
    settings = settings or get_settings()
    compiled = _compile(query)
    # 语义一路用归一化查询，不走 FTS 词法（v1.7，D52）；精确一路仍用 compiled。
    cleaned_query = _semantic_query(query)
    provider = provider if provider is not None else embedding_module.create_embedding_provider()
    if provider is None:
        exact = search_exact(session, scope=scope, query=compiled.query, limit=limit)
        return _exact_degraded_result(
            exact, note="Embedding 未配置，已降级为精确检索；未使用语义召回。"
        )

    exact_resolution, exact_items = _exact_candidates(session, scope, compiled, limit)
    semantic_resolution = _semantic_scope_partial(session, scope, provider)
    if not semantic_resolution.document_ids:
        return SearchResult(
            query=compiled.query,
            mode="exact",
            items=exact_items,
            partial_index=bool(exact_resolution.skipped_document_ids),
            skipped_document_ids=exact_resolution.skipped_document_ids,
            degraded_reason="semantic_index_not_ready",
            notes=search_common.partial_note(exact_resolution.skipped_document_ids)
            + ["语义索引未就绪，已降级为精确检索；未使用语义召回。"],
        )
    try:
        semantic_hits = _semantic_hits_for(
            session, scope, cleaned_query, limit, provider, semantic_resolution.document_ids
        )
    except embedding_module.EmbeddingError:
        exact = ExactSearchResult(
            query=compiled.query,
            items=exact_items,
            partial_index=bool(exact_resolution.skipped_document_ids),
            skipped_document_ids=exact_resolution.skipped_document_ids,
            notes=search_common.partial_note(exact_resolution.skipped_document_ids),
        )
        return _exact_degraded_result(
            exact, note="Embedding 服务调用失败，已降级为精确检索；未使用语义召回。"
        )

    semantic_ranks = {hit.block_id: rank + 1 for rank, hit in enumerate(semantic_hits)}
    semantic_items = _assemble(
        session,
        ordered_block_ids=[hit.block_id for hit in semantic_hits],
        intervals={},
        exact_ranks={},
        semantic_ranks=semantic_ranks,
        combined_scores={hit.block_id: hit.score for hit in semantic_hits},
    )
    fused, exact_ranks, semantic_ranks_all = _rrf_merge(
        exact_items, semantic_items, max(settings.retrieval_rrf_k, 1)
    )
    ordered = sorted(fused.items(), key=lambda entry: entry[1], reverse=True)[:limit]
    # 精确命中保留原匹配区间；仅语义命中按整 Block。
    intervals = {
        item.block_id: _Interval(item.match_start, item.match_end, item.matched_terms)
        for item in exact_items
    }
    items = _assemble(
        session,
        ordered_block_ids=[block_id for block_id, _ in ordered],
        intervals=intervals,
        exact_ranks=exact_ranks,
        semantic_ranks=semantic_ranks_all,
        combined_scores=fused,
    )
    skipped = sorted(
        set(exact_resolution.skipped_document_ids) | set(semantic_resolution.skipped_document_ids)
    )
    notes: list[str] = []
    if exact_resolution.skipped_document_ids:
        notes += search_common.partial_note(exact_resolution.skipped_document_ids, "精确索引")
    if semantic_resolution.skipped_document_ids:
        notes += search_common.partial_note(semantic_resolution.skipped_document_ids, "语义索引")
    return SearchResult(
        query=compiled.query,
        mode="hybrid",
        items=items,
        partial_index=bool(skipped),
        skipped_document_ids=skipped,
        notes=notes,
    )
