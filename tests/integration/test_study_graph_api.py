"""M12 LangGraph Study Graph 集成测试（真实 Fixture + SQLite + FakeGateway + checkpoints.db）。

覆盖：
- 开关默认 false（M11 直接 Loop 回归）；
- 开关 true：locate 全链路（resolve → search → read_span → draft_structured_answer → validate → final_payload）；
- 无证据 → insufficient_evidence，不进入 draft；
- repair ≤2 与不可修复错误直接终止；
- ask_user 中断 → resume(select) → 完成；
- await_confirmation → approve / edit_approve / reject；
- 重复 resume 幂等；
- 重启后 awaiting_confirmation 可 resume；
- graph.node.* 只进 graph_events，不进 agent_events。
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
from app.repository import db as repo_db
from app.repository import study as study_repo
from app.repository.models import Memory, MemoryProposal
from tests.integration.test_events_and_runs import _anchor_for
from tests.integration.test_import_api import _import_ready

FIXTURES = PROJECT_ROOT / "tests" / "fixtures"
ENGLISH = FIXTURES / "plato_republic_jowett_excerpt.epub"


@pytest.fixture
def api(client: TestClient, migrated_engine):  # noqa: ANN001, ARG001
    manager = get_run_manager()
    manager.set_gateway_factory(None)
    settings = get_settings()
    old = settings.study_graph_enabled
    settings.study_graph_enabled = True
    yield client
    settings.study_graph_enabled = old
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


def _wait_status(api: TestClient, run_id: str, statuses: set[str], timeout: float = 8.0) -> dict:
    deadline = time.time() + timeout
    while time.time() < deadline:
        body = api.get(f"/api/v1/study/runs/{run_id}").json()
        if body["status"] in statuses:
            return body
        time.sleep(0.02)
    raise AssertionError(f"run {run_id} 未到达 {statuses}，当前 {body['status']}")


def _tool_observation(request: Any, name: str) -> dict:
    for message in reversed(request.messages):
        if message.get("role") == "tool" and message.get("name") == name:
            return json.loads(message["content"])
    raise AssertionError(f"缺少 {name} 观察")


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


def _script_gateway(document_id: str, anchor: Any, final_factory: Any, *, extra: list[Any] | None = None) -> None:
    """构造 resolve → search_exact → read_span → final 的脚本；final_factory(request) 返回 ModelResponse。"""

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


def _span_from_read(request: Any) -> str:
    payload = _tool_observation(request, "read_span")
    return str(((payload.get("data") or {})).get("span_id"))


def _span_from_prompt(request: Any) -> str:
    """修复请求只有 system+user，证据 JSON 在 user 内容里（后接错误说明）。"""
    decoder = json.JSONDecoder()
    for message in request.messages:
        content = str(message.get("content") or "")
        start = content.find("[")
        if start == -1:
            continue
        try:
            items, _end = decoder.raw_decode(content[start:])
        except json.JSONDecodeError:
            continue
        if isinstance(items, list) and items and isinstance(items[0], dict) and items[0].get("span_id"):
            return str(items[0]["span_id"])
    raise AssertionError("prompt 中缺少证据 span_id")


# ---------------------------------------------------------------------------
# 图路径全链路
# ---------------------------------------------------------------------------


def test_graph_locate_run_writes_final_payload_and_events(api: TestClient):  # noqa: ANN001
    document_id = _import_ready(api, ENGLISH)["document_id"]
    anchor = _anchor_for(document_id)
    session = _create_session(api, document_id, anchor)

    def final(request: Any) -> ModelResponse:
        return ModelResponse(
            assistant_message={"role": "assistant", "content": _answer_json(_span_from_read(request))},
            finish_reason="stop",
        )

    _script_gateway(document_id, anchor, final)
    created = _start_run(api, session["id"], anchor)
    run = _wait_status(api, created["run_id"], {"completed", "failed", "cancelled"})
    assert run["status"] == "completed", run
    payload = run["final_payload"]
    assert payload is not None
    assert payload["status"] == "answered"
    assert payload["answer_blocks"][0]["claim_id"] == "claim_1"
    assert payload["citations"]

    events = api.get(f"/api/v1/study/runs/{created['run_id']}/trace").json()["events"]
    types = [event["event_type"] for event in events]
    assert "answer.ready" in types
    assert types[-1] == "run.completed"
    assert events[-1]["payload"]["validated"] is True
    assert "evidence.collected" in types

    trace = api.get(f"/api/v1/study/runs/{created['run_id']}/trace").json()
    assert trace["graph_events"], "graph_events 应包含节点 trace"
    assert any(item["node"] == "evidence_gate" for item in trace["graph_events"])
    assert all(not item["event_type"].startswith("graph.node") for item in trace["events"])
    assert not any(
        item.get("event", "").startswith("graph.node") for item in trace["events"]
    )


def test_graph_insufficient_evidence_skips_draft(api: TestClient):  # noqa: ANN001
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

    def draft(request: Any) -> ModelResponse:  # noqa: ARG001
        return ModelResponse(
            assistant_message={"role": "assistant", "content": ""},
            finish_reason="stop",
        )

    get_run_manager().set_gateway_factory(
        lambda: FakeModelGateway(
            responses=[
                resolve_call,
                ModelResponse(
                    assistant_message={"role": "assistant", "content": ""},
                    tool_calls=[
                        {
                            "id": "call_search",
                            "name": "search_exact",
                            "arguments": {
                                "scope": {"document_ids": [document_id]},
                                "query": "NoSuchTermZZZ",
                                "limit": 3,
                            },
                        }
                    ],
                    finish_reason="tool_calls",
                ),
                draft,
                draft,
            ]
        )
    )
    created = _start_run(api, session["id"], anchor, query="不存在的词")
    run = _wait_status(api, created["run_id"], {"completed", "failed", "cancelled"})
    assert run["status"] == "completed", run
    payload = run["final_payload"]
    assert payload is not None
    assert payload["status"] == "insufficient_evidence"
    assert payload["citations"] == []


# ---------------------------------------------------------------------------
# 修复循环
# ---------------------------------------------------------------------------


def test_graph_repair_succeeds_within_limit(api: TestClient):  # noqa: ANN001
    document_id = _import_ready(api, ENGLISH)["document_id"]
    anchor = _anchor_for(document_id)
    session = _create_session(api, document_id, anchor)

    def bad_answer(request: Any) -> ModelResponse:  # noqa: ARG001
        return ModelResponse(
            assistant_message={
                "role": "assistant",
                "content": json.dumps(
                    {
                        "status": "answered",
                        "claims": [],
                        "general_discussion": None,
                        "discussion_mode": False,
                        "unresolved_issues": [],
                    },
                    ensure_ascii=False,
                ),
            },
            finish_reason="stop",
        )

    def fixed_answer(request: Any) -> ModelResponse:
        span_id = _span_from_prompt(request)
        return ModelResponse(
            assistant_message={"role": "assistant", "content": _answer_json(span_id)},
            finish_reason="stop",
        )

    _script_gateway(document_id, anchor, bad_answer, extra=[fixed_answer])
    created = _start_run(api, session["id"], anchor)
    run = _wait_status(api, created["run_id"], {"completed", "failed", "cancelled"})
    assert run["status"] == "completed", run
    assert run["final_payload"]["status"] == "answered"
    events = api.get(f"/api/v1/study/runs/{created['run_id']}/trace").json()["events"]
    types = [event["event_type"] for event in events]
    assert "answer.validation_failed" in types
    assert types.count("answer.validation_failed") == 1
    assert "answer.ready" in types


def test_graph_repair_exhausted_after_two_attempts(api: TestClient):  # noqa: ANN001
    document_id = _import_ready(api, ENGLISH)["document_id"]
    anchor = _anchor_for(document_id)
    session = _create_session(api, document_id, anchor)

    def bad_answer(request: Any) -> ModelResponse:  # noqa: ARG001
        return ModelResponse(
            assistant_message={
                "role": "assistant",
                "content": json.dumps(
                    {
                        "status": "answered",
                        "claims": [],
                        "general_discussion": None,
                        "discussion_mode": False,
                        "unresolved_issues": [],
                    },
                    ensure_ascii=False,
                ),
            },
            finish_reason="stop",
        )

    _script_gateway(document_id, anchor, bad_answer, extra=[bad_answer, bad_answer])
    created = _start_run(api, session["id"], anchor)
    run = _wait_status(api, created["run_id"], {"completed", "failed", "cancelled"})
    assert run["status"] == "completed", run
    payload = run["final_payload"]
    assert payload is not None
    assert payload["status"] == "insufficient_evidence"
    events = api.get(f"/api/v1/study/runs/{created['run_id']}/trace").json()["events"]
    assert [event["event_type"] for event in events].count("answer.validation_failed") == 3


def test_graph_unfixable_error_skips_repair(api: TestClient):  # noqa: ANN001
    document_id = _import_ready(api, ENGLISH)["document_id"]
    anchor = _anchor_for(document_id)
    session = _create_session(api, document_id, anchor)

    def tampered(request: Any) -> ModelResponse:
        span_id = _span_from_read(request)
        with repo_db.get_session_factory()() as db:
            from app.repository.models import Block, Span

            span = db.get(Span, span_id)
            assert span is not None
            block = db.get(Block, span.block_id)
            assert block is not None
            block.text = "篡改" + block.text
            db.commit()
        return ModelResponse(
            assistant_message={"role": "assistant", "content": _answer_json(span_id)},
            finish_reason="stop",
        )

    _script_gateway(document_id, anchor, tampered)
    created = _start_run(api, session["id"], anchor)
    run = _wait_status(api, created["run_id"], {"completed", "failed", "cancelled"})
    assert run["status"] == "failed"
    assert run["error_code"] == "SPAN_INTEGRITY_ERROR"


# ---------------------------------------------------------------------------
# 中断与 resume
# ---------------------------------------------------------------------------


def _make_awaiting_ask_user(api: TestClient, document_id: str, anchor: Any) -> tuple[str, str]:
    """直接插入一个带无效 anchor 的 pending Run，触发 resolve_context 失败 → ask_user 中断。"""
    session = _create_session(api, document_id, anchor)
    bad_anchor = anchor.model_copy(update={"section_id": "sec_wrong"})
    run_id = f"run_ask_{document_id[-6:]}"
    with repo_db.get_session_factory()() as db:
        row = study_repo.create_run(
            db,
            session_id=session["id"],
            model_name="fake",
            run_id=run_id,
            request_json={
                "query": "定位原文",
                "mode": "locate",
                "anchor": bad_anchor.model_dump(mode="json"),
                "scope": {"document_ids": [document_id]},
                "client_context": {},
            },
        )
        db.commit()
        assert row.id == run_id
    get_run_manager().set_gateway_factory(lambda: FakeModelGateway(responses=[]))
    get_run_manager().submit(run_id)
    run = _wait_status(api, run_id, {"awaiting_confirmation", "completed", "failed"})
    assert run["status"] == "awaiting_confirmation", run
    return session["id"], run_id


def test_graph_ask_user_interrupt_resume_select(api: TestClient):  # noqa: ANN001
    document_id = _import_ready(api, ENGLISH)["document_id"]
    anchor = _anchor_for(document_id)
    session_id, run_id = _make_awaiting_ask_user(api, document_id, anchor)

    run = api.get(f"/api/v1/study/runs/{run_id}").json()
    assert run["status"] == "awaiting_confirmation"
    assert run["interrupt"]["kind"] == "ask_user"
    assert "section_id" in run["interrupt"]["missing"]
    assert len(run["interrupt"]["candidates"]) > 0

    # 非 select 被拒绝
    bad = api.post(
        f"/api/v1/study/runs/{run_id}/resume",
        json={"decision": "approve"},
    )
    assert bad.status_code == 422
    assert bad.json()["error"]["details"]["reason"] == "invalid_decision"

    # 不在候选中的 selected_choice 必须 422 且不改变挂起状态
    not_candidate = api.post(
        f"/api/v1/study/runs/{run_id}/resume",
        json={"decision": "select", "selected_choice": "blk_not_in_candidates"},
    )
    assert not_candidate.status_code == 422
    assert not_candidate.json()["error"]["details"]["reason"] == "invalid_decision"
    assert api.get(f"/api/v1/study/runs/{run_id}").json()["status"] == "awaiting_confirmation"

    # 真实可完成的检索 → 精读 → 校验通过脚本；必须验证恢复后带进 Loop 的是所选 Anchor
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

    def final(request: Any) -> ModelResponse:
        return ModelResponse(
            assistant_message={"role": "assistant", "content": _answer_json(_span_from_read(request))},
            finish_reason="stop",
        )

    gateway = FakeModelGateway(responses=[search_call, read_call, final])
    get_run_manager().set_gateway_factory(lambda: gateway)

    resumed = api.post(
        f"/api/v1/study/runs/{run_id}/resume",
        json={"decision": "select", "selected_choice": anchor.block_id},
    )
    assert resumed.status_code == 200, resumed.text
    done = _wait_status(api, run_id, {"completed", "failed", "cancelled"})
    assert done["status"] == "completed", done
    assert done["final_payload"]["status"] == "answered", done["final_payload"]
    assert done["final_payload"]["answer_blocks"]

    # 恢复后 AgentLoop 收到的上下文必须是用户选中的段落与正确章节，而非 None 或坏章节
    context_texts = [
        "\n".join(str(m.get("content") or "") for m in req.messages if m.get("role") in {"system", "user"})
        for req in gateway.requests
    ]
    assert context_texts, "恢复后没有发起模型调用"
    assert any(f"当前段落：{anchor.block_id}" in text for text in context_texts)
    assert any(f"当前章节：{anchor.section_id}" in text for text in context_texts)
    assert all("sec_wrong" not in text for text in context_texts)

    # 持久化消息必须是已校验结构化回答，而不是未校验草稿
    messages = api.get(f"/api/v1/study/sessions/{session_id}/messages").json()["items"]
    assistant_messages = [
        item for item in messages if item.get("run_id") == run_id and item["role"] == "assistant"
    ]
    assert assistant_messages
    last_content = assistant_messages[-1]["content"]
    assert last_content["validated"] is True
    assert last_content["draft"] is False
    assert last_content["answer_blocks"]

    events = api.get(f"/api/v1/study/runs/{run_id}/trace").json()["events"]
    types = [event["event_type"] for event in events]
    assert "run.awaiting_confirmation" in types
    assert "run.resumed" in types
    assert "run.completed" in types


def test_graph_ask_user_resume_author_key_candidate(api: TestClient):  # noqa: ANN001
    """compare 缺作者触发 ask_user：author_key 候选必须能 200 恢复并写入真实 author_key。"""
    document_id = _import_ready(api, ENGLISH)["document_id"]
    anchor = _anchor_for(document_id)
    session = _create_session(api, document_id, anchor)
    run_id = f"run_ask_author_{document_id[-6:]}"
    with repo_db.get_session_factory()() as db:
        study_repo.create_run(
            db,
            session_id=session["id"],
            model_name="fake",
            run_id=run_id,
            request_json={
                "query": "比较不同作者对正义的看法",
                "mode": "compare",
                "anchor": None,
                "scope": {"author_keys": []},
                "client_context": {},
            },
        )
        db.commit()

    get_run_manager().set_gateway_factory(lambda: FakeModelGateway(responses=[]))
    get_run_manager().submit(run_id)
    run = _wait_status(api, run_id, {"awaiting_confirmation", "completed", "failed"})
    assert run["status"] == "awaiting_confirmation", run
    assert run["interrupt"]["kind"] == "ask_user"
    assert run["interrupt"]["missing"] == ["author_keys"]
    author_candidates = [
        item for item in run["interrupt"]["candidates"] if item.get("author_key")
    ]
    assert author_candidates, run["interrupt"]

    target_author = author_candidates[0]["author_key"]
    gateway = FakeModelGateway(
        responses=[
            ModelResponse(
                assistant_message={"role": "assistant", "content": "未找到足够依据。"},
                finish_reason="stop",
            )
            for _ in range(4)
        ]
    )
    get_run_manager().set_gateway_factory(lambda: gateway)

    resumed = api.post(
        f"/api/v1/study/runs/{run_id}/resume",
        json={"decision": "select", "selected_choice": target_author},
    )
    assert resumed.status_code == 200, resumed.text
    done = _wait_status(api, run_id, {"completed", "failed", "cancelled"})
    assert done["status"] == "completed", done

    # 恢复后必须进入 run_agent_loop，且 prompt 里的点名作者是所选 author_key，
    # 不能是字面量 "author_keys"（旧 bug 会把字段名当作者塞进 scope.author_keys）
    context_texts = [
        "\n".join(str(m.get("content") or "") for m in req.messages if m.get("role") in {"system", "user"})
        for req in gateway.requests
    ]
    assert context_texts, "作者选择恢复后未进入 run_agent_loop"
    assert any(f"本次点名作者为 {target_author}（author_keys）" in text for text in context_texts)
    assert all("本次点名作者为 author_keys" not in text for text in context_texts)


def test_graph_await_confirmation_approve_and_memory(api: TestClient):  # noqa: ANN001
    document_id = _import_ready(api, ENGLISH)["document_id"]
    anchor = _anchor_for(document_id)
    session = _create_session(api, document_id, anchor)

    def final(request: Any) -> ModelResponse:
        return ModelResponse(
            assistant_message={"role": "assistant", "content": _answer_json(_span_from_read(request))},
            finish_reason="stop",
        )

    _script_gateway(document_id, anchor, final)
    created = _start_run(api, session["id"], anchor, query="请记住洞穴寓言")
    run = _wait_status(api, created["run_id"], {"awaiting_confirmation", "completed", "failed"})
    assert run["status"] == "awaiting_confirmation", run
    info = run["interrupt"]
    assert info["kind"] == "await_confirmation"
    proposal_id = info["proposal_id"]
    assert proposal_id and proposal_id.startswith("proposal_")

    with repo_db.get_session_factory()() as db:
        proposal = db.get(MemoryProposal, proposal_id)
        assert proposal is not None
        assert proposal.status == "pending"

    resumed = api.post(
        f"/api/v1/study/runs/{created['run_id']}/resume",
        json={"proposal_id": proposal_id, "decision": "approve"},
    )
    assert resumed.status_code == 200, resumed.text
    done = _wait_status(api, created["run_id"], {"completed", "failed", "cancelled"})
    assert done["status"] == "completed"
    assert done["final_payload"]["memory_proposals"] == [
        {"proposal_id": proposal_id, "status": "approved"}
    ]
    with repo_db.get_session_factory()() as db:
        proposal = db.get(MemoryProposal, proposal_id)
        assert proposal.status == "approved"
        memory = db.get(Memory, f"memory_{proposal_id}")
        assert memory is not None
        assert memory.status == "active"
        assert memory.payload.get("source_proposal_id") == proposal_id

    # 重复 resume：幂等
    again = api.post(
        f"/api/v1/study/runs/{created['run_id']}/resume",
        json={"proposal_id": proposal_id, "decision": "approve"},
    )
    assert again.status_code == 200
    assert again.json()["status"] == "completed"
    with repo_db.get_session_factory()() as db:
        assert db.query(Memory).count() == 1


def test_graph_await_confirmation_edit_approve_and_reject(api: TestClient):  # noqa: ANN001
    document_id = _import_ready(api, ENGLISH)["document_id"]
    anchor = _anchor_for(document_id)
    session = _create_session(api, document_id, anchor)

    def final(request: Any) -> ModelResponse:
        return ModelResponse(
            assistant_message={"role": "assistant", "content": _answer_json(_span_from_read(request))},
            finish_reason="stop",
        )

    _script_gateway(document_id, anchor, final)
    created = _start_run(api, session["id"], anchor, query="保存这个结论")
    run = _wait_status(api, created["run_id"], {"awaiting_confirmation", "completed", "failed"})
    assert run["status"] == "awaiting_confirmation"
    proposal_id = run["interrupt"]["proposal_id"]

    mismatch = api.post(
        f"/api/v1/study/runs/{created['run_id']}/resume",
        json={"proposal_id": "proposal_wrong", "decision": "approve"},
    )
    assert mismatch.status_code == 422
    assert mismatch.json()["error"]["details"]["reason"] == "proposal_mismatch"

    resumed = api.post(
        f"/api/v1/study/runs/{created['run_id']}/resume",
        json={
            "proposal_id": proposal_id,
            "decision": "edit_approve",
            "edited_payload": {"summary": "用户编辑后的摘要"},
        },
    )
    assert resumed.status_code == 200, resumed.text
    done = _wait_status(api, created["run_id"], {"completed", "failed", "cancelled"})
    assert done["status"] == "completed"
    with repo_db.get_session_factory()() as db:
        memory = db.get(Memory, f"memory_{proposal_id}")
        assert memory is not None
        assert memory.payload.get("summary") == "用户编辑后的摘要"


# ---------------------------------------------------------------------------
# 重启恢复与 checkpoint
# ---------------------------------------------------------------------------


def test_graph_awaiting_confirmation_survives_restart(api: TestClient):  # noqa: ANN001
    document_id = _import_ready(api, ENGLISH)["document_id"]
    anchor = _anchor_for(document_id)
    session = _create_session(api, document_id, anchor)

    def final(request: Any) -> ModelResponse:
        return ModelResponse(
            assistant_message={"role": "assistant", "content": _answer_json(_span_from_read(request))},
            finish_reason="stop",
        )

    _script_gateway(document_id, anchor, final)
    created = _start_run(api, session["id"], anchor, query="记住这段")
    run = _wait_status(api, created["run_id"], {"awaiting_confirmation", "completed", "failed"})
    assert run["status"] == "awaiting_confirmation"
    proposal_id = run["interrupt"]["proposal_id"]

    # 模拟重启：重建 RunManager（不删除 checkpoint 文件）
    manager = get_run_manager()
    manager.shutdown(wait=True)
    from app.harness.run_manager import reset_run_manager

    reset_run_manager()
    new_manager = get_run_manager()
    new_manager.set_gateway_factory(lambda: FakeModelGateway(responses=[]))

    resumed = api.post(
        f"/api/v1/study/runs/{created['run_id']}/resume",
        json={"proposal_id": proposal_id, "decision": "reject"},
    )
    assert resumed.status_code == 200, resumed.text
    done = _wait_status(api, created["run_id"], {"completed", "failed", "cancelled"})
    assert done["status"] == "completed"
    assert "用户拒绝了记忆提案。" in done["final_payload"]["warnings"]


def test_graph_checkpoint_missing_returns_422(api: TestClient):  # noqa: ANN001
    document_id = _import_ready(api, ENGLISH)["document_id"]
    anchor = _anchor_for(document_id)
    session_id, run_id = _make_awaiting_ask_user(api, document_id, anchor)

    # 删除 checkpoint 文件
    path = get_settings().resolved_checkpoint_path
    if path.exists():
        path.unlink()

    response = api.post(
        f"/api/v1/study/runs/{run_id}/resume",
        json={"decision": "select", "selected_choice": anchor.block_id},
    )
    assert response.status_code == 422
    assert response.json()["error"]["details"]["reason"] == "checkpoint_missing"
    assert api.get(f"/api/v1/study/runs/{run_id}").json()["status"] == "awaiting_confirmation"


def test_graph_switch_disabled_keeps_direct_loop(api: TestClient):  # noqa: ANN001
    settings = get_settings()
    settings.study_graph_enabled = False
    document_id = _import_ready(api, ENGLISH)["document_id"]
    anchor = _anchor_for(document_id)
    session = _create_session(api, document_id, anchor)
    get_run_manager().set_gateway_factory(
        lambda: FakeModelGateway(
            responses=[
                ModelResponse(
                    assistant_message={"role": "assistant", "content": "草稿回答"},
                    finish_reason="stop",
                )
            ]
        )
    )
    created = _start_run(api, session["id"], anchor)
    run = _wait_status(api, created["run_id"], {"completed", "failed", "cancelled"})
    assert run["status"] == "completed"
    trace = api.get(f"/api/v1/study/runs/{created['run_id']}/trace").json()
    assert trace["graph_events"] == []
