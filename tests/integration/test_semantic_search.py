"""M7 集成测试：语义索引生命周期、语义/Hybrid 检索与降级。

使用 FakeEmbeddingProvider 注入，不访问网络；Fixture EPUB 走真实导入路径。
"""

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

from app.config import PROJECT_ROOT
from app.repository import vector_index
from app.repository.db import get_session_factory
from app.repository.models import Document
from app.retrieval import embeddings
from tests.integration.test_import_api import _import_ready

FIXTURES = PROJECT_ROOT / "tests" / "fixtures"
ENGLISH = FIXTURES / "plato_republic_jowett_excerpt.epub"
CHINESE = FIXTURES / "zhuangzi_inner_chapters_excerpt.epub"


@pytest.fixture
def api(client: TestClient, migrated_engine):  # noqa: ANN001
    return client


@pytest.fixture
def fake_provider():
    return embeddings.FakeEmbeddingProvider(dim=16)


def _build_semantic(document_id: str, provider, batch_size: int = 8) -> dict:  # noqa: ANN001
    with get_session_factory()() as session:
        document = session.get(Document, document_id)
        meta = vector_index.build_document_index(
            session, document, provider, batch_size=batch_size
        )
        session.commit()
        return {"status": meta.status, "row_count": meta.row_count}


def test_semantic_index_records_manifest(api: TestClient, fake_provider):  # noqa: ANN001
    document_id = _import_ready(api, CHINESE)["document_id"]
    result = _build_semantic(document_id, fake_provider, batch_size=4)
    assert result["status"] == "ready"
    assert result["row_count"] > 0
    with get_session_factory()() as session:
        meta = session.execute(
            text("SELECT provider, model, dim, status FROM vector_index_meta WHERE document_id=:d"),
            {"d": document_id},
        ).one()
    assert meta == ("fake", "fake-embedding", 16, "ready")


def test_semantic_index_not_configured(api: TestClient):  # noqa: ANN001
    document_id = _import_ready(api, ENGLISH)["document_id"]
    result = _build_semantic(document_id, None)
    assert result["status"] == "not_configured"
    with get_session_factory()() as session:
        error_code = session.execute(
            text("SELECT error_code FROM vector_index_meta WHERE document_id=:d"),
            {"d": document_id},
        ).scalar()
    assert error_code == "EMBEDDING_NOT_CONFIGURED"


def test_delete_document_removes_vectors(api: TestClient, fake_provider):  # noqa: ANN001
    document_id = _import_ready(api, CHINESE)["document_id"]
    _build_semantic(document_id, fake_provider)
    deleted = api.delete(f"/api/v1/documents/{document_id}")
    assert deleted.status_code == 200
    with get_session_factory()() as session:
        vectors = session.execute(
            text("SELECT COUNT(*) FROM block_embeddings WHERE document_id=:d"),
            {"d": document_id},
        ).scalar()
        meta = session.execute(
            text("SELECT COUNT(*) FROM vector_index_meta WHERE document_id=:d"),
            {"d": document_id},
        ).scalar()
    assert vectors == 0 and meta == 0


def test_semantic_api_accepts_single_cjk_query(
    api: TestClient, fake_provider, monkeypatch  # noqa: ANN001
):
    """v1.7（D52）：语义检索接受单字中文，不受 FTS bigram 单字拒绝影响。"""
    document_id = _import_ready(api, CHINESE)["document_id"]
    _build_semantic(document_id, fake_provider)
    monkeypatch.setattr(embeddings, "create_embedding_provider", lambda settings=None: fake_provider)
    response = api.post(
        "/api/v1/search/semantic",
        json={"query": "道", "scope": {"document_ids": [document_id]}},
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["mode"] == "semantic"
    assert body["query"] == "道"


def test_semantic_api_returns_whole_block_hits(
    api: TestClient, fake_provider, monkeypatch  # noqa: ANN001
):
    document_id = _import_ready(api, CHINESE)["document_id"]
    _build_semantic(document_id, fake_provider)
    monkeypatch.setattr(embeddings, "create_embedding_provider", lambda settings=None: fake_provider)
    body = api.post(
        "/api/v1/search/semantic",
        json={"query": "天籁", "scope": {"document_ids": [document_id]}, "limit": 3},
    ).json()
    assert body["mode"] == "semantic"
    assert body["items"], "语义检索应有候选"
    for hit in body["items"]:
        block = api.get(f"/api/v1/blocks/{hit['block_id']}").json()
        assert hit["match_start"] == 0 and hit["match_end"] == len(block["text"])
        assert hit["exact_text"] == block["text"]
        assert hit["semantic_rank"] is not None
        assert hit["span_id"] is None


def test_semantic_not_ready_when_unconfigured(api: TestClient, monkeypatch):  # noqa: ANN001
    document_id = _import_ready(api, CHINESE)["document_id"]
    monkeypatch.setattr(embeddings, "create_embedding_provider", lambda settings=None: None)
    response = api.post(
        "/api/v1/search/semantic", json={"query": "天籁", "scope": {"document_ids": [document_id]}}
    )
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "INDEX_NOT_READY"


def test_semantic_not_ready_when_manifest_mismatch(api: TestClient, fake_provider, monkeypatch):  # noqa: ANN001
    document_id = _import_ready(api, CHINESE)["document_id"]
    _build_semantic(document_id, fake_provider)
    other = embeddings.FakeEmbeddingProvider(dim=16, model="another-model")
    other.model = "different-model"  # 模拟模型变更
    monkeypatch.setattr(embeddings, "create_embedding_provider", lambda settings=None: other)
    response = api.post(
        "/api/v1/search/semantic", json={"query": "天籁", "scope": {"document_ids": [document_id]}}
    )
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "INDEX_NOT_READY"


def test_hybrid_degrades_to_exact_without_embedding(api: TestClient, monkeypatch):  # noqa: ANN001
    _import_ready(api, CHINESE)
    monkeypatch.setattr(embeddings, "create_embedding_provider", lambda settings=None: None)
    body = api.post("/api/v1/search/hybrid", json={"query": "天籁"}).json()
    assert body["mode"] == "exact"
    assert body["degraded_reason"] == "embedding_unavailable"
    assert body["items"]


def test_hybrid_degrades_when_semantic_index_missing(api: TestClient, fake_provider, monkeypatch):  # noqa: ANN001
    _import_ready(api, CHINESE)  # 只构建精确索引
    monkeypatch.setattr(embeddings, "create_embedding_provider", lambda settings=None: fake_provider)
    body = api.post("/api/v1/search/hybrid", json={"query": "天籁"}).json()
    assert body["mode"] == "exact"
    assert body["degraded_reason"] == "semantic_index_not_ready"


def test_hybrid_merges_both_rankers(api: TestClient, fake_provider, monkeypatch):  # noqa: ANN001
    document_id = _import_ready(api, CHINESE)["document_id"]
    _build_semantic(document_id, fake_provider)
    monkeypatch.setattr(embeddings, "create_embedding_provider", lambda settings=None: fake_provider)
    body = api.post(
        "/api/v1/search/hybrid",
        json={"query": "天籁", "scope": {"document_ids": [document_id]}, "limit": 5},
    ).json()
    assert body["mode"] == "hybrid"
    assert body["items"]
    scores = [hit["combined_score"] for hit in body["items"]]
    assert scores == sorted(scores, reverse=True)
    assert all(0.0 < score < 1.0 for score in scores)
    # 两路都参与时，至少有一条命中带 exact_rank 或 semantic_rank 来源。
    assert any(hit["exact_rank"] is not None or hit["semantic_rank"] is not None for hit in body["items"])


def test_reindex_builds_semantic_when_provider_configured(api: TestClient, fake_provider, monkeypatch):  # noqa: ANN001
    document_id = _import_ready(api, CHINESE)["document_id"]
    monkeypatch.setattr(
        "app.api.books.embeddings.create_embedding_provider",
        lambda settings=None: fake_provider,
    )
    body = api.post(f"/api/v1/documents/{document_id}/reindex").json()
    assert body["status"] == "ready"
    assert body["semantic_index_status"] == "ready"
    assert body["semantic_row_count"] > 0


# ---------------------------------------------------------------------------
# 2026-12-28 修订：Embedding 调用失败降级精确检索
# ---------------------------------------------------------------------------


class _FailingEmbeddingProvider:
    """属性与已建索引的 FakeEmbeddingProvider 一致以通过 manifest 校验，但 embed 抛错。"""

    provider = "fake"
    model = "fake-embedding"
    dim = 16

    def __init__(self) -> None:
        self.calls = 0

    def embed(self, texts: list[str]) -> list[list[float]]:
        self.calls += 1
        raise embeddings.EmbeddingError("PROVIDER_UNAVAILABLE", "embedding boom", retryable=True)


def test_semantic_and_hybrid_degrade_when_embedding_call_fails(
    api: TestClient, fake_provider, monkeypatch  # noqa: ANN001
):
    import asyncio

    from app.config import Settings
    from app.domain.models import BookScope
    from app.harness.tool_runtime import ToolRuntime
    from app.services import search as search_service

    document_id = _import_ready(api, CHINESE)["document_id"]
    _build_semantic(document_id, fake_provider)
    failing = _FailingEmbeddingProvider()

    with get_session_factory()() as session:
        scope = BookScope(document_ids=[document_id])
        semantic = search_service.search_semantic(
            session, scope=scope, query="天籁", limit=5, provider=failing
        )
        assert semantic.mode == "exact"
        assert semantic.degraded_reason == "embedding_unavailable"
        assert semantic.items
        assert any("Embedding 服务调用失败" in note for note in semantic.notes)

        hybrid = search_service.search_hybrid(
            session, scope=scope, query="天籁", limit=5, provider=failing
        )
        assert hybrid.mode == "exact"
        assert hybrid.degraded_reason == "embedding_unavailable"
        assert hybrid.items
        assert any("Embedding 服务调用失败" in note for note in hybrid.notes)

    # 经 ToolRuntime 调用 search_semantic：返回 ok=True 的降级结果而非工具失败。
    monkeypatch.setattr(embeddings, "create_embedding_provider", lambda settings=None: failing)
    with ToolRuntime(settings=Settings()) as rt:
        tool_result = asyncio.run(
            rt.execute(
                "search_semantic",
                {"scope": {"document_ids": [document_id]}, "query": "天籁", "limit": 5},
            )
        )
    assert tool_result.ok is True, tool_result.error
    assert tool_result.data["mode"] == "exact"
    assert tool_result.data["degraded_reason"] == "embedding_unavailable"
    assert tool_result.data["items"]

    # REST 语义检索端点同样返回 200 降级结果。
    body = api.post(
        "/api/v1/search/semantic",
        json={"query": "天籁", "scope": {"document_ids": [document_id]}, "limit": 5},
    )
    assert body.status_code == 200, body.text
    assert body.json()["mode"] == "exact"
    assert body.json()["degraded_reason"] == "embedding_unavailable"


def test_semantic_degraded_exact_failure_maps_to_provider_unavailable(
    api: TestClient, fake_provider  # noqa: ANN001
):
    from app.domain.models import BookScope
    from app.services import search as search_service
    from app.services.errors import ServiceError

    document_id = _import_ready(api, CHINESE)["document_id"]
    _build_semantic(document_id, fake_provider)
    failing = _FailingEmbeddingProvider()

    # 单字中文“道”语义检索合法，但精确 bigram 检索拒绝单字，降级失败应转可重试码。
    with get_session_factory()() as session, pytest.raises(ServiceError) as excinfo:
        search_service.search_semantic(
                session,
                scope=BookScope(document_ids=[document_id]),
                query="道",
                limit=5,
                provider=failing,
            )
    assert excinfo.value.code == "PROVIDER_UNAVAILABLE"
    assert excinfo.value.status_code == 503
