"""M15 记忆、概念卡与召回集成测试（DEVELOPMENT_SPEC 13、14.7，v1.14）。

覆盖：
- 提案 → 批准 → active；拒绝/取消后不召回；
- 修订保留历史（superseded），撤销后不召回；
- 按 Work 过滤召回（不串书）；
- 笔记显式提升为记忆（source_note_id，直接 active）；
- 删书后 evidence_stale 标记，兼容 M12 字符串列表与 M15 对象列表；
- 概念卡批准时 upsert concepts，AI 摘要与用户复述分字段；
- 导出带 schema_version，区分 AI/用户，不含源文件路径/密钥。
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app.config import PROJECT_ROOT
from app.domain.spans import text_hash
from app.repository import db as repo_db
from app.repository import memory as memory_repo
from app.repository.models import Block, Memory, MemoryProposal, Span
from app.services import memory as memory_service
from tests.integration.test_events_and_runs import _anchor_for
from tests.integration.test_import_api import _import_ready

FIXTURES = PROJECT_ROOT / "tests" / "fixtures"
ENGLISH = FIXTURES / "plato_republic_jowett_excerpt.epub"
CHINESE = FIXTURES / "zhuangzi_inner_chapters_excerpt.epub"


@pytest.fixture
def api(client: TestClient, migrated_engine):  # noqa: ANN001, ARG001
    return client


def _first_span(api: TestClient, document_id: str) -> str:
    anchor = _anchor_for(document_id)
    with repo_db.get_session_factory()() as session:
        block = session.get(Block, anchor.block_id)
        span = Span(
            id=f"span_test_{block.id[:8]}",
            block_id=block.id,
            start=0,
            end=min(8, len(block.text)),
            quote_hash=text_hash(block.text[: min(8, len(block.text))]),
            source_role=block.source_role,
        )
        session.merge(span)
        session.commit()
        return span.id


def _work_id(api: TestClient, document_id: str) -> str:
    return api.get(f"/api/v1/documents/{document_id}").json()["work_id"]


def _make_proposal(
    api: TestClient,
    *,
    work_id: str,
    span_id: str,
    memory_type: str = "concept_card",
    payload: dict | None = None,
) -> dict:
    with repo_db.get_session_factory()() as session:
        row = memory_service.create_proposal(
            session,
            run_id=None,
            memory_type=memory_type,
            payload=payload
            or {
                "concept_name": "洞穴",
                "work_id": work_id,
                "ai_summary": "AI 摘要",
                "learner_paraphrase": "我的复述",
                "definition_span_ids": [span_id],
            },
            evidence=[span_id],
        )
        session.commit()
        return {"id": row.id}


# ---------------------------------------------------------------------------
# 提案 → 批准 → 召回
# ---------------------------------------------------------------------------


def test_proposal_approve_creates_active_memory_and_recall(api: TestClient):  # noqa: ANN001
    document_id = _import_ready(api, ENGLISH)["document_id"]
    work_id = _work_id(api, document_id)
    span_id = _first_span(api, document_id)
    proposal = _make_proposal(api, work_id=work_id, span_id=span_id)

    pending = api.get("/api/v1/memory-proposals").json()["items"]
    assert [item["id"] for item in pending] == [proposal["id"]]
    assert pending[0]["evidence"] == [{"span_id": span_id, "status": "active"}]

    approved = api.post(f"/api/v1/memory-proposals/{proposal['id']}/approve")
    assert approved.status_code == 200, approved.text
    body = approved.json()
    assert body["proposal"]["status"] == "approved"
    memory = body["memory"]
    assert memory["status"] == "active"
    assert memory["source_proposal_id"] == proposal["id"]
    assert memory["scope_work_id"] == work_id
    assert memory["payload"]["ai_summary"] == "AI 摘要"
    assert memory["payload"]["learner_paraphrase"] == "我的复述"

    # 批准后提案不再出现在 pending 列表
    assert api.get("/api/v1/memory-proposals").json()["items"] == []

    with repo_db.get_session_factory()() as session:
        recalled = memory_service.recall_memories(session, work_id=work_id)
        assert [row.id for row in recalled] == [memory["id"]]
        # 另一部作品不召回
        assert memory_service.recall_memories(session, work_id="work_other") == []
        # 概念卡批准时 upsert concepts，并关联 concept_id
        concept = memory_repo.get_concept(session, memory["payload"]["concept_id"])
        assert concept is not None
        assert concept.canonical_name == "洞穴"
        assert concept.work_id == work_id


def test_rejected_and_cancelled_proposals_never_recalled(api: TestClient):  # noqa: ANN001
    document_id = _import_ready(api, ENGLISH)["document_id"]
    work_id = _work_id(api, document_id)
    span_id = _first_span(api, document_id)
    first = _make_proposal(api, work_id=work_id, span_id=span_id)
    second = _make_proposal(
        api,
        work_id=work_id,
        span_id=span_id,
        memory_type="open_question",
        payload={"question": "什么是正义？"},
    )

    rejected = api.post(f"/api/v1/memory-proposals/{first['id']}/reject")
    assert rejected.status_code == 200
    assert rejected.json()["proposal"]["status"] == "rejected"
    cancelled = api.post(f"/api/v1/memory-proposals/{second['id']}/cancel")
    assert cancelled.status_code == 200
    assert cancelled.json()["proposal"]["status"] == "cancelled"

    # 非 pending 不能批准/拒绝/取消
    bad = api.post(f"/api/v1/memory-proposals/{first['id']}/approve")
    assert bad.status_code == 422
    assert bad.json()["error"]["details"]["reason"] == "invalid_status"
    assert api.post(f"/api/v1/memory-proposals/{first['id']}/reject").status_code == 200

    with repo_db.get_session_factory()() as session:
        assert memory_service.recall_memories(session, work_id=work_id) == []


def test_approve_with_edited_payload_and_idempotent(api: TestClient):  # noqa: ANN001
    document_id = _import_ready(api, ENGLISH)["document_id"]
    work_id = _work_id(api, document_id)
    span_id = _first_span(api, document_id)
    proposal = _make_proposal(api, work_id=work_id, span_id=span_id)

    edited = {
        "concept_name": "洞穴",
        "work_id": work_id,
        "ai_summary": "AI 摘要",
        "learner_paraphrase": "用户编辑后的复述",
    }
    first = api.post(
        f"/api/v1/memory-proposals/{proposal['id']}/approve",
        json={"edited_payload": edited},
    )
    assert first.status_code == 200, first.text
    assert first.json()["memory"]["payload"]["learner_paraphrase"] == "用户编辑后的复述"

    again = api.post(f"/api/v1/memory-proposals/{proposal['id']}/approve")
    assert again.status_code == 200
    assert again.json()["memory"]["id"] == first.json()["memory"]["id"]
    with repo_db.get_session_factory()() as session:
        assert session.query(Memory).count() == 1


def test_invalid_payload_rejected(api: TestClient):  # noqa: ANN001
    document_id = _import_ready(api, ENGLISH)["document_id"]
    work_id = _work_id(api, document_id)
    span_id = _first_span(api, document_id)
    with repo_db.get_session_factory()() as session:
        with pytest.raises(Exception) as exc:
            memory_service.create_proposal(
                session,
                run_id=None,
                memory_type="concept_card",
                payload={"work_id": work_id, "unknown_field": "x"},
                evidence=[span_id],
            )
        assert getattr(exc.value, "status_code", None) == 422
    bad = api.post(
        "/api/v1/memories",
        json={"memory_type": "concept_card", "payload": {"concept_name": "洞穴", "nope": 1}},
    )
    assert bad.status_code == 422
    assert bad.json()["error"]["details"]["reason"] == "invalid_payload"
    missing = api.post("/api/v1/memory-proposals/does_not_exist/approve")
    assert missing.status_code == 404
    assert missing.json()["error"]["code"] == "PROPOSAL_NOT_FOUND"


# ---------------------------------------------------------------------------
# 修订 / 撤销 / 按书过滤
# ---------------------------------------------------------------------------


def test_revise_keeps_history_and_revoke_stops_recall(api: TestClient):  # noqa: ANN001
    document_id = _import_ready(api, ENGLISH)["document_id"]
    work_id = _work_id(api, document_id)
    created = api.post(
        "/api/v1/memories",
        json={
            "memory_type": "learner_note",
            "payload": {"text": "我的理解 v1"},
            "scope_work_id": work_id,
        },
    )
    assert created.status_code == 201, created.text
    memory = created.json()
    assert memory["status"] == "active"

    revised = api.patch(
        f"/api/v1/memories/{memory['id']}",
        json={"payload": {"text": "我的理解 v2"}},
    )
    assert revised.status_code == 200, revised.text
    body = revised.json()
    assert body["memory"]["id"] != memory["id"]
    assert body["memory"]["supersedes_id"] == memory["id"]
    assert body["superseded"]["status"] == "superseded"
    assert body["superseded"]["superseded_by"] == body["memory"]["id"]

    with repo_db.get_session_factory()() as session:
        recalled = memory_service.recall_memories(session, work_id=work_id)
        assert [row.id for row in recalled] == [body["memory"]["id"]]

    revoked = api.post(
        f"/api/v1/memories/{body['memory']['id']}/revoke",
        json={"reason": "不再适用"},
    )
    assert revoked.status_code == 200
    assert revoked.json()["status"] == "revoked"
    assert revoked.json()["payload"]["revoke_reason"] == "不再适用"
    with repo_db.get_session_factory()() as session:
        assert memory_service.recall_memories(session, work_id=work_id) == []
    # 已撤销不可再修订
    again = api.patch(
        f"/api/v1/memories/{body['memory']['id']}",
        json={"payload": {"text": "x"}},
    )
    assert again.status_code == 422


def test_recall_filters_by_work_and_global(api: TestClient):  # noqa: ANN001
    english = _import_ready(api, ENGLISH)["document_id"]
    chinese = _import_ready(api, CHINESE)["document_id"]
    work_en = _work_id(api, english)
    work_zh = _work_id(api, chinese)

    api.post(
        "/api/v1/memories",
        json={
            "memory_type": "learner_note",
            "payload": {"text": "英文作品记忆"},
            "scope_work_id": work_en,
        },
    )
    api.post(
        "/api/v1/memories",
        json={
            "memory_type": "learner_note",
            "payload": {"text": "中文作品记忆"},
            "scope_work_id": work_zh,
        },
    )
    api.post(
        "/api/v1/memories",
        json={
            "memory_type": "teaching_preference",
            "payload": {"preference": "hint_level", "value": "低"},
        },
    )
    with repo_db.get_session_factory()() as session:
        en = memory_service.recall_memories(session, work_id=work_en)
        zh = memory_service.recall_memories(session, work_id=work_zh)
        assert {row.payload.get("text") for row in en if row.memory_type == "learner_note"} == {
            "英文作品记忆"
        }
        assert {row.payload.get("text") for row in zh if row.memory_type == "learner_note"} == {
            "中文作品记忆"
        }
        # 全局记忆（scope_work_id 为空）在两个作品都召回
        assert any(row.memory_type == "teaching_preference" for row in en)
        assert any(row.memory_type == "teaching_preference" for row in zh)

    listed = api.get("/api/v1/memories", params={"work_id": work_en}).json()
    assert all(item["scope_work_id"] == work_en for item in listed["items"])
    assert listed["total"] == 1


# ---------------------------------------------------------------------------
# EX4：笔记提升、删书 stale
# ---------------------------------------------------------------------------


def test_promote_note_to_memory(api: TestClient):  # noqa: ANN001
    document_id = _import_ready(api, ENGLISH)["document_id"]
    anchor = _anchor_for(document_id)
    note = api.post(
        "/api/v1/notes",
        json={
            "document_id": document_id,
            "block_id": anchor.block_id,
            "note_type": "annotation",
            "origin": "user",
            "body_md": "我自己的理解",
        },
    )
    assert note.status_code == 201, note.text
    note_body = note.json()

    created = api.post(
        "/api/v1/memories",
        json={
            "memory_type": "learner_note",
            "payload": {"text": note_body["body_md"]},
            "source_note_id": note_body["id"],
        },
    )
    assert created.status_code == 201, created.text
    memory = created.json()
    assert memory["status"] == "active"
    assert memory["source_note_id"] == note_body["id"]
    assert memory["scope_work_id"] == note_body["work_id"]
    assert memory["scope_document_id"] == document_id

    mismatch = api.post(
        "/api/v1/memories",
        json={
            "memory_type": "learner_note",
            "payload": {"text": "x"},
            "source_note_id": note_body["id"],
            "scope_work_id": "work_other",
        },
    )
    assert mismatch.status_code == 422
    assert mismatch.json()["error"]["details"]["reason"] == "scope_mismatch"
    missing = api.post(
        "/api/v1/memories",
        json={
            "memory_type": "learner_note",
            "payload": {"text": "x"},
            "source_note_id": "note_missing",
        },
    )
    assert missing.status_code == 422


def test_delete_document_marks_legacy_string_and_dict_evidence_stale(api: TestClient):  # noqa: ANN001
    document_id = _import_ready(api, ENGLISH)["document_id"]
    work_id = _work_id(api, document_id)
    span_id = _first_span(api, document_id)
    # M12 历史形状（字符串列表）与 M15 对象列表都要被标记
    with repo_db.get_session_factory()() as session:
        session.add(
            Memory(
                id="mem_legacy_strings",
                memory_type="open_question",
                payload={"question": "旧提案批准的记忆"},
                evidence=[span_id],
                scope_work_id=work_id,
            )
        )
        session.add(
            Memory(
                id="mem_object_list",
                memory_type="concept_card",
                payload={"concept_name": "洞穴", "work_id": work_id},
                evidence=[{"span_id": span_id, "status": "active"}],
                scope_work_id=work_id,
            )
        )
        session.add(
            MemoryProposal(
                id="prop_legacy_strings",
                memory_type="open_question",
                payload={"question": "旧提案"},
                evidence=[span_id],
                status="pending",
                scope_work_id=work_id,
            )
        )
        session.commit()

    deleted = api.delete(f"/api/v1/documents/{document_id}")
    assert deleted.status_code == 200, deleted.text
    with repo_db.get_session_factory()() as session:
        legacy = session.get(Memory, "mem_legacy_strings")
        assert legacy is not None
        assert legacy.evidence == [{"span_id": span_id, "status": "evidence_stale"}]
        modern = session.get(Memory, "mem_object_list")
        assert modern is not None
        assert modern.evidence[0]["status"] == "evidence_stale"
        proposal = session.get(MemoryProposal, "prop_legacy_strings")
        assert proposal is not None
        assert proposal.evidence[0]["status"] == "evidence_stale"


def test_evidence_stale_memory_still_recalled_but_marked(api: TestClient):  # noqa: ANN001
    document_id = _import_ready(api, ENGLISH)["document_id"]
    work_id = _work_id(api, document_id)
    span_id = _first_span(api, document_id)
    api.post(
        "/api/v1/memories",
        json={
            "memory_type": "learner_note",
            "payload": {"text": "删除后保留"},
            "scope_work_id": work_id,
            "evidence_span_ids": [span_id],
        },
    )
    api.delete(f"/api/v1/documents/{document_id}")
    with repo_db.get_session_factory()() as session:
        recalled = memory_service.recall_memories(session, work_id=work_id)
        assert len(recalled) == 1
        assert recalled[0].evidence[0]["status"] == "evidence_stale"


# ---------------------------------------------------------------------------
# 概念与导出
# ---------------------------------------------------------------------------


def test_concept_endpoints_and_export_layering(api: TestClient):  # noqa: ANN001
    document_id = _import_ready(api, ENGLISH)["document_id"]
    work_id = _work_id(api, document_id)
    span_id = _first_span(api, document_id)
    proposal = _make_proposal(api, work_id=work_id, span_id=span_id)
    approved = api.post(f"/api/v1/memory-proposals/{proposal['id']}/approve").json()
    concept_id = approved["memory"]["payload"]["concept_id"]

    concepts = api.get("/api/v1/concepts", params={"work_id": work_id}).json()
    assert concepts["total"] == 1
    concept = concepts["items"][0]
    assert concept["id"] == concept_id
    assert concept["canonical_name"] == "洞穴"
    assert len(concept["cards"]) == 1
    detail = api.get(f"/api/v1/concepts/{concept_id}")
    assert detail.status_code == 200
    assert detail.json()["id"] == concept_id
    assert api.get("/api/v1/concepts/nope").status_code == 404

    exported = api.get("/api/v1/export").json()
    assert exported["schema_version"] == "1"
    assert exported["works"][0]["id"] == work_id
    memory_row = next(row for row in exported["memories"] if row["memory_type"] == "concept_card")
    assert memory_row["ai_summary"] == "AI 摘要"
    assert memory_row["learner_paraphrase"] == "我的复述"
    dumped = str(exported)
    assert "source_path" not in dumped
    assert "api_key" not in dumped
    assert "file_hash" not in dumped


def test_promote_note_via_endpoint(api: TestClient):  # noqa: ANN001
    document_id = _import_ready(api, ENGLISH)["document_id"]
    anchor = _anchor_for(document_id)
    note = api.post(
        "/api/v1/notes",
        json={
            "document_id": document_id,
            "block_id": anchor.block_id,
            "note_type": "annotation",
            "origin": "user",
            "body_md": "笔记提升测试",
        },
    ).json()
    promoted = api.post(f"/api/v1/notes/{note['id']}/promote")
    assert promoted.status_code == 200, promoted.text
    memory = promoted.json()
    assert memory["memory_type"] == "learner_note"
    assert memory["status"] == "active"
    assert memory["source_note_id"] == note["id"]
    assert memory["payload"]["text"] == "笔记提升测试"
    assert memory["scope_document_id"] == document_id
    # 重复提升幂等（同 source_note_id 派生同一 ID）
    again = api.post(f"/api/v1/notes/{note['id']}/promote")
    assert again.status_code == 200
    assert again.json()["id"] == memory["id"]
    # 归档笔记不可提升
    api.delete(f"/api/v1/notes/{note['id']}")
    blocked = api.post(f"/api/v1/notes/{note['id']}/promote")
    assert blocked.status_code == 422
    # 不存在的笔记 404
    assert api.post("/api/v1/notes/nope/promote").status_code == 404


def test_explicit_create_rejects_verified_concept(api: TestClient):  # noqa: ANN001
    document_id = _import_ready(api, ENGLISH)["document_id"]
    work_id = _work_id(api, document_id)
    bad = api.post(
        "/api/v1/memories",
        json={
            "memory_type": "concept_card",
            "payload": {
                "concept_name": "洞穴",
                "work_id": work_id,
                "verification_status": "verified",
            },
        },
    )
    assert bad.status_code == 422
    assert bad.json()["error"]["details"]["reason"] == "invalid_payload"
    ok = api.post(
        "/api/v1/memories",
        json={
            "memory_type": "concept_card",
            "payload": {"concept_name": "洞穴", "work_id": work_id},
        },
    )
    assert ok.status_code == 201
    assert ok.json()["payload"]["verification_status"] == "draft"


def test_export_history_switch(api: TestClient):  # noqa: ANN001
    document_id = _import_ready(api, ENGLISH)["document_id"]
    work_id = _work_id(api, document_id)
    created = api.post(
        "/api/v1/memories",
        json={
            "memory_type": "learner_note",
            "payload": {"text": "v1"},
            "scope_work_id": work_id,
        },
    ).json()
    api.patch(
        f"/api/v1/memories/{created['id']}",
        json={"payload": {"text": "v2"}},
    )
    default = api.get("/api/v1/export").json()
    assert len(default["memories"]) == 1
    history = api.get("/api/v1/export", params={"include_history": True}).json()
    assert len(history["memories"]) == 2
    assert {row["status"] for row in history["memories"]} == {"active", "superseded"}
