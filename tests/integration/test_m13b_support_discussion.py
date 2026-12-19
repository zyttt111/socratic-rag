"""M13b 引文支持度与拒答闭环集成测试（spec 8.6、12.1、14.5、15.7，v1.12）。

覆盖：
- final_payload.answer_blocks[].support 确定性规则 + 消息 content.answer_blocks；
- 拒答终态（insufficient_evidence）→ general-discussion 创建新 Run（202），新 Run
  discussion_mode=true、citations=[]、免责声明、消息持久化，原 Run 不被改写；
- 直接 Loop 与 Graph 路径都支持显式一般性讨论；
- 扩大检索 client_context.expand_retrieval 追加提示（新 Run）；
- readiness：非拒答 Run 返回 422 discussion_not_applicable；
- SUPPORT_JUDGE_ENABLED 可选审计写入 support_audit，不改写 support；
- 一般性讨论带 textual_fact 被确定性校验拒绝（不可修复）。
"""

from __future__ import annotations

import json
import time
from typing import Any

import pytest
from fastapi.testclient import TestClient

from app.config import PROJECT_ROOT, get_settings
from app.domain.harness import ModelResponse
from app.harness.model_gateway import FakeModelGateway
from app.harness.run_manager import get_run_manager
from tests.integration.test_events_and_runs import _anchor_for
from tests.integration.test_import_api import _import_ready

FIXTURES = PROJECT_ROOT / "tests" / "fixtures"
ENGLISH = FIXTURES / "plato_republic_jowett_excerpt.epub"


@pytest.fixture
def api(client: TestClient, migrated_engine):  # noqa: ANN001, ARG001
    manager = get_run_manager()
    manager.set_gateway_factory(None)
    settings = get_settings()
    old_judge = settings.support_judge_enabled
    old_graph = settings.study_graph_enabled
    yield client
    settings.support_judge_enabled = old_judge
    settings.study_graph_enabled = old_graph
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


def _start_run(api: TestClient, session_id: str, anchor: Any, query: str = "定位洞穴寓言的原文", extra: dict | None = None) -> dict:
    body: dict[str, Any] = {
        "session_id": session_id,
        "query": query,
        "mode": "locate",
        "anchor": anchor.model_dump(mode="json"),
    }
    if extra:
        body["client_context"] = extra
    response = api.post("/api/v1/study/runs", json=body)
    assert response.status_code == 202, response.text
    return response.json()


def _wait_terminal(api: TestClient, run_id: str, timeout: float = 8.0) -> dict:
    deadline = time.time() + timeout
    body: dict[str, Any] = {}
    while time.time() < deadline:
        body = api.get(f"/api/v1/study/runs/{run_id}").json()
        if body["status"] in {"completed", "failed", "cancelled"}:
            return body
        time.sleep(0.02)
    raise AssertionError(f"run {run_id} 未达到终态：{body.get('status')}")


def _tool_observation(request: Any, name: str) -> dict:
    for message in reversed(request.messages):
        if message.get("role") == "tool" and message.get("name") == name:
            return json.loads(message["content"])
    raise AssertionError(f"缺少 {name} 观察")


def _span_id_from_read(request: Any) -> str:
    payload = _tool_observation(request, "read_span")
    return str(((payload.get("data") or {})).get("span_id"))


def _answer_json(span_id: str) -> str:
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


def _script_evidence_flow(document_id: str, anchor: Any, final_factory: Any, *, extra: list[Any] | None = None) -> None:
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

    responses = [resolve_call, search_call, read_call, final_factory]
    if extra:
        responses.extend(extra)
    get_run_manager().set_gateway_factory(lambda: FakeModelGateway(responses=responses))


def _discussion_answer(text: str = "这是模型关于洞穴寓言的一般性讨论。") -> str:
    return json.dumps(
        {
            "status": "insufficient_evidence",
            "claims": [],
            "general_discussion": {"text": text, "disclaimer": "该段为一般性讨论，无当前书库原文依据。"},
            "discussion_mode": True,
            "unresolved_issues": [],
        },
        ensure_ascii=False,
    )


def _insufficient_run(api: TestClient, document_id: str, anchor: Any, session: dict) -> dict:
    """无证据拒答 Run：模型直接返回合法的 insufficient_evidence StudyAnswer。"""
    insufficient = json.dumps(
        {
            "status": "insufficient_evidence",
            "claims": [],
            "general_discussion": None,
            "discussion_mode": False,
            "unresolved_issues": ["未在当前书库中找到足够依据。"],
        },
        ensure_ascii=False,
    )
    get_run_manager().set_gateway_factory(
        lambda: FakeModelGateway(
            responses=[
                ModelResponse(
                    assistant_message={"role": "assistant", "content": insufficient},
                    finish_reason="stop",
                )
            ]
        )
    )
    created = _start_run(api, session["id"], anchor, query="书里有没有完全不存在的内容")
    run = _wait_terminal(api, created["run_id"])
    return run


# ---------------------------------------------------------------------------
# 支持度
# ---------------------------------------------------------------------------


def test_support_badge_in_final_payload_and_message(api: TestClient):  # noqa: ANN001
    document_id = _import_ready(api, ENGLISH)["document_id"]
    anchor = _anchor_for(document_id)
    session = _create_session(api, document_id, anchor)

    def final(request: Any) -> ModelResponse:
        return ModelResponse(
            assistant_message={"role": "assistant", "content": _answer_json(_span_id_from_read(request))},
            finish_reason="stop",
        )

    _script_evidence_flow(document_id, anchor, final)
    created = _start_run(api, session["id"], anchor)
    run = _wait_terminal(api, created["run_id"])
    assert run["status"] == "completed", run
    block = run["final_payload"]["answer_blocks"][0]
    assert block["support"] == "direct_text"

    messages = api.get(f"/api/v1/study/sessions/{session['id']}/messages").json()["items"]
    assistant = messages[-1]
    assert assistant["content"]["validated"] is True
    assert assistant["content"]["answer_blocks"][0]["support"] == "direct_text"
    assert assistant["content"]["answer_blocks"][0]["claim_id"] == "claim_1"
    assert assistant["content"]["discussion_mode"] is False
    assert assistant["content"]["disclaimer"] is None


# ---------------------------------------------------------------------------
# 拒答 → 一般性讨论（新 Run）
# ---------------------------------------------------------------------------


def test_general_discussion_creates_new_run_without_citations(api: TestClient):  # noqa: ANN001
    document_id = _import_ready(api, ENGLISH)["document_id"]
    anchor = _anchor_for(document_id)
    session = _create_session(api, document_id, anchor)
    refused = _insufficient_run(api, document_id, anchor, session)
    assert refused["status"] == "completed", refused
    assert refused["final_payload"]["status"] == "insufficient_evidence"
    original_request = dict(refused["request"])

    get_run_manager().set_gateway_factory(
        lambda: FakeModelGateway(
            responses=[
                ModelResponse(
                    assistant_message={"role": "assistant", "content": _discussion_answer()},
                    finish_reason="stop",
                )
            ]
        )
    )
    resp = api.post(f"/api/v1/study/runs/{refused['id']}/general-discussion")
    assert resp.status_code == 202, resp.text
    body = resp.json()
    assert body["run_id"] != refused["id"]
    assert body["session_id"] == session["id"]
    assert body["status"] == "pending"

    new_run = _wait_terminal(api, body["run_id"])
    assert new_run["status"] == "completed", new_run
    assert new_run["request"]["client_context"]["discussion_mode"] is True
    assert new_run["request"]["client_context"]["discussion_source_run_id"] == refused["id"]
    payload = new_run["final_payload"]
    assert payload is not None
    assert payload["discussion_mode"] is True
    assert payload["citations"] == []

    # 原 Run 不被改写
    old = api.get(f"/api/v1/study/runs/{refused['id']}").json()
    assert old["request"] == original_request
    assert old["final_payload"]["discussion_mode"] is False

    messages = api.get(f"/api/v1/study/sessions/{session['id']}/messages").json()["items"]
    last = messages[-1]
    assert last["run_id"] == body["run_id"]
    assert last["content"]["discussion_mode"] is True
    assert last["content"]["disclaimer"] == "该段为一般性讨论，无当前书库原文依据。"
    assert last["citations"] == []


def test_general_discussion_requires_refusal_run(api: TestClient):  # noqa: ANN001
    document_id = _import_ready(api, ENGLISH)["document_id"]
    anchor = _anchor_for(document_id)
    session = _create_session(api, document_id, anchor)

    def final(request: Any) -> ModelResponse:
        return ModelResponse(
            assistant_message={"role": "assistant", "content": _answer_json(_span_id_from_read(request))},
            finish_reason="stop",
        )

    _script_evidence_flow(document_id, anchor, final)
    created = _start_run(api, session["id"], anchor)
    answered = _wait_terminal(api, created["run_id"])
    assert answered["final_payload"]["status"] == "answered"

    resp = api.post(f"/api/v1/study/runs/{answered['id']}/general-discussion")
    assert resp.status_code == 422
    assert resp.json()["error"]["details"]["reason"] == "discussion_not_applicable"

    missing = api.post("/api/v1/study/runs/run_missing/general-discussion")
    assert missing.status_code == 404


def test_direct_loop_discussion_mode_from_client_context_and_textual_fact_rejected(api: TestClient):  # noqa: ANN001
    document_id = _import_ready(api, ENGLISH)["document_id"]
    anchor = _anchor_for(document_id)
    session = _create_session(api, document_id, anchor)

    def bad_discussion(request: Any) -> ModelResponse:  # noqa: ARG001
        return ModelResponse(
            assistant_message={
                "role": "assistant",
                "content": json.dumps(
                    {
                        "status": "insufficient_evidence",
                        "claims": [
                            {
                                "text": "无依据的原文结论",
                                "claim_type": "textual_fact",
                                "frame": "per_author",
                                "author_key": "plato",
                                "evidence_span_ids": [],
                            }
                        ],
                        "general_discussion": {"text": "讨论"},
                        "discussion_mode": True,
                    },
                    ensure_ascii=False,
                ),
            },
            finish_reason="stop",
        )

    get_run_manager().set_gateway_factory(lambda: FakeModelGateway(responses=[bad_discussion]))
    created = _start_run(api, session["id"], anchor, extra={"discussion_mode": True})
    assert created["status"] == "pending"
    run = _wait_terminal(api, created["run_id"])
    # discussion_mode 下 textual_fact 是 global 不可修复错误 → 校验失败，final_payload=null
    assert run["final_payload"] is None
    events = api.get(f"/api/v1/study/runs/{created['run_id']}/trace").json()["events"]
    failure = [e for e in events if e["event_type"] == "answer.validation_failed"][0]
    assert "general_discussion_invalid" in failure["payload"]["errors"]


def test_graph_discussion_mode_skips_evidence_gate(api: TestClient):  # noqa: ANN001
    settings = get_settings()
    settings.study_graph_enabled = True
    document_id = _import_ready(api, ENGLISH)["document_id"]
    anchor = _anchor_for(document_id)
    session = _create_session(api, document_id, anchor)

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

    def stop_call(request: Any) -> ModelResponse:  # noqa: ARG001
        return ModelResponse(
            assistant_message={"role": "assistant", "content": ""},
            finish_reason="stop",
        )

    def discussion_final(request: Any) -> ModelResponse:  # noqa: ARG001
        return ModelResponse(
            assistant_message={"role": "assistant", "content": _discussion_answer("图路径一般性讨论")},
            finish_reason="stop",
        )

    get_run_manager().set_gateway_factory(
        lambda: FakeModelGateway(responses=[resolve_call, stop_call, discussion_final])
    )
    created = _start_run(api, session["id"], anchor, extra={"discussion_mode": True})
    run = _wait_terminal(api, created["run_id"])
    assert run["status"] == "completed", run
    payload = run["final_payload"]
    assert payload is not None
    assert payload["discussion_mode"] is True
    assert payload["citations"] == []
    assert payload["warnings"]


def test_expand_retrieval_context_is_passed_to_loop(api: TestClient):  # noqa: ANN001
    document_id = _import_ready(api, ENGLISH)["document_id"]
    anchor = _anchor_for(document_id)
    session = _create_session(api, document_id, anchor)
    captured: list[Any] = []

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

    def final(request: Any) -> ModelResponse:
        captured.append(request)
        payload = _tool_observation(request, "search_exact")
        items = (payload.get("data") or {}).get("items") or []
        if not items:
            return ModelResponse(
                assistant_message={"role": "assistant", "content": "", "discussion_mode": None},
                finish_reason="stop",
            )
        return ModelResponse(
            assistant_message={"role": "assistant", "content": ""},
            finish_reason="stop",
        )

    get_run_manager().set_gateway_factory(
        lambda: FakeModelGateway(responses=[resolve_call, final, final])
    )
    created = _start_run(api, session["id"], anchor, extra={"expand_retrieval": True})
    _wait_terminal(api, created["run_id"])
    assert captured
    user_messages = [
        m["content"] for m in captured[0].messages if m.get("role") == "user"
    ]
    assert any("扩大检索" in content for content in user_messages)


def test_support_judge_audit_when_enabled(api: TestClient):  # noqa: ANN001
    settings = get_settings()
    settings.support_judge_enabled = True
    document_id = _import_ready(api, ENGLISH)["document_id"]
    anchor = _anchor_for(document_id)
    session = _create_session(api, document_id, anchor)

    def final(request: Any) -> ModelResponse:
        return ModelResponse(
            assistant_message={"role": "assistant", "content": _answer_json(_span_id_from_read(request))},
            finish_reason="stop",
        )

    def judge(request: Any) -> ModelResponse:  # noqa: ARG001
        return ModelResponse(
            assistant_message={
                "role": "assistant",
                "content": json.dumps(
                    [{"claim_id": "claim_1", "verdict": "supported", "reason": "引文直接支持"}],
                    ensure_ascii=False,
                ),
            },
            finish_reason="stop",
        )

    _script_evidence_flow(document_id, anchor, final, extra=[judge])
    created = _start_run(api, session["id"], anchor)
    run = _wait_terminal(api, created["run_id"])
    assert run["status"] == "completed", run
    payload = run["final_payload"]
    assert payload["answer_blocks"][0]["support"] == "direct_text"
    assert payload["support_audit"] == [
        {"claim_id": "claim_1", "verdict": "supported", "reason": "引文直接支持"}
    ]
