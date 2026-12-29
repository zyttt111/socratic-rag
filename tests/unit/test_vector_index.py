"""M7 离线测试：Embedding Provider、numpy 向量索引与语义索引维护。

不访问网络；OpenAI 兼容 Provider 的响应解析用 httpx.MockTransport 模拟。
"""

import numpy as np
import pytest

from app.config import Settings
from app.domain.enums import DocumentStatus
from app.retrieval import embeddings
from app.retrieval.vector_index import (
    NumpyVectorIndex,
    VectorRecord,
    decode_vector,
    encode_vector,
    normalize,
)


def test_fake_provider_is_deterministic_and_records_batches():
    provider = embeddings.FakeEmbeddingProvider(dim=8)
    first = provider.embed(["先验", "唯心"])
    second = provider.embed(["先验", "唯心"])
    assert first == second
    assert provider.calls == [2, 2]
    assert len(first[0]) == 8
    norm = sum(value * value for value in first[0]) ** 0.5
    assert norm == pytest.approx(1.0)


def test_create_provider_returns_none_without_config():
    assert embeddings.create_embedding_provider(Settings(embedding_provider="", embedding_model="")) is None


def test_create_provider_uses_openai_compatible_settings():
    settings = Settings(
        embedding_provider="openai",
        embedding_model="text-embedding-3-small",
        embedding_api_key="sk-test",
        embedding_base_url="http://localhost:11434/v1",
        embedding_dim=4,
    )
    provider = embeddings.create_embedding_provider(settings)
    assert provider is not None
    assert provider.base_url == "http://localhost:11434/v1"
    assert provider.model == "text-embedding-3-small"
    assert provider.dim == 4


def test_openai_provider_parses_mock_response(monkeypatch):  # noqa: ANN001
    import httpx

    calls = []

    def handler(request):  # noqa: ANN001
        calls.append(request.url.path)
        return httpx.Response(200, json={"data": [{"embedding": [0.1, 0.2, 0.3, 0.4]}]})

    provider = embeddings.OpenAICompatibleEmbeddingProvider(
        base_url="https://example.test/v1",
        api_key="sk-test",
        model="m",
        dim=4,
    )
    original = httpx.Client

    class MockClient(original):  # noqa: N801
        def __init__(self, *args, **kwargs):  # noqa: ANN001, ANN002
            kwargs["transport"] = httpx.MockTransport(handler)
            super().__init__(*args, **kwargs)

    monkeypatch.setattr("app.retrieval.embeddings.httpx.Client", MockClient)
    vectors = provider.embed(["x"])
    assert calls == ["/v1/embeddings"]
    assert vectors == [[0.1, 0.2, 0.3, 0.4]]


def test_openai_provider_rejects_dimension_mismatch():
    provider = embeddings.OpenAICompatibleEmbeddingProvider(
        base_url="https://example.test/v1", api_key="k", model="m", dim=4
    )
    with pytest.raises(embeddings.EmbeddingError) as info:
        provider._parse({"data": [{"embedding": [0.1, 0.2]}]})
    assert info.value.code == "INDEX_NOT_READY"


def test_encode_decode_roundtrip():
    vector = normalize(np.array([3.0, 4.0], dtype=np.float32))
    payload = encode_vector(vector)
    restored = decode_vector(payload)
    assert np.allclose(restored, vector)


def test_numpy_vector_index_search_orders_by_cosine(session):  # noqa: ANN001
    # 需要真实 Block 行以满足外键
    from app.domain.spans import text_hash
    from app.repository.models import Block, Document, Edition, Section, Work

    work = Work(id="work_v", title="向量书", author="a", language="zh")
    edition = Edition(id="edition_v", work_id="work_v", language="zh")
    document = Document(
        id="doc_v", edition_id="edition_v", file_hash="b" * 64,
        file_format="epub", source_path="x.epub", status=DocumentStatus.READY.value,
    )
    section = Section(id="sec_v", document_id="doc_v", title="章", reading_order=0)
    session.add_all([work, edition, document])
    session.flush()
    session.add(section)
    session.flush()
    blocks = []
    for index, text in enumerate(["先验", "唯心", "无关"]):
        block = Block(
            id=f"blk_v{index}", section_id="sec_v", document_id="doc_v", text=text,
            text_hash=text_hash(text), reading_order=index, block_type="paragraph",
            source_role="primary_text",
        )
        blocks.append(block)
        session.add(block)
    session.flush()

    index = NumpyVectorIndex(session)
    index.add(
        [
            VectorRecord(block_id="blk_v0", document_id="doc_v", section_id="sec_v",
                         author_key="a", source_role="primary_text", block_type="paragraph",
                         reading_order=0, embedding=np.array([1.0, 0.0])),
            VectorRecord(block_id="blk_v1", document_id="doc_v", section_id="sec_v",
                         author_key="a", source_role="primary_text", block_type="paragraph",
                         reading_order=1, embedding=np.array([0.6, 0.8])),
            VectorRecord(block_id="blk_v2", document_id="doc_v", section_id="sec_v",
                         author_key="a", source_role="primary_text", block_type="paragraph",
                         reading_order=2, embedding=np.array([0.0, 1.0])),
        ]
    )
    session.commit()

    hits = index.search(
        np.array([1.0, 0.0]), document_ids=["doc_v"], limit=2, exclude_block_ids=["blk_v0"]
    )
    assert [hit.block_id for hit in hits] == ["blk_v1", "blk_v2"]
    assert hits[0].score > hits[1].score


def test_numpy_vector_index_scope_filters(session):  # noqa: ANN001
    from app.repository.models import Block, Document, Edition, Section, Work

    work = Work(id="work_s", title="过滤书", author="a", language="zh")
    edition = Edition(id="edition_s", work_id="work_s", language="zh")
    document = Document(
        id="doc_s", edition_id="edition_s", file_hash="c" * 64,
        file_format="epub", source_path="x.epub", status=DocumentStatus.READY.value,
    )
    section = Section(id="sec_s", document_id="doc_s", title="章", reading_order=0)
    session.add_all([work, edition, document])
    session.flush()
    session.add(section)
    session.flush()
    blocks = [
        Block(id="blk_s0", section_id="sec_s", document_id="doc_s", text="正文",
              text_hash="sha256:" + "a" * 64, reading_order=0, block_type="paragraph",
              source_role="primary_text"),
        Block(id="blk_s1", section_id="sec_s", document_id="doc_s", text="注释",
              text_hash="sha256:" + "b" * 64, reading_order=1, block_type="footnote",
              source_role="translator_note"),
    ]
    session.add_all(blocks)
    session.flush()
    index = NumpyVectorIndex(session)
    index.add(
        [
            VectorRecord(block_id="blk_s0", document_id="doc_s", section_id="sec_s",
                         author_key="a", source_role="primary_text", block_type="paragraph",
                         reading_order=0, embedding=np.array([1.0, 0.0])),
            VectorRecord(block_id="blk_s1", document_id="doc_s", section_id="sec_s",
                         author_key="a", source_role="translator_note", block_type="footnote",
                         reading_order=1, embedding=np.array([1.0, 0.2])),
        ]
    )
    session.commit()

    hits = index.search(np.array([1.0, 0.0]), document_ids=["doc_s"], limit=5,
                        source_roles=["primary_text"])
    assert [hit.block_id for hit in hits] == ["blk_s0"]
    hits = index.search(np.array([1.0, 0.0]), document_ids=["doc_s"], limit=5,
                        source_roles=["translator_note"])
    assert [hit.block_id for hit in hits] == ["blk_s1"]


@pytest.mark.parametrize(
    ("status_code", "expected_attempts"),
    [(400, 1), (401, 1), (500, 2), (429, 2)],
)
def test_embedding_retry_only_for_5xx_and_429(monkeypatch, status_code: int, expected_attempts: int):  # noqa: ANN001
    import httpx

    attempts = []

    def handler(request):  # noqa: ANN001
        attempts.append(request.url.path)
        return httpx.Response(status_code, json={"error": "boom"})

    provider = embeddings.OpenAICompatibleEmbeddingProvider(
        base_url="https://example.test/v1",
        api_key="sk-test",
        model="m",
        dim=4,
    )
    original = httpx.Client

    class MockClient(original):  # noqa: N801
        def __init__(self, *args, **kwargs):  # noqa: ANN001, ANN002
            kwargs["transport"] = httpx.MockTransport(handler)
            super().__init__(*args, **kwargs)

    monkeypatch.setattr("app.retrieval.embeddings.httpx.Client", MockClient)
    with pytest.raises(embeddings.EmbeddingError) as info:
        provider.embed(["道"])
    assert info.value.code == "PROVIDER_UNAVAILABLE"
    assert info.value.retryable is (status_code in (429, 500))
    assert len(attempts) == expected_attempts
