"""M8 上下文与证据集成测试：Span 物化、锚点消歧、邻段、概念候选、EvidencePacket。

Fixture EPUB 走真实导入路径（真实 SQLite + 真实解析），不访问网络、不调用模型。
"""

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

from app.config import PROJECT_ROOT
from app.domain.spans import text_hash
from app.repository import db as repo_db
from app.repository.models import Block, Document
from app.services import evidence as evidence_service
from tests.integration.test_import_api import _import_ready

FIXTURES = PROJECT_ROOT / "tests" / "fixtures"
ENGLISH = FIXTURES / "plato_republic_jowett_excerpt.epub"
CHINESE = FIXTURES / "zhuangzi_inner_chapters_excerpt.epub"


@pytest.fixture
def api(client: TestClient, migrated_engine):  # noqa: ANN001
    return client


def _paragraph_blocks(document_id: str) -> list[Block]:
    with repo_db.get_session_factory()() as session:
        return (
            session.query(Block)
            .filter(Block.document_id == document_id, Block.block_type == "paragraph")
            .order_by(Block.reading_order)
            .all()
        )


def _first_block(document_id: str) -> Block:
    with repo_db.get_session_factory()() as session:
        return (
            session.query(Block)
            .filter(Block.document_id == document_id)
            .order_by(Block.reading_order)
            .first()
        )


# ---------------------------------------------------------------------------
# Span 物化与读取（8.2.2、10.5）
# ---------------------------------------------------------------------------


def test_materialize_span_is_idempotent_and_hash_is_backend_computed(api: TestClient):  # noqa: ANN001
    document_id = _import_ready(api, ENGLISH)["document_id"]
    block = _first_block(document_id)
    start, end = 0, min(12, len(block.text))

    first = api.post(
        "/api/v1/spans", json={"block_id": block.id, "start": start, "end": end}
    )
    second = api.post(
        "/api/v1/spans", json={"block_id": block.id, "start": start, "end": end}
    )
    assert first.status_code == 200, first.json()
    assert second.status_code == 200, second.json()
    body = first.json()
    assert body["span_id"] == second.json()["span_id"]
    assert body["exact_text"] == block.text[start:end]
    assert body["quote_hash"] == text_hash(block.text[start:end])
    assert body["integrity_ok"] is True

    with repo_db.get_session_factory()() as session:
        count = session.execute(
            text("SELECT COUNT(*) FROM spans WHERE block_id=:b"), {"b": block.id}
        ).scalar()
    assert count == 1


def test_read_span_by_span_id_matches_coordinates(api: TestClient):  # noqa: ANN001
    document_id = _import_ready(api, ENGLISH)["document_id"]
    block = _first_block(document_id)
    created = api.post(
        "/api/v1/spans", json={"block_id": block.id, "start": 0, "end": 8}
    ).json()
    body = api.get(f"/api/v1/spans/{created['span_id']}")
    assert body.status_code == 200
    assert body.json()["exact_text"] == block.text[0:8]

    # 不同坐标在同一 Block 上生成另一个 Span，不覆盖旧坐标。
    new_body = api.post(
        "/api/v1/spans", json={"block_id": block.id, "start": 3, "end": 9}
    ).json()
    assert new_body["span_id"] != created["span_id"]


def test_span_coordinate_errors_are_integrity_errors(api: TestClient):  # noqa: ANN001
    document_id = _import_ready(api, ENGLISH)["document_id"]
    block = _first_block(document_id)
    for start, end in ((0, 0), (5, 3), (0, len(block.text) + 5), (-1, 5)):
        response = api.post(
            "/api/v1/spans", json={"block_id": block.id, "start": start, "end": end}
        )
        assert response.status_code in {409, 422}, response.json()
        if response.status_code == 409:
            assert response.json()["error"]["code"] == "SPAN_INTEGRITY_ERROR"


def test_span_source_role_mismatch_is_invalid_arguments(api: TestClient):  # noqa: ANN001
    document_id = _import_ready(api, ENGLISH)["document_id"]
    block = _first_block(document_id)
    response = api.post(
        "/api/v1/spans",
        json={"block_id": block.id, "start": 0, "end": 5, "source_role": "translator_note"},
    )
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "INVALID_ARGUMENTS"


def test_unknown_and_tampered_spans_are_rejected(api: TestClient):  # noqa: ANN001
    assert api.get("/api/v1/spans/span_does_not_exist").status_code == 404

    document_id = _import_ready(api, ENGLISH)["document_id"]
    block = _first_block(document_id)
    span_id = api.post(
        "/api/v1/spans", json={"block_id": block.id, "start": 0, "end": 8}
    ).json()["span_id"]
    with repo_db.get_session_factory()() as session:
        live = session.get(Block, block.id)
        live.text = "篡改" + live.text
        session.commit()
    response = api.get(f"/api/v1/spans/{span_id}")
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "SPAN_INTEGRITY_ERROR"


def test_read_span_rejects_conflicting_inputs(api: TestClient):  # noqa: ANN001
    document_id = _import_ready(api, ENGLISH)["document_id"]
    block = _first_block(document_id)
    span_id = api.post(
        "/api/v1/spans", json={"block_id": block.id, "start": 0, "end": 8}
    ).json()["span_id"]
    with repo_db.get_session_factory()() as session:
        from app.services.errors import ServiceError

        with pytest.raises(ServiceError) as excinfo:
            evidence_service.read_span(session, span_id=span_id, block_id=block.id, start=0, end=12)
    assert excinfo.value.code == "INVALID_ARGUMENTS"


# ---------------------------------------------------------------------------
# 锚点消歧（10.2）
# ---------------------------------------------------------------------------


def test_resolve_with_explicit_anchor(api: TestClient):  # noqa: ANN001
    document_id = _import_ready(api, ENGLISH)["document_id"]
    block = _first_block(document_id)
    body = api.post(
        "/api/v1/context/resolve",
        json={
            "anchor": {
                "work_id": "work_x",
                "edition_id": "edition_x",
                "document_id": document_id,
                "section_id": block.section_id,
                "block_id": block.id,
            }
        },
    )
    assert body.status_code == 200, body.json()
    payload = body.json()
    assert payload["resolved_anchor"]["block_id"] == block.id
    assert payload["resolved_scope"]["document_ids"] == [document_id]
    assert payload["candidates"][0]["block_id"] == block.id
    assert "text" not in payload["candidates"][0]


def test_resolve_rejects_inconsistent_anchor(api: TestClient):  # noqa: ANN001
    document_id = _import_ready(api, ENGLISH)["document_id"]
    other_document = _import_ready(api, CHINESE)["document_id"]
    block = _first_block(document_id)
    body = api.post(
        "/api/v1/context/resolve",
        json={
            "anchor": {
                "work_id": "work_x",
                "edition_id": "edition_x",
                "document_id": other_document,
                "section_id": block.section_id,
                "block_id": block.id,
            }
        },
    )
    assert body.status_code == 409
    assert body.json()["error"]["code"] == "CONTEXT_REQUIRED"


def test_resolve_rejects_section_mismatch(api: TestClient):  # noqa: ANN001
    document_id = _import_ready(api, ENGLISH)["document_id"]
    block = _first_block(document_id)
    body = api.post(
        "/api/v1/context/resolve",
        json={
            "anchor": {
                "work_id": "work_x",
                "edition_id": "edition_x",
                "document_id": document_id,
                "section_id": "sec_wrong",
                "block_id": block.id,
            }
        },
    )
    assert body.status_code == 409
    payload = body.json()
    assert payload["error"]["code"] == "CONTEXT_REQUIRED"
    assert payload["error"]["details"]["missing"] == ["section_id"]
    assert payload["error"]["details"]["candidates"][0]["section_id"] == block.section_id


def test_resolve_from_saved_position_then_stale(api: TestClient):  # noqa: ANN001
    document_id = _import_ready(api, ENGLISH)["document_id"]
    paragraph = _paragraph_blocks(document_id)[2]
    api.put(
        f"/api/v1/documents/{document_id}/position",
        json={"section_id": paragraph.section_id, "block_id": paragraph.id},
    )
    body = api.post("/api/v1/context/resolve", json={"document_id": document_id})
    assert body.status_code == 200, body.json()
    assert body.json()["resolved_anchor"]["block_id"] == paragraph.id

    with repo_db.get_session_factory()() as session:
        session.delete(session.get(Block, paragraph.id))
        session.commit()
    stale = api.post("/api/v1/context/resolve", json={"document_id": document_id})
    assert stale.status_code == 409
    assert stale.json()["error"]["code"] == "POSITION_STALE"


def test_resolve_without_position_falls_back_to_first_paragraph(api: TestClient):  # noqa: ANN001
    document_id = _import_ready(api, ENGLISH)["document_id"]
    first = _paragraph_blocks(document_id)[0]
    body = api.post("/api/v1/context/resolve", json={"document_id": document_id})
    assert body.status_code == 200, body.json()
    payload = body.json()
    assert payload["resolved_anchor"]["block_id"] == first.id
    assert payload["candidates"][0]["block_id"] == first.id


def test_resolve_session_mode_scopes_whole_library(api: TestClient):  # noqa: ANN001
    body = api.post("/api/v1/context/resolve", json={})
    assert body.status_code == 200
    payload = body.json()
    assert payload["resolved_anchor"] is None
    assert payload["resolved_scope"]["document_ids"] == []


# ---------------------------------------------------------------------------
# 邻段（8.3、10.6）
# ---------------------------------------------------------------------------


def test_neighbors_keeps_block_boundaries_and_anchor(api: TestClient):  # noqa: ANN001
    document_id = _import_ready(api, ENGLISH)["document_id"]
    paragraphs = _paragraph_blocks(document_id)
    anchor = paragraphs[1]
    body = api.get(
        f"/api/v1/blocks/{anchor.id}/neighbors",
        params={"document_id": document_id, "before": 1, "after": 1},
    )
    assert body.status_code == 200, body.json()
    payload = body.json()
    ids = [item["block_id"] for item in payload["blocks"]]
    assert ids == [paragraphs[0].id, anchor.id, paragraphs[2].id]
    anchors = [item for item in payload["blocks"] if item["is_anchor"]]
    assert len(anchors) == 1 and anchors[0]["block_id"] == anchor.id
    assert all(item["text"] == block.text for item, block in zip(payload["blocks"], (paragraphs[0], anchor, paragraphs[2]), strict=True))
    assert payload["truncated"] is False
    # 章节标题也是有效正文块，因此再往前仍有内容。
    assert payload["has_more_before"] is True
    assert payload["has_more_after"] is True
    assert all(item["span_ids"] == [] for item in payload["blocks"])


def test_neighbors_never_truncates_current_block(api: TestClient):  # noqa: ANN001
    document_id = _import_ready(api, ENGLISH)["document_id"]
    anchor = _paragraph_blocks(document_id)[1]
    body = api.get(
        f"/api/v1/blocks/{anchor.id}/neighbors",
        params={"document_id": document_id, "before": 3, "after": 3, "max_chars": 1},
    )
    payload = body.json()
    assert payload["truncated"] is True
    assert [item["block_id"] for item in payload["blocks"]] == [anchor.id]
    assert payload["blocks"][0]["text"] == anchor.text
    assert payload["messages"]


def test_neighbors_truncation_prefers_nearer_blocks(api: TestClient):  # noqa: ANN001
    document_id = _import_ready(api, ENGLISH)["document_id"]
    paragraphs = _paragraph_blocks(document_id)
    anchor = paragraphs[1]
    budget = len(anchor.text) + len(paragraphs[2].text)
    body = api.get(
        f"/api/v1/blocks/{anchor.id}/neighbors",
        params={"document_id": document_id, "before": 2, "after": 2, "max_chars": budget},
    )
    payload = body.json()
    ids = [item["block_id"] for item in payload["blocks"]]
    assert ids == [anchor.id, paragraphs[2].id]
    assert payload["truncated"] is True


def test_neighbors_end_of_document_has_no_more_after(api: TestClient):  # noqa: ANN001
    document_id = _import_ready(api, ENGLISH)["document_id"]
    last = _paragraph_blocks(document_id)[-1]
    payload = api.get(
        f"/api/v1/blocks/{last.id}/neighbors",
        params={"document_id": document_id, "before": 1, "after": 5},
    ).json()
    assert payload["has_more_after"] is False
    assert payload["blocks"][-1]["block_id"] == last.id
    assert payload["truncated"] is False


def test_neighbors_include_notes(api: TestClient):  # noqa: ANN001
    document_id = _import_ready(api, ENGLISH)["document_id"]
    anchor = _paragraph_blocks(document_id)[0]
    created = api.post(
        "/api/v1/notes",
        json={
            "document_id": document_id,
            "block_id": anchor.id,
            "note_type": "annotation",
            "body_md": "这段值得重读。",
        },
    )
    assert created.status_code == 201, created.json()
    payload = api.get(
        f"/api/v1/blocks/{anchor.id}/neighbors",
        params={"document_id": document_id, "before": 0, "after": 0},
    ).json()
    assert payload["notes"][0]["block_id"] == anchor.id
    assert payload["notes"][0]["body_md"] == "这段值得重读。"


def test_neighbors_anchor_must_belong_to_document(api: TestClient):  # noqa: ANN001
    document_id = _import_ready(api, ENGLISH)["document_id"]
    other_document = _import_ready(api, CHINESE)["document_id"]
    other_block = _first_block(other_document)
    response = api.get(
        f"/api/v1/blocks/{other_block.id}/neighbors",
        params={"document_id": document_id},
    )
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "BLOCK_NOT_FOUND"


# ---------------------------------------------------------------------------
# 概念候选（10.7）
# ---------------------------------------------------------------------------


def test_concept_mentions_returns_ordered_candidates(api: TestClient):  # noqa: ANN001
    document_id = _import_ready(api, CHINESE)["document_id"]
    body = api.post(
        "/api/v1/context/concept-mentions",
        json={"scope": {"document_ids": [document_id]}, "concept": "北冥"},
    )
    assert body.status_code == 200, body.json()
    items = body.json()["items"]
    assert items
    assert all(item["exact_text"] == "北冥" for item in items)
    assert all(item["verification_status"] == "candidate" for item in items)
    assert items[0]["author_key"]


def test_concept_mentions_definition_filter_does_not_assert(api: TestClient):  # noqa: ANN001
    document_id = _import_ready(api, CHINESE)["document_id"]
    body = api.post(
        "/api/v1/context/concept-mentions",
        json={
            "scope": {"document_ids": [document_id]},
            "concept": "天籁",
            "mention_kind": "definition_candidate",
        },
    )
    payload = body.json()
    # 定义语境判断只是候选：允许为空，但绝不能升级为已验证事实。
    assert all(item["mention_kind"] == "definition_candidate" for item in payload["items"])
    assert payload["notes"]


def test_concept_mentions_scope_empty_library(api: TestClient):  # noqa: ANN001
    body = api.post(
        "/api/v1/context/concept-mentions",
        json={"scope": {"document_ids": ["doc_missing"]}, "concept": "先验"},
    )
    assert body.status_code == 400
    assert body.json()["error"]["code"] == "NO_EVIDENCE"


# ---------------------------------------------------------------------------
# EvidencePacket（8.4）
# ---------------------------------------------------------------------------


def _materialize(api: TestClient, block: Block, start: int, end: int) -> str:
    return api.post(
        "/api/v1/spans", json={"block_id": block.id, "start": start, "end": end}
    ).json()["span_id"]


def test_evidence_packet_groups_by_author(api: TestClient):  # noqa: ANN001
    plato = _import_ready(api, ENGLISH)["document_id"]
    zhuangzi = _import_ready(api, CHINESE)["document_id"]
    plato_block = _paragraph_blocks(plato)[0]
    zhuangzi_block = _paragraph_blocks(zhuangzi)[0]
    span_ids = [
        _materialize(api, plato_block, 0, min(10, len(plato_block.text))),
        _materialize(api, zhuangzi_block, 0, min(10, len(zhuangzi_block.text))),
    ]
    body = api.post(
        "/api/v1/evidence/packet",
        json={"span_ids": span_ids, "scope": {"document_ids": [plato, zhuangzi]}},
    )
    assert body.status_code == 200, body.json()
    packet = body.json()
    assert len(packet["groups"]) == 2
    found = [group for group in packet["groups"] if group["coverage"] == "found"]
    assert len(found) == 2
    assert all(len(group["items"]) == 1 for group in found)
    assert all(group["items"][0]["exact_text"] for group in found)
    assert len({group["author_key"] for group in found}) == 2


def test_evidence_packet_marks_missing_author_without_borrowing(api: TestClient):  # noqa: ANN001
    plato = _import_ready(api, ENGLISH)["document_id"]
    block = _paragraph_blocks(plato)[0]
    span_id = _materialize(api, block, 0, min(10, len(block.text)))
    body = api.post(
        "/api/v1/evidence/packet",
        json={
            "span_ids": [span_id],
            "scope": {"document_ids": [plato], "author_keys": ["zhuangzi"]},
            "missing_author_keys": ["zhuangzi"],
        },
    )
    assert body.status_code == 200, body.json()
    packet = body.json()
    absent = [group for group in packet["groups"] if group["coverage"] == "not_in_library"]
    assert absent and all(group["items"] == [] for group in absent)
    assert packet["missing_authors"]


def test_evidence_packet_unknown_span_fails(api: TestClient):  # noqa: ANN001
    body = api.post(
        "/api/v1/evidence/packet", json={"span_ids": ["span_nope"]}
    )
    assert body.status_code == 404
    assert body.json()["error"]["code"] == "SPAN_NOT_FOUND"


def test_evidence_packet_truncates_above_limit(api: TestClient):  # noqa: ANN001
    document_id = _import_ready(api, ENGLISH)["document_id"]
    block = _paragraph_blocks(document_id)[0]
    span_ids = [
        _materialize(api, block, 0, min(end, len(block.text)))
        for end in range(1, 34)
    ]
    packet = api.post(
        "/api/v1/evidence/packet",
        json={"span_ids": span_ids, "scope": {"document_ids": [document_id]}},
    ).json()
    total = sum(len(group["items"]) for group in packet["groups"])
    assert packet["truncated"] is True
    assert total == 32


def test_evidence_packet_rejects_tampered_span(api: TestClient):  # noqa: ANN001
    document_id = _import_ready(api, ENGLISH)["document_id"]
    block = _paragraph_blocks(document_id)[0]
    span_id = _materialize(api, block, 0, 6)
    with repo_db.get_session_factory()() as session:
        live = session.get(Block, block.id)
        live.text = "xx" + live.text
        session.commit()
    body = api.post("/api/v1/evidence/packet", json={"span_ids": [span_id]})
    assert body.status_code == 409
    assert body.json()["error"]["code"] == "SPAN_INTEGRITY_ERROR"


def test_span_rows_cleaned_when_document_deleted(api: TestClient):  # noqa: ANN001
    document_id = _import_ready(api, ENGLISH)["document_id"]
    block = _paragraph_blocks(document_id)[0]
    _materialize(api, block, 0, 5)
    assert api.delete(f"/api/v1/documents/{document_id}").status_code == 200
    with repo_db.get_session_factory()() as session:
        remaining = session.execute(text("SELECT COUNT(*) FROM spans")).scalar()
        assert remaining == 0
        assert session.get(Document, document_id) is None
