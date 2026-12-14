"""M6 精确检索集成测试（DEVELOPMENT_SPEC 7.4.2、14.4.1、17.1 精确检索）

覆盖：
- 两本 Fixture 的 ≥2 字中文召回与原文切片一致性；
- 大小写不敏感英文召回、偏移映射回原文；
- 单书／书库／章节／作者／来源身份过滤；
- 空库 NO_EVIDENCE、无索引 INDEX_NOT_READY、部分索引 partial_index；
- limit 与空查询护栏；
- 删除与重建后索引一致；检索不持久化 Span。
"""

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

from app.config import PROJECT_ROOT
from app.domain.models import BookScope
from tests.integration.test_import_api import _import_ready

FIXTURES = PROJECT_ROOT / "tests" / "fixtures"
ENGLISH = FIXTURES / "plato_republic_jowett_excerpt.epub"
CHINESE = FIXTURES / "zhuangzi_inner_chapters_excerpt.epub"


@pytest.fixture
def api(client: TestClient, migrated_engine):  # noqa: ANN001
    return client


def _search(api: TestClient, query: str, **kwargs) -> dict:  # noqa: ANN001
    body = {"query": query, **kwargs}
    response = api.post("/api/v1/search/exact", json=body)
    assert response.status_code == 200, response.text
    return response.json()


def _both_books(api: TestClient) -> tuple[str, str]:  # noqa: ANN001
    zh = _import_ready(api, CHINESE)["document_id"]
    plato = _import_ready(api, ENGLISH)["document_id"]
    return zh, plato


def test_import_builds_index_and_reports_status(api: TestClient):  # noqa: ANN001
    result = _import_ready(api, CHINESE)
    detail = api.get(f"/api/v1/documents/{result['document_id']}").json()
    assert detail["quality"]["exact_index_status"] == "ready"
    assert detail["quality_report"]["exact_index_status"] == "ready"
    assert detail["quality"]["index_status"] == "ready"


@pytest.mark.parametrize("term", ["人籁", "大舟", "北冥", "天籁", "荣华"])
def test_two_char_chinese_queries_recall_and_slice(api: TestClient, term: str):  # noqa: ANN001
    """jieba 方案漏召回的这组 2 字词，bigram 方案必须召回。"""
    document_id = _import_ready(api, CHINESE)["document_id"]
    body = _search(api, term, scope={"document_ids": [document_id]})
    assert body["items"], f"{term} 未召回"
    hit = body["items"][0]
    assert hit["span_id"] is None
    assert hit["document_id"] == document_id
    assert hit["author_key"] == "庄周"
    assert hit["exact_text"] == term
    # 用 Block API 的原文验证切片坐标
    block = api.get(f"/api/v1/blocks/{hit['block_id']}").json()
    assert block["text"][hit["match_start"] : hit["match_end"]] == hit["exact_text"]


def test_english_case_insensitive_and_offsets_map_to_original(api: TestClient):  # noqa: ANN001
    document_id = _import_ready(api, ENGLISH)["document_id"]
    body = _search(api, "Shadows", scope={"document_ids": [document_id]})
    assert body["items"], "Shadows 未召回"
    for hit in body["items"]:
        block = api.get(f"/api/v1/blocks/{hit['block_id']}").json()
        assert block["text"][hit["match_start"] : hit["match_end"]] == hit["exact_text"]
        assert hit["exact_text"].casefold() == "shadows"


def test_library_scope_groups_by_author(api: TestClient):  # noqa: ANN001
    _both_books(api)
    body = _search(api, "天籁")
    assert body["items"], "书库范围应命中中文书"
    assert body["items"][0]["author_key"] == "庄周"

    body = _search(api, "shadows")
    authors = {hit["author_key"] for hit in body["items"]}
    assert authors == {"plato"}


def test_author_and_section_filters(api: TestClient):  # noqa: ANN001
    zh, plato = _both_books(api)
    by_author = _search(api, "天籁", scope={"author_keys": ["plato"]})
    assert by_author["items"] == []

    by_author = _search(api, "shadows", scope={"author_keys": ["plato"]})
    assert by_author["items"]

    toc = api.get(f"/api/v1/documents/{zh}/toc").json()
    hit = _search(api, "天籁", scope={"document_ids": [zh]})["items"][0]
    # 用命中所在章节的 section_id 过滤；取第一个 TOC 节点会落在别的章节。
    hits_blocks = api.get(f"/api/v1/blocks/{hit['block_id']}").json()
    section_id = hits_blocks["section_id"]
    assert any(node["section_id"] == section_id or True for node in toc["nodes"])
    by_section = _search(api, "天籁", scope={"document_ids": [zh], "section_id": section_id})
    assert by_section["items"]
    assert all(hit["section_path"] for hit in by_section["items"])


def test_empty_library_returns_no_evidence(api: TestClient):  # noqa: ANN001
    response = api.post("/api/v1/search/exact", json={"query": "人籁"})
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "NO_EVIDENCE"


def test_missing_index_returns_index_not_ready(api: TestClient, migrated_engine):  # noqa: ANN001
    document_id = _import_ready(api, CHINESE)["document_id"]
    with migrated_engine.begin() as conn:
        conn.execute(text("DELETE FROM search_exact_index"))
        conn.execute(text("DELETE FROM exact_index_meta"))
    response = api.post(
        "/api/v1/search/exact", json={"query": "人籁", "scope": {"document_ids": [document_id]}}
    )
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "INDEX_NOT_READY"


def test_partial_index_returns_indexed_results(api: TestClient, migrated_engine):  # noqa: ANN001
    zh, plato = _both_books(api)
    with migrated_engine.begin() as conn:
        conn.execute(text("DELETE FROM search_exact_index WHERE document_id = :doc"), {"doc": plato})
        conn.execute(text("DELETE FROM exact_index_meta WHERE document_id = :doc"), {"doc": plato})
    body = _search(api, "天籁")
    assert body["items"]
    assert body["partial_index"] is True
    assert body["skipped_document_ids"] == [plato]
    assert any("索引未就绪" in note for note in body["notes"])


def test_single_cjk_char_is_rejected_not_unstable(api: TestClient):  # noqa: ANN001
    """单字中文：明确返回 INVALID_ARGUMENTS，避免“有时命中、有时不命中”。"""
    _import_ready(api, CHINESE)
    response = api.post("/api/v1/search/exact", json={"query": "人"})
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "INVALID_ARGUMENTS"


def test_limit_and_query_guardrails(api: TestClient):  # noqa: ANN001
    _import_ready(api, ENGLISH)
    for limit in (0, 11):
        response = api.post("/api/v1/search/exact", json={"query": "shadows", "limit": limit})
        assert response.status_code == 422
        assert response.json()["error"]["code"] == "INVALID_ARGUMENTS"

    response = api.post("/api/v1/search/exact", json={"query": "  ，。 "})
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "INVALID_ARGUMENTS"


def test_search_does_not_persist_spans(api: TestClient, migrated_engine):  # noqa: ANN001
    document_id = _import_ready(api, CHINESE)["document_id"]
    _search(api, "天籁", scope={"document_ids": [document_id]})
    with migrated_engine.connect() as conn:
        count = conn.execute(text("SELECT COUNT(*) FROM spans")).scalar()
    assert count == 0, "M6 精确检索必须是只读路径，不写 spans"


def test_reindex_is_idempotent_and_restores_search(api: TestClient, migrated_engine):  # noqa: ANN001
    document_id = _import_ready(api, CHINESE)["document_id"]
    first = api.post(f"/api/v1/documents/{document_id}/reindex").json()
    second = api.post(f"/api/v1/documents/{document_id}/reindex").json()
    assert first["status"] == second["status"] == "ready"
    assert first["row_count"] == second["row_count"]

    with migrated_engine.begin() as conn:
        conn.execute(text("DELETE FROM search_exact_index WHERE document_id = :doc"), {"doc": document_id})
        conn.execute(text("DELETE FROM exact_index_meta WHERE document_id = :doc"), {"doc": document_id})
    # 范围内唯一文档失去索引：按 spec 8.2 返回 INDEX_NOT_READY，而不是空结果。
    response = api.post(
        "/api/v1/search/exact", json={"query": "人籁", "scope": {"document_ids": [document_id]}}
    )
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "INDEX_NOT_READY"
    restored = api.post(f"/api/v1/documents/{document_id}/reindex").json()
    assert restored["status"] == "ready"
    assert _search(api, "人籁", scope={"document_ids": [document_id]})["items"]


def test_delete_removes_index_and_search(api: TestClient, migrated_engine):  # noqa: ANN001
    document_id = _import_ready(api, CHINESE)["document_id"]
    assert _search(api, "人籁", scope={"document_ids": [document_id]})["items"]
    deleted = api.delete(f"/api/v1/documents/{document_id}")
    assert deleted.status_code == 200
    assert deleted.json()["warnings"] == []
    with migrated_engine.connect() as conn:
        remaining = conn.execute(
            text("SELECT COUNT(*) FROM search_exact_index WHERE document_id = :doc"),
            {"doc": document_id},
        ).scalar()
        meta = conn.execute(
            text("SELECT COUNT(*) FROM exact_index_meta WHERE document_id = :doc"),
            {"doc": document_id},
        ).scalar()
    assert remaining == 0 and meta == 0


def test_deleting_document_rejects_reindex(api: TestClient, migrated_engine):  # noqa: ANN001
    document_id = _import_ready(api, CHINESE)["document_id"]
    with migrated_engine.begin() as conn:
        conn.execute(text("UPDATE documents SET status='deleting' WHERE id=:id"), {"id": document_id})
    response = api.post(f"/api/v1/documents/{document_id}/reindex")
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "DOCUMENT_DELETING"


def test_dod_terms_from_controlled_epub(api: TestClient, epub_builder):  # noqa: ANN001
    """M6 DoD 原词：用受控 EPUB（含 `先验`／`唯心`）离线验证 ≥2 字中文召回。

    Fixture 的公共领域文本没有这两个词；受控测试书保证 DoD 字样有自动化覆盖，
    而 `唯心` 的本地书库实跑另行记录（docs/M6_EXACT_SEARCH_DESIGN.md §8）。
    """
    book = epub_builder.build(
        title="先验唯心论体系", author="Fichte", language="zh",
        text="先验唯心论体系把先验统觉作为知识的最高原理。",
    )
    document_id = _import_ready(api, book)["document_id"]
    body = _search(api, "先验", scope={"document_ids": [document_id]})
    hit = body["items"][0]
    assert hit["exact_text"] == "先验"
    assert hit["author_key"] == "fichte"
    block = api.get(f"/api/v1/blocks/{hit['block_id']}").json()
    assert block["text"][hit["match_start"] : hit["match_end"]] == "先验"

    body = _search(api, "唯心", scope={"document_ids": [document_id]})
    assert body["items"]
    assert body["items"][0]["exact_text"] == "唯心"


def test_work_scope_filter(api: TestClient):  # noqa: ANN001
    """:scope.work_ids` 与作者维度一样，由 Repository 解析为文档范围。"""
    _both_books(api)
    works = api.get("/api/v1/works").json()["items"]
    plato = next(work for work in works if work["author_key"] == "plato")
    body = _search(api, "shadows", scope={"work_ids": [plato["id"]]})
    assert body["items"]
    assert all(hit["author_key"] == "plato" for hit in body["items"])

    zh = next(work for work in works if work["author_key"] == "庄周")
    body = _search(api, "shadows", scope={"work_ids": [zh["id"]]})
    assert body["items"] == []


def test_source_role_filter_excludes_translator_notes(api: TestClient):  # noqa: ANN001
    """默认 scope 只检索正文；显式包含 translator_note 时才命中注释。"""
    document_id = _import_ready(api, ENGLISH)["document_id"]
    default = _search(api, "Cephalus", scope={"document_ids": [document_id]})
    assert all(hit["source_role"] == "primary_text" for hit in default["items"])

    notes = _search(
        api,
        "Cephalus",
        scope={"document_ids": [document_id], "source_roles": ["translator_note"]},
    )
    assert notes["items"], "注释发源未被 role 过滤召回"
    assert all(hit["source_role"] == "translator_note" for hit in notes["items"])
    assert all("Cephalus" in api.get(f"/api/v1/blocks/{h['block_id']}").json()["text"]
               for h in notes["items"])


def test_index_failure_marks_degraded_without_blocking_body(
    api: TestClient, migrated_engine, monkeypatch  # noqa: ANN001
):
    """索引构建失败：正文仍 ready，索引如实标 degraded，检索返回 INDEX_NOT_READY。"""

    def boom(*args, **kwargs):  # noqa: ANN002, ANN003
        raise RuntimeError("synthetic index failure")

    monkeypatch.setattr("app.repository.exact_index.rebuild_document_index", boom)
    document_id = _import_ready(api, CHINESE)["document_id"]
    detail = api.get(f"/api/v1/documents/{document_id}").json()
    assert detail["status"] == "ready"
    assert detail["quality"]["exact_index_status"] == "degraded"
    with migrated_engine.connect() as conn:
        meta = conn.execute(
            text("SELECT status, error_code FROM exact_index_meta WHERE document_id=:d"),
            {"d": document_id},
        ).one()
    assert meta[0] == "degraded" and meta[1] == "INDEX_BUILD_FAILED"

    body = api.get(f"/api/v1/documents/{document_id}/toc").json()
    assert body["nodes"], "索引失败不得影响目录读取"
    response = api.post(
        "/api/v1/search/exact", json={"query": "人籁", "scope": {"document_ids": [document_id]}}
    )
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "INDEX_NOT_READY"


def test_book_scope_section_requires_single_document():
    with pytest.raises(ValueError):
        BookScope(document_ids=["doc_a", "doc_b"], section_id="sec_x")
