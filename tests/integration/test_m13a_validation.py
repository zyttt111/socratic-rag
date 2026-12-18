"""M13a 确定性回答校验 + CitationRenderer 的集成测试（真实 Fixture + SQLite + FakeGateway）。

覆盖：
- 合法 StudyAnswer JSON → final_payload（12.1）、validated:true 消息、answer.ready 事件；
- 伪造 span_id → 不可修复拒绝，不生成 Citation，final_payload 保持 null；
- 篡改 Block 文本导致哈希失败 → span_integrity_error 不可修复；
- 引文文本由后端按坐标现切，页码字段缺失保持 null；
- 未请求的一般性讨论被拒绝。
"""

from __future__ import annotations

import json
import time
from typing import Any

import pytest
from fastapi.testclient import TestClient

from app.config import PROJECT_ROOT
from app.domain.enums import SourceRole
from app.harness.model_gateway import FakeModelGateway
from app.harness.run_manager import get_run_manager
from app.repository import db as repo_db
from app.repository.models import Block, Span
from app.services import citation_renderer
from app.services.errors import ServiceError
from tests.integration.test_events_and_runs import _anchor_for
from tests.integration.test_import_api import _import_ready

FIXTURES = PROJECT_ROOT / "tests" / "fixtures"
ENGLISH = FIXTURES / "plato_republic_jowett_excerpt.epub"


@pytest.fixture
def api(client: TestClient, migrated_engine):  # noqa: ANN001, ARG001
    manager = get_run_manager()
    manager.set_gateway_factory(None)
    yield client
    manager.set_gateway_factory(None)


def _create_session(api: TestClient, document_id: str, anchor: Any) -> dict:
    response = api.post(
        "/api/v1/study/sessions",
        json={
            "anchor": anchor.model_dump(mode="json"),
            "scope": {"document_ids": [document_id]},
            "mode": "locate",
        },
    )
    assert response.status_code == 200, response.text
    return response.json()


def _start_run(api: TestClient, session_id: str, anchor: Any, query: str = "定位洞穴寓言的原文") -> dict:
    response = api.post(
        "/api/v1/study/runs",
        json={
            "session_id": session_id,
            "query": query,
            "mode": "locate",
            "anchor": anchor.model_dump(mode="json"),
        },
    )
    assert response.status_code == 202, response.text
    return response.json()


def _wait_terminal(api: TestClient, run_id: str, timeout: float = 5.0) -> dict:
    deadline = time.time() + timeout
    while time.time() < deadline:
        body = api.get(f"/api/v1/study/runs/{run_id}").json()
        if body["status"] in {"completed", "failed", "cancelled"}:
            return body
        time.sleep(0.02)
    raise AssertionError(f"run {run_id} 未达到终态")


def _tool_observation(request: Any, name: str) -> dict:
    for message in reversed(request.messages):
        if message.get("role") == "tool" and message.get("name") == name:
            return json.loads(message["content"])
    raise AssertionError(f"缺少 {name} 观察")


def _span_id_from_read(request: Any) -> str:
    payload = _tool_observation(request, "read_span")
    return str(((payload.get("data") or {})).get("span_id"))


def _valid_answer(span_id: str) -> str:
    return json.dumps(
        {
            "status": "answered",
            "claims": [
                {
                    "text": "洞穴寓言位于第七卷。",
                    "claim_type": "textual_fact",
                    "frame": "per_author",
                    "author_key": "plato",
                    "evidence_span_ids": [span_id],
                }
            ],
            "general_discussion": None,
            "discussion_mode": False,
            "unresolved_issues": [],
        },
        ensure_ascii=False,
    )


def _script_gateway(document_id: str, anchor: Any, final_response: Any) -> None:
    from app.domain.harness import ModelResponse

    def resolve_call(request: Any) -> ModelResponse:  # noqa: ARG001
        return ModelResponse(
            assistant_message={"role": "assistant", "content": ""},
            tool_calls=[
                {
                    "id": "call_resolve",
                    "name": "resolve_reading_context",
                    "arguments": {"anchor": anchor.model_dump(mode="json")},
                }
            ],
            finish_reason="tool_calls",
        )

    def search_call(request: Any) -> ModelResponse:  # noqa: ARG001
        return ModelResponse(
            assistant_message={"role": "assistant", "content": ""},
            tool_calls=[
                {
                    "id": "call_search",
                    "name": "search_exact",
                    "arguments": {
                        "scope": {"document_ids": [document_id]},
                        "query": "Shadows",
                        "limit": 3,
                    },
                }
            ],
            finish_reason="tool_calls",
        )

    def read_call(request: Any) -> ModelResponse:
        payload = _tool_observation(request, "search_exact")
        items = (payload.get("data") or {}).get("items") or []
        assert items
        hit = items[0]
        return ModelResponse(
            assistant_message={"role": "assistant", "content": ""},
            tool_calls=[
                {
                    "id": "call_read",
                    "name": "read_span",
                    "arguments": {
                        "block_id": hit["block_id"],
                        "start": hit["match_start"],
                        "end": hit["match_end"],
                    },
                }
            ],
            finish_reason="tool_calls",
        )

    get_run_manager().set_gateway_factory(
        lambda: FakeModelGateway(responses=[resolve_call, search_call, read_call, final_response])
    )


# ---------------------------------------------------------------------------
# 合法回答
# ---------------------------------------------------------------------------


def test_valid_study_answer_json_writes_final_payload_and_validated_message(api: TestClient):  # noqa: ANN001
    from app.domain.harness import ModelResponse

    document_id = _import_ready(api, ENGLISH)["document_id"]
    anchor = _anchor_for(document_id)
    session = _create_session(api, document_id, anchor)

    def final(request: Any) -> ModelResponse:
        span_id = _span_id_from_read(request)
        return ModelResponse(
            assistant_message={"role": "assistant", "content": _valid_answer(span_id)},
            finish_reason="stop",
        )

    _script_gateway(document_id, anchor, final)
    created = _start_run(api, session["id"], anchor)
    run = _wait_terminal(api, created["run_id"])

    assert run["status"] == "completed"
    payload = run["final_payload"]
    assert payload is not None
    assert payload["status"] == "answered"
    assert payload["discussion_mode"] is False
    assert payload["teaching"] is None
    assert len(payload["answer_blocks"]) == 1
    block = payload["answer_blocks"][0]
    assert block["claim_id"] == "claim_1"
    assert block["claim_type"] == "textual_fact"
    assert len(block["evidence_span_ids"]) == 1
    assert block["citation_ids"] == [citation_renderer.citation_id_for(block["evidence_span_ids"][0])]

    citations = payload["citations"]
    assert len(citations) == 1
    citation = citations[0]
    assert citation["citation_id"] == citation_renderer.citation_id_for(citation["span_id"])
    assert citation["exact_text"]
    assert citation["work_title"]
    assert citation["source_role"] == "primary_text"
    assert citation["printed_page"] is None
    assert citation["canonical_reference"] is None
    assert citation["section_path"]

    # 引文文本来自 Block 原文切片，不是模型字符串
    with repo_db.get_session_factory()() as db:
        span = db.get(Span, citation["span_id"])
        assert span is not None
        block_row = db.get(Block, span.block_id)
        assert block_row is not None
        assert citation["exact_text"] == block_row.text[span.start : span.end]

    messages = api.get(f"/api/v1/study/sessions/{session['id']}/messages").json()["items"]
    assistant = messages[-1]
    assert assistant["content"]["validated"] is True
    assert assistant["content"]["draft"] is False
    assert assistant["content"]["answer_status"] == "answered"
    assert assistant["content"]["claim_count"] == 1
    assert assistant["citations"][0]["span_id"] == citation["span_id"]

    events = api.get(f"/api/v1/study/runs/{created['run_id']}/trace").json()["events"]
    types = [event["event_type"] for event in events]
    assert types[-2:] == ["answer.ready", "run.completed"]
    ready = events[-2]["payload"]
    assert ready["validated"] is True
    assert ready["citation_count"] == 1
    assert events[-1]["payload"]["validated"] is True
    assert events[-1]["payload"]["answer_status"] == "answered"


# ---------------------------------------------------------------------------
# 拒绝路径
# ---------------------------------------------------------------------------


def test_forged_span_id_in_json_is_rejected_unfixable(api: TestClient):  # noqa: ANN001
    from app.domain.harness import ModelResponse

    document_id = _import_ready(api, ENGLISH)["document_id"]
    anchor = _anchor_for(document_id)
    session = _create_session(api, document_id, anchor)

    def final(request: Any) -> ModelResponse:
        _span_id_from_read(request)
        return ModelResponse(
            assistant_message={
                "role": "assistant",
                "content": _valid_answer("span_forged_not_in_library"),
            },
            finish_reason="stop",
        )

    _script_gateway(document_id, anchor, final)
    created = _start_run(api, session["id"], anchor)
    run = _wait_terminal(api, created["run_id"])

    assert run["status"] == "completed"
    assert run["final_payload"] is None

    messages = api.get(f"/api/v1/study/sessions/{session['id']}/messages").json()["items"]
    assistant = messages[-1]
    assert assistant["content"]["validated"] is False
    assert assistant["content"]["draft"] is True
    # 未通过校验的引用不生成 Citation 卡片
    assert all(
        citation["span_id"] != "span_forged_not_in_library"
        for citation in (assistant["citations"] or [])
    )

    events = api.get(f"/api/v1/study/runs/{created['run_id']}/trace").json()["events"]
    types = [event["event_type"] for event in events]
    assert types[-2:] == ["answer.validation_failed", "run.completed"]
    failure = events[-2]["payload"]
    assert failure["attempt"] == 0
    assert "unknown_span" in failure["errors"]
    assert failure["fixable"] is False
    assert events[-1]["payload"]["validated"] is False


def test_tampered_block_text_makes_span_integrity_error_unfixable(api: TestClient):  # noqa: ANN001
    from app.domain.harness import ModelResponse

    document_id = _import_ready(api, ENGLISH)["document_id"]
    anchor = _anchor_for(document_id)
    session = _create_session(api, document_id, anchor)

    def final(request: Any) -> ModelResponse:
        span_id = _span_id_from_read(request)
        with repo_db.get_session_factory()() as db:
            span = db.get(Span, span_id)
            assert span is not None
            block = db.get(Block, span.block_id)
            assert block is not None
            block.text = "篡改" + block.text
            db.commit()
        return ModelResponse(
            assistant_message={"role": "assistant", "content": _valid_answer(span_id)},
            finish_reason="stop",
        )

    _script_gateway(document_id, anchor, final)
    created = _start_run(api, session["id"], anchor)
    run = _wait_terminal(api, created["run_id"])

    assert run["status"] == "completed"
    assert run["final_payload"] is None
    events = api.get(f"/api/v1/study/runs/{created['run_id']}/trace").json()["events"]
    types = [event["event_type"] for event in events]
    assert types[-2:] == ["answer.validation_failed", "run.completed"]
    failure = events[-2]["payload"]
    assert "span_integrity_error" in failure["errors"]
    assert failure["fixable"] is False


def test_unrequested_general_discussion_is_rejected(api: TestClient):  # noqa: ANN001
    from app.domain.harness import ModelResponse

    document_id = _import_ready(api, ENGLISH)["document_id"]
    anchor = _anchor_for(document_id)
    session = _create_session(api, document_id, anchor)

    def final(request: Any) -> ModelResponse:  # noqa: ARG001
        return ModelResponse(
            assistant_message={
                "role": "assistant",
                "content": json.dumps(
                    {
                        "status": "insufficient_evidence",
                        "claims": [],
                        "general_discussion": {"text": "模型自行切换到一般性讨论"},
                        "discussion_mode": True,
                    },
                    ensure_ascii=False,
                ),
            },
            finish_reason="stop",
        )

    _script_gateway(document_id, anchor, final)
    created = _start_run(api, session["id"], anchor)
    run = _wait_terminal(api, created["run_id"])

    assert run["final_payload"] is None
    events = api.get(f"/api/v1/study/runs/{created['run_id']}/trace").json()["events"]
    failure = [event for event in events if event["event_type"] == "answer.validation_failed"]
    assert failure
    assert "general_discussion_invalid" in failure[0]["payload"]["errors"]


# ---------------------------------------------------------------------------
# CitationRenderer
# ---------------------------------------------------------------------------


def test_citation_renderer_is_deterministic_and_verifies_hash(api: TestClient):  # noqa: ANN001
    document_id = _import_ready(api, ENGLISH)["document_id"]
    with repo_db.get_session_factory()() as db:
        block = (
            db.query(Block)
            .filter(Block.document_id == document_id, Block.block_type == "paragraph")
            .order_by(Block.reading_order)
            .first()
        )
        assert block is not None
    span_body = api.post(
        "/api/v1/spans",
        json={"block_id": block.id, "start": 0, "end": min(10, len(block.text))},
    ).json()
    span_id = span_body["span_id"]

    with repo_db.get_session_factory()() as db:
        first = citation_renderer.render_citations(db, [span_id, span_id])
        second = citation_renderer.render_citations(db, [span_id])
        assert len(first) == 1
        assert first[0].citation_id == second[0].citation_id
        assert first[0].exact_text == block.text[: len(first[0].exact_text)]
        assert first[0].source_role == SourceRole.PRIMARY_TEXT
        assert first[0].printed_page is None
        assert first[0].canonical_reference is None

        live = db.get(Block, block.id)
        assert live is not None
        live.text = "篡改" + live.text
        db.commit()
        with pytest.raises(ServiceError) as excinfo:
            citation_renderer.render_citations(db, [span_id])
        assert excinfo.value.code == "SPAN_INTEGRITY_ERROR"

    with repo_db.get_session_factory()() as db:
        with pytest.raises(ServiceError) as excinfo:
            citation_renderer.render_citations(db, ["span_missing"])
        assert excinfo.value.code == "SPAN_NOT_FOUND"
