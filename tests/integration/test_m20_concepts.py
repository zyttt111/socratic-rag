"""M20 概念出现位置（v1.19，D124）：即时候选扫描，不写 concept_mentions（延续 D26）。"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app.config import PROJECT_ROOT
from app.repository import db as repo_db
from app.repository import memory as memory_repo
from tests.integration.test_import_api import _import_ready

FIXTURES = PROJECT_ROOT / "tests" / "fixtures"
ENGLISH = FIXTURES / "plato_republic_jowett_excerpt.epub"
CHINESE = FIXTURES / "zhuangzi_inner_chapters_excerpt.epub"


@pytest.fixture
def api(client: TestClient, migrated_engine):  # noqa: ANN001, ARG001
    return client


def _work_id(api: TestClient, document_id: str) -> str:
    return api.get(f"/api/v1/documents/{document_id}").json()["work_id"]


def _create_concept(
    api: TestClient,
    *,
    work_id: str,
    name: str,
    aliases: list[str] | None = None,
) -> dict:
    response = api.post(
        "/api/v1/memories",
        json={
            "memory_type": "concept_card",
            "payload": {
                "concept_name": name,
                "work_id": work_id,
                "aliases": aliases or [],
            },
            "scope_work_id": work_id,
        },
    )
    assert response.status_code == 201, response.text
    concept_id = response.json()["payload"]["concept_id"]
    return api.get(f"/api/v1/concepts/{concept_id}").json()


def test_concept_mentions_are_immediate_candidates_with_offsets(api: TestClient):  # noqa: ANN001
    document_id = _import_ready(api, ENGLISH)["document_id"]
    work_id = _work_id(api, document_id)
    concept = _create_concept(api, work_id=work_id, name="shadows")
    assert concept["mentions"], "fixture 中应能找到 shadows"
    assert "mentions_truncated" not in concept

    for mention in concept["mentions"]:
        assert set(mention) == {
            "id",
            "span_id",
            "block_id",
            "document_id",
            "section_id",
            "section_path",
            "match_start",
            "match_end",
            "exact_text",
            "matched_term",
            "mention_kind",
            "verification_status",
        }
        assert mention["document_id"] == document_id
        assert mention["span_id"] is None
        assert mention["verification_status"] == "candidate"
        assert mention["mention_kind"] in {"occurrence", "definition_candidate", "qualification"}
        assert mention["exact_text"] == "shadows"
        assert mention["match_end"] - mention["match_start"] == len(mention["exact_text"])
        assert mention["match_end"] - mention["match_start"] == len(mention["exact_text"])
        block = api.get(f"/api/v1/blocks/{mention['block_id']}").json()
        assert (
            block["text"][mention["match_start"] : mention["match_end"]]
            == mention["exact_text"]
        )
        assert mention["section_id"] == block["section_id"]
        assert mention["section_path"] == block["section_path"]

    # 延续 D26：不写 concept_mentions 表
    with repo_db.get_session_factory()() as session:
        assert memory_repo.list_concept_mentions(session, concept["id"]) == []


def test_concept_mentions_match_aliases(api: TestClient):  # noqa: ANN001
    document_id = _import_ready(api, ENGLISH)["document_id"]
    work_id = _work_id(api, document_id)
    concept = _create_concept(api, work_id=work_id, name="洞穴", aliases=["den"])
    terms = {mention["matched_term"] for mention in concept["mentions"]}
    assert "den" in terms
    assert all(mention["matched_term"].lower() in {"洞穴", "den"} for mention in concept["mentions"])


def test_concept_mentions_are_scoped_to_work_and_empty_is_ok(api: TestClient):  # noqa: ANN001
    english = _import_ready(api, ENGLISH)["document_id"]
    chinese = _import_ready(api, CHINESE)["document_id"]
    english_work = _work_id(api, english)
    chinese_work = _work_id(api, chinese)

    # 同名概念在中文作品下：不串入英文作品的 shadows 命中
    concept = _create_concept(api, work_id=chinese_work, name="shadows")
    assert concept["mentions"] == []
    assert "mentions_truncated" not in concept

    # 未命中的概念同样返回空列表而不报错
    empty = _create_concept(api, work_id=english_work, name="not-in-fixture-xyz")
    assert empty["mentions"] == []


def test_concept_mentions_truncation_flag(api: TestClient):  # noqa: ANN001
    document_id = _import_ready(api, ENGLISH)["document_id"]
    work_id = _work_id(api, document_id)
    # 单字母 "e" 在 fixture 中出现远超 50 次，触发截断标记
    concept = _create_concept(api, work_id=work_id, name="e")
    assert len(concept["mentions"]) == 50
    assert concept["mentions_truncated"] is True


def test_notes_section_filter_and_stale_exclusion(api: TestClient):  # noqa: ANN001
    """M20 D125：GET /notes?section_id 按 Block 所属章节过滤；删书后的 source_stale 不返回。"""
    from tests.integration.test_events_and_runs import _anchor_for

    document_id = _import_ready(api, ENGLISH)["document_id"]
    anchor = _anchor_for(document_id)
    created = api.post(
        "/api/v1/notes",
        json={
            "document_id": document_id,
            "block_id": anchor.block_id,
            "note_type": "annotation",
            "origin": "user",
            "body_md": "章节过滤笔记",
        },
    )
    assert created.status_code == 201, created.text
    note_id = created.json()["id"]

    matched = api.get(
        "/api/v1/notes",
        params={"document_id": document_id, "section_id": anchor.section_id},
    ).json()
    assert [note["id"] for note in matched["items"]] == [note_id]
    other = api.get(
        "/api/v1/notes",
        params={"document_id": document_id, "section_id": "sec_does_not_exist"},
    ).json()
    assert other["items"] == []

    deleted = api.delete(f"/api/v1/documents/{document_id}")
    assert deleted.status_code == 200, deleted.text
    stale = api.get("/api/v1/notes", params={"status": "source_stale"}).json()
    assert [note["id"] for note in stale["items"]] == [note_id]
    filtered = api.get("/api/v1/notes", params={"section_id": anchor.section_id}).json()
    assert filtered["items"] == []
