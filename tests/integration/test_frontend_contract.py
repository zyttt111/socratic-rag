"""前后端契约防漂移（M4）。

后端接口返回普通 dict，OpenAPI 里没有响应 schema，所以用另一条路保证
`frontend/src/api/types.ts` 与真实响应一致：

1. 本测试用真实 API 调用取得各类响应，记录顶层字段集合；
2. 与 `frontend/src/api/payloads.snapshot.json` 比对（后端一侧的守卫）；
3. 前端 `payloadKeys.ts` 以 `Record<keyof T, true>` 把每个类型的字段写成常量，
   Vitest 再与同一份 snapshot 比对（前端一侧的守卫）。

契约有意变更时，先更新 DEVELOPMENT_SPEC，再执行：
    UPDATE_FRONTEND_SNAPSHOT=1 uv run pytest -q tests/integration/test_frontend_contract.py
"""

import json
import os
import time

import pytest
from fastapi.testclient import TestClient

from app.config import PROJECT_ROOT
from app.domain.harness import ModelResponse
from app.harness.model_gateway import FakeModelGateway
from app.harness.run_manager import get_run_manager
from tests.integration.test_events_and_runs import _anchor_for
from tests.integration.test_import_api import _import_ready, _upload

FIXTURES = PROJECT_ROOT / "tests" / "fixtures"
ENGLISH = FIXTURES / "plato_republic_jowett_excerpt.epub"
CHINESE = FIXTURES / "zhuangzi_inner_chapters_excerpt.epub"
SNAPSHOT = PROJECT_ROOT / "frontend" / "src" / "api" / "payloads.snapshot.json"


@pytest.fixture
def api(client: TestClient, migrated_engine):  # noqa: ANN001
    return client


def _first_toc_node(nodes: list) -> dict:
    for node in nodes:
        if node["section_id"] is not None:
            return node
    for node in nodes:
        found = _first_toc_node(node["children"])
        if found:
            return found
    return {}


def _record(api: TestClient) -> dict[str, list[str]]:
    imported = _import_ready(api, ENGLISH)
    document_id = imported["document_id"]
    job = imported["job"]

    payloads: dict[str, dict] = {}
    payloads["health"] = api.get("/api/v1/health").json()
    payloads["capabilities"] = api.get("/api/v1/capabilities").json()
    # M21：settings 响应与嵌套 data_sending；trace 响应。
    payloads["settings"] = api.get("/api/v1/settings").json()
    payloads["dataSending"] = payloads["settings"]["data_sending"]
    payloads["work"] = api.get("/api/v1/works").json()["items"][0]
    payloads["author"] = api.get("/api/v1/authors").json()["items"][0]
    payloads["document"] = api.get("/api/v1/documents").json()["items"][0]
    detail = api.get(f"/api/v1/documents/{document_id}").json()
    payloads["documentDetail"] = detail
    payloads["quality"] = detail["quality"]
    payloads["qualityReport"] = detail["quality_report"]
    payloads["tocNode"] = _first_toc_node(
        api.get(f"/api/v1/documents/{document_id}/toc").json()["nodes"]
    )
    section_id = payloads["tocNode"]["section_id"]
    blocks = api.get(f"/api/v1/documents/{document_id}/sections/{section_id}/blocks?limit=3").json()
    payloads["sectionBlocks"] = blocks
    payloads["block"] = blocks["items"][0]

    block_id = blocks["items"][0]["id"]
    api.put(
        f"/api/v1/documents/{document_id}/position",
        json={"section_id": section_id, "block_id": block_id},
    )
    payloads["position"] = api.get(f"/api/v1/documents/{document_id}/position").json()

    payloads["importJob"] = job
    code, upload_body = _upload(api, ENGLISH)
    assert code == 200, upload_body
    payloads["uploadResult"] = upload_body
    payloads["jobStatus"] = api.delete(f"/api/v1/imports/{job['job_id']}").json()

    note = api.post(
        "/api/v1/notes",
        json={
            "document_id": document_id,
            "block_id": block_id,
            "selection_start": 0,
            "selection_end": 5,
            "note_type": "annotation",
            "origin": "user",
            "body_md": "契约测试笔记",
        },
    )
    assert note.status_code == 201, note.text
    payloads["note"] = note.json()

    other = _import_ready(api, CHINESE)
    payloads["searchHit"] = api.post(
        "/api/v1/search/exact", json={"query": "人籁", "limit": 1}
    ).json()["items"][0]
    payloads["exactSearchResult"] = api.post(
        "/api/v1/search/exact", json={"query": "人籁", "limit": 1}
    ).json()
    payloads["reindexResult"] = api.post(
        f"/api/v1/documents/{other['document_id']}/reindex"
    ).json()

    first_block = blocks["items"][0]
    span = api.post(
        "/api/v1/spans",
        json={"block_id": first_block["id"], "start": 0, "end": min(8, len(first_block["text"]))},
    )
    assert span.status_code == 200, span.text
    payloads["spanView"] = span.json()
    payloads["neighborResult"] = api.get(
        f"/api/v1/blocks/{first_block['id']}/neighbors",
        params={"document_id": document_id, "before": 1, "after": 1},
    ).json()
    payloads["contextResolution"] = api.post(
        "/api/v1/context/resolve", json={"document_id": document_id}
    ).json()
    payloads["conceptMention"] = api.post(
        "/api/v1/context/concept-mentions",
        json={"scope": {"document_ids": [other["document_id"]]}, "concept": "人籁"},
    ).json()["items"][0]
    payloads["evidencePacket"] = api.post(
        "/api/v1/evidence/packet",
        json={"span_ids": [payloads["spanView"]["span_id"]], "scope": {"document_ids": [document_id]}},
    ).json()

    # 嵌套类型也纳入快照，避免内部结构漂移。
    payloads["bookScope"] = payloads["contextResolution"]["resolved_scope"]
    payloads["readingAnchor"] = payloads["contextResolution"]["resolved_anchor"]
    payloads["anchorCandidate"] = payloads["contextResolution"]["candidates"][0]
    payloads["neighborBlock"] = payloads["neighborResult"]["blocks"][0]
    payloads["neighborNote"] = payloads["neighborResult"]["notes"][0]
    payloads["evidenceItem"] = payloads["evidencePacket"]["groups"][0]["items"][0]
    payloads["evidenceGroup"] = payloads["evidencePacket"]["groups"][0]

    # M15 记忆与概念（在删除文档之前录制）
    created_memory = api.post(
        "/api/v1/memories",
        json={
            "memory_type": "concept_card",
            "payload": {
                "concept_name": "洞穴",
                "work_id": api.get(f"/api/v1/documents/{document_id}").json()["work_id"],
                "ai_summary": "AI 摘要",
            },
        },
    )
    assert created_memory.status_code == 201, created_memory.text
    payloads["memory"] = created_memory.json()
    from app.repository import db as _repo_db
    from app.services import memory as memory_service

    with _repo_db.get_session_factory()() as _session:
        proposal = memory_service.create_proposal(
            _session,
            run_id=None,
            memory_type="learner_note",
            payload={"text": "契约测试提案"},
            evidence=[payloads["spanView"]["span_id"]],
        )
        _session.commit()
        proposal_id = proposal.id
    proposals = api.get("/api/v1/memory-proposals").json()["items"]
    payloads["memoryProposal"] = next(item for item in proposals if item["id"] == proposal_id)
    concepts = api.get(
        "/api/v1/concepts",
        params={"work_id": payloads["memory"]["scope_work_id"]},
    ).json()["items"]
    payloads["concept"] = next(item for item in concepts if item["canonical_name"] == "洞穴")

    deleted = api.delete(f"/api/v1/documents/{other['document_id']}")
    assert deleted.status_code == 200, deleted.text
    payloads["deleteDocumentResult"] = deleted.json()

    # M11 学习会话与 Run（FakeModelGateway 脚本化，离线）
    anchor = _anchor_for(document_id)
    manager = get_run_manager()
    manager.set_gateway_factory(
        lambda: FakeModelGateway(
            responses=[
                ModelResponse(
                    assistant_message={"role": "assistant", "content": "草稿回答"},
                    finish_reason="stop",
                )
            ]
        )
    )
    session_resp = api.post(
        "/api/v1/study/sessions",
        json={
            "anchor": anchor.model_dump(mode="json"),
            "scope": {"document_ids": [document_id]},
            "mode": "locate",
        },
    )
    assert session_resp.status_code == 200, session_resp.text
    payloads["studySession"] = session_resp.json()
    run_resp = api.post(
        "/api/v1/study/runs",
        json={
            "session_id": payloads["studySession"]["id"],
            "query": "这段话在说什么？",
            "mode": "locate",
            "anchor": anchor.model_dump(mode="json"),
        },
    )
    assert run_resp.status_code == 202, run_resp.text
    payloads["studyRunCreated"] = run_resp.json()
    deadline = time.time() + 5
    while time.time() < deadline:
        run_view = api.get(f"/api/v1/study/runs/{payloads['studyRunCreated']['run_id']}").json()
        if run_view["status"] in {"completed", "failed", "cancelled"}:
            break
        time.sleep(0.02)
    else:
        raise AssertionError("study run did not reach terminal state")
    payloads["studyRun"] = run_view
    messages = api.get(
        f"/api/v1/study/sessions/{payloads['studySession']['id']}/messages"
    ).json()["items"]
    payloads["studyMessage"] = messages[-1]

    # M14 教学模式（close_read）响应形状
    close_anchor = _anchor_for(document_id)
    manager.set_gateway_factory(
        lambda: FakeModelGateway(
            responses=[
                ModelResponse(
                    assistant_message={"role": "assistant", "content": "草稿回答"},
                    finish_reason="stop",
                )
            ]
        )
    )
    close_session = api.post(
        "/api/v1/study/sessions",
        json={
            "anchor": close_anchor.model_dump(mode="json"),
            "scope": {"document_ids": [document_id]},
            "mode": "close_read",
        },
    ).json()
    close_run = api.post(
        "/api/v1/study/runs",
        json={
            "session_id": close_session["id"],
            "query": "逐句解释当前段落",
            "mode": "close_read",
            "anchor": close_anchor.model_dump(mode="json"),
        },
    )
    assert close_run.status_code == 202, close_run.text
    close_run_id = close_run.json()["run_id"]
    deadline = time.time() + 5
    while time.time() < deadline:
        view = api.get(f"/api/v1/study/runs/{close_run_id}").json()
        if view["status"] in {"completed", "failed", "cancelled"}:
            break
        time.sleep(0.02)
    else:
        raise AssertionError("close_read run did not reach terminal state")
    payloads["studyRun"] = view
    payloads["studyMessage"] = api.get(
        f"/api/v1/study/sessions/{close_session['id']}/messages"
    ).json()["items"][-1]
    payloads["studyTrace"] = api.get(f"/api/v1/study/runs/{close_run_id}/trace").json()
    return {name: sorted(payload) for name, payload in payloads.items()}


def test_backend_payload_keys_match_frontend_snapshot(api: TestClient):  # noqa: ANN001
    recorded = _record(api)
    if os.environ.get("UPDATE_FRONTEND_SNAPSHOT") == "1":
        SNAPSHOT.write_text(
            json.dumps(recorded, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
    expected = json.loads(SNAPSHOT.read_text(encoding="utf-8"))
    assert recorded == expected, (
        "后端响应字段与前端契约快照不一致。\n"
        "若为有意的契约变更：先更新 DEVELOPMENT_SPEC，再用 "
        "UPDATE_FRONTEND_SNAPSHOT=1 重跑本测试并提交快照。"
    )


def test_payload_snapshot_covers_every_frontend_type():  # noqa: ANN001
    """snapshot 中出现的名称必须都在前端 payloadKeys.ts 里有对应类型（反向遗漏检查）。"""
    source = (PROJECT_ROOT / "frontend" / "src" / "api" / "payloadKeys.ts").read_text(
        encoding="utf-8"
    )
    names = set(json.loads(SNAPSHOT.read_text(encoding="utf-8")))
    missing = [name for name in sorted(names) if f"  {name},\n" not in source]
    assert not missing, f"payloadKeys.ts 缺少这些类型：{missing}"
