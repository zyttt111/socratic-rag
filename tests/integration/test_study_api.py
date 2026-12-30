"""M11 Study API / SSE / 取消 / resume / 启动恢复（DEVELOPMENT_SPEC 14.5–14.6，v1.8）。

离线：真实 Fixture EPUB + 真 SQLite 迁移 + 注入 `FakeModelGateway`。
"""

from __future__ import annotations

import json
import time
from typing import Any

import pytest
from fastapi.testclient import TestClient

from app.config import PROJECT_ROOT, get_settings
from app.domain.enums import RunStatus
from app.domain.harness import ModelResponse
from app.harness.model_gateway import FakeModelGateway
from app.harness.run_manager import get_run_manager
from app.repository import db as repo_db
from app.repository import study as study_repo
from app.repository.models import StudyRun, StudySession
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


def _create_session(api: TestClient, document_id: str, anchor: Any | None = None) -> dict:
    anchor = anchor or _anchor_for(document_id)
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


def _wait_terminal(api: TestClient, run_id: str, timeout: float = 5.0) -> dict:
    deadline = time.time() + timeout
    while time.time() < deadline:
        body = api.get(f"/api/v1/study/runs/{run_id}").json()
        if body["status"] in {"completed", "failed", "cancelled"}:
            return body
        time.sleep(0.02)
    raise AssertionError(f"run {run_id} 未达到终态")


def _start_run(api: TestClient, session_id: str, anchor: Any, query: str = "定位洞穴寓言的原文") -> dict:
    response = api.post(
        "/api/v1/study/runs",
        json={
            "session_id": session_id,
            "query": query,
            "mode": "locate",
            "anchor": anchor.model_dump(mode="json"),
            "client_context": {"hint_level": 0},
        },
    )
    assert response.status_code == 202, response.text
    return response.json()


def _parse_sse(text: str) -> list[dict[str, str]]:
    frames: list[dict[str, str]] = []
    current: dict[str, str] = {}
    for line in text.splitlines():
        if not line.strip():
            if current:
                frames.append(current)
                current = {}
            continue
        if line.startswith("event:"):
            current["event"] = line[len("event:"):].strip()
        elif line.startswith("id:"):
            current["id"] = line[len("id:"):].strip()
        elif line.startswith("data:"):
            current["data"] = line[len("data:"):].strip()
    if current:
        frames.append(current)
    return frames


# ---------------------------------------------------------------------------
# 会话
# ---------------------------------------------------------------------------


def test_session_create_is_idempotent_and_messages_restore_in_order(api: TestClient):  # noqa: ANN001
    document_id = _import_ready(api, ENGLISH)["document_id"]
    first = _create_session(api, document_id)
    second = _create_session(api, document_id)
    assert first["id"] == second["id"]
    assert second["message_count"] == 0
    assert second["requested_authors"] == []
    assert second["active_run_id"] is None

    get_resp = api.get(f"/api/v1/study/sessions/{first['id']}")
    assert get_resp.status_code == 200
    assert get_resp.json()["scope"]["document_ids"] == [document_id]

    messages = api.get(f"/api/v1/study/sessions/{first['id']}/messages").json()
    assert messages["items"] == []


def test_unknown_session_or_run_returns_404(api: TestClient):  # noqa: ANN001
    resp = api.get("/api/v1/study/sessions/session_missing")
    assert resp.status_code == 404
    assert resp.json()["error"]["code"] == "SESSION_NOT_FOUND"
    resp = api.get("/api/v1/study/runs/run_missing")
    assert resp.status_code == 404
    assert resp.json()["error"]["code"] == "RUN_NOT_FOUND"
    resp = api.post(
        "/api/v1/study/runs",
        json={"session_id": "session_missing", "query": "x", "mode": "locate"},
    )
    assert resp.status_code == 404
    assert resp.json()["error"]["code"] == "SESSION_NOT_FOUND"


def test_append_message_ordinal_keeps_same_second_order(api: TestClient):  # noqa: ANN001
    document_id = _import_ready(api, ENGLISH)["document_id"]
    session = _create_session(api, document_id)
    with repo_db.get_session_factory()() as db:
        for index in range(3):
            study_repo.append_message(
                db,
                session_id=session["id"],
                role="user" if index % 2 == 0 else "assistant",
                content={"text": f"m{index}"},
                origin="user" if index % 2 == 0 else "assistant",
            )
        db.commit()
    items = api.get(f"/api/v1/study/sessions/{session['id']}/messages").json()["items"]
    assert [item["ordinal"] for item in items] == [1, 2, 3]
    assert [item["content"]["text"] for item in items] == ["m0", "m1", "m2"]


# ---------------------------------------------------------------------------
# Run 校验
# ---------------------------------------------------------------------------


def test_create_run_validation_errors_do_not_create_rows(api: TestClient):  # noqa: ANN001
    document_id = _import_ready(api, ENGLISH)["document_id"]
    session = _create_session(api, document_id)
    anchor = _anchor_for(document_id)

    # 未配置模型（默认无 gateway_factory，MODEL_* 为空）
    resp = api.post(
        "/api/v1/study/runs",
        json={"session_id": session["id"], "query": "x", "mode": "locate", "anchor": anchor.model_dump(mode="json")},
    )
    assert resp.status_code == 409
    assert resp.json()["error"]["code"] == "PROVIDER_UNAVAILABLE"

    get_run_manager().set_gateway_factory(lambda: FakeModelGateway(responses=[]))
    # M14：close_read 已接入（不再返回 mode_not_available）；compare 未点名作者 → CONTEXT_REQUIRED
    resp = api.post(
        "/api/v1/study/runs",
        json={"session_id": session["id"], "query": "x", "mode": "compare"},
    )
    assert resp.status_code == 422
    assert resp.json()["error"]["code"] == "CONTEXT_REQUIRED"
    assert resp.json()["error"]["details"]["missing"] == ["author_keys"]

    # 缺少 anchor（会话本身也没有锚点时）
    no_anchor = api.post(
        "/api/v1/study/sessions",
        json={"anchor": None, "scope": {"document_ids": []}, "mode": "locate"},
    )
    assert no_anchor.status_code == 200, no_anchor.text
    resp = api.post(
        "/api/v1/study/runs",
        json={"session_id": no_anchor.json()["id"], "query": "x", "mode": "locate"},
    )
    assert resp.status_code == 422
    assert resp.json()["error"]["code"] == "CONTEXT_REQUIRED"
    assert resp.json()["error"]["details"]["missing"] == ["anchor"]

    with repo_db.get_session_factory()() as db:
        assert db.query(StudyRun).count() == 0


# ---------------------------------------------------------------------------
# 执行路径
# ---------------------------------------------------------------------------


def test_draft_run_completes_without_final_payload(api: TestClient):  # noqa: ANN001
    """非结构化最终消息（非 StudyAnswer JSON）在 M13a 后保留未校验 draft。"""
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
    assert created["status"] == "pending"
    assert created["events_url"] == f"/api/v1/study/runs/{created['run_id']}/events"

    run = _wait_terminal(api, created["run_id"])
    assert run["status"] == "completed"
    assert run["final_payload"] is None
    assert run["request"]["query"] == "定位洞穴寓言的原文"
    assert run["prompt_version"].startswith("locate-")
    assert run["model_name"] == "fake"
    assert run["started_at"] and run["ended_at"]

    messages = api.get(f"/api/v1/study/sessions/{session['id']}/messages").json()["items"]
    roles = [m["role"] for m in messages]
    assert roles == ["user", "assistant"]
    assistant = messages[-1]
    assert assistant["content"]["text"] == "草稿回答"
    assert assistant["content"]["validated"] is False
    assert assistant["content"]["draft"] is True
    assert assistant["citations"] == []

    events = api.get(f"/api/v1/study/runs/{created['run_id']}/trace").json()["events"]
    types = [e["event_type"] for e in events]
    assert types == [
        "run.started",
        "model.started",
        "model.completed",
        "answer.validation_failed",
        "run.completed",
    ]
    assert [e["sequence"] for e in events] == [0, 1, 2, 3, 4]
    failure = events[3]["payload"]
    assert failure["attempt"] == 0
    assert "answer_not_json" in failure["errors"]


def test_locate_run_over_api_collects_evidence_and_citations(api: TestClient):  # noqa: ANN001
    document_id = _import_ready(api, ENGLISH)["document_id"]
    anchor = _anchor_for(document_id)
    session = _create_session(api, document_id, anchor)

    def read_span_call(request: Any) -> ModelResponse:
        for message in reversed(request.messages):
            if message.get("role") == "tool" and message.get("name") == "search_exact":
                payload = json.loads(message["content"])
                items = (payload.get("data") or {}).get("items") or []
                assert items, "search_exact 应有命中"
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
        raise AssertionError("缺少 search_exact 观察")

    get_run_manager().set_gateway_factory(
        lambda: FakeModelGateway(
            responses=[
                ModelResponse(
                    assistant_message={"role": "assistant", "content": ""},
                    tool_calls=[
                        {
                            "id": "call_resolve",
                            "name": "resolve_reading_context",
                            "arguments": {"anchor": anchor.model_dump(mode="json")},
                        }
                    ],
                    finish_reason="tool_calls",
                ),
                ModelResponse(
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
                ),
                read_span_call,
                ModelResponse(
                    assistant_message={"role": "assistant", "content": "洞穴寓言的原文位于当前段落。"},
                    finish_reason="stop",
                ),
            ]
        )
    )
    created = _start_run(api, session["id"], anchor)
    run = _wait_terminal(api, created["run_id"])
    assert run["status"] == "completed"

    messages = api.get(f"/api/v1/study/sessions/{session['id']}/messages").json()["items"]
    assistant = messages[-1]
    assert assistant["content"]["evidence_span_ids"]
    assert assistant["citations"], "应生成证据卡片"
    card = assistant["citations"][0]
    assert card["exact_text"]
    assert card["block_id"]
    assert card["work_title"]

    events = api.get(f"/api/v1/study/runs/{created['run_id']}/trace").json()["events"]
    types = [e["event_type"] for e in events]
    assert types.count("tool.started") == 3
    assert types.count("tool.finished") == 3
    assert "evidence.collected" in types
    assert types.index("evidence.collected") < types.index("run.completed")
    assert [e["sequence"] for e in events] == list(range(len(events)))


def test_context_required_maps_to_needs_user_input_payload(api: TestClient):  # noqa: ANN001
    document_id = _import_ready(api, ENGLISH)["document_id"]
    anchor = _anchor_for(document_id)
    session = _create_session(api, document_id, anchor)
    get_run_manager().set_gateway_factory(
        lambda: FakeModelGateway(
            responses=[
                ModelResponse(
                    assistant_message={"role": "assistant", "content": ""},
                    tool_calls=[
                        {
                            "id": "call_bad",
                            "name": "resolve_reading_context",
                            "arguments": {
                                "anchor": anchor.model_copy(
                                    update={"block_id": "block_missing"}
                                ).model_dump(mode="json")
                            },
                        }
                    ],
                    finish_reason="tool_calls",
                )
            ]
        )
    )
    created = _start_run(api, session["id"], anchor)
    run = _wait_terminal(api, created["run_id"])
    assert run["status"] == "completed"
    assert run["final_payload"]["status"] == "needs_user_input"
    assert run["final_payload"]["error_code"] == "CONTEXT_REQUIRED"
    assert run["final_payload"]["warnings"] == ["CONTEXT_REQUIRED"]
    messages = api.get(f"/api/v1/study/sessions/{session['id']}/messages").json()["items"]
    assert messages[-1]["content"]["needs_user_input"] is True


def test_forged_span_fails_and_keeps_evidence_in_message(api: TestClient):  # noqa: ANN001
    """v1.21：越界坐标走 INVALID_ARGUMENTS 自我改参；这里验证模型不改参时最终熔断为
    TOO_MANY_TOOL_FAILURES，且已读证据保留在 system 消息里。"""
    document_id = _import_ready(api, ENGLISH)["document_id"]
    anchor = _anchor_for(document_id)
    session = _create_session(api, document_id, anchor)

    def forged_second_call(request: Any) -> ModelResponse:
        for message in reversed(request.messages):
            if message.get("role") == "tool" and message.get("name") == "search_exact":
                payload = json.loads(message["content"])
                hit = ((payload.get("data") or {}).get("items") or [])[0]
                block = api.get(f"/api/v1/blocks/{hit['block_id']}").json()
                length = len(block["text"])
                return ModelResponse(
                    assistant_message={"role": "assistant", "content": ""},
                    tool_calls=[
                        {
                            "id": "call_forged",
                            "name": "read_span",
                            "arguments": {
                                "block_id": hit["block_id"],
                                "start": 0,
                                "end": length + 1,
                            },
                        }
                    ],
                    finish_reason="tool_calls",
                )
        raise AssertionError("缺少 search_exact 观察")

    get_run_manager().set_gateway_factory(
        lambda: FakeModelGateway(
            responses=[
                ModelResponse(
                    assistant_message={"role": "assistant", "content": ""},
                    tool_calls=[
                        {
                            "id": "call_search",
                            "name": "search_exact",
                            "arguments": {
                                "scope": {"document_ids": [document_id]},
                                "query": "Shadows",
                                "limit": 2,
                            },
                        }
                    ],
                    finish_reason="tool_calls",
                ),
                forged_second_call,
                forged_second_call,
                forged_second_call,
            ]
        )
    )
    created = _start_run(api, session["id"], anchor)
    run = _wait_terminal(api, created["run_id"])
    assert run["status"] == "failed"
    assert run["error_code"] == "TOO_MANY_TOOL_FAILURES"
    assert run["final_payload"] is None
    messages = api.get(f"/api/v1/study/sessions/{session['id']}/messages").json()["items"]
    assert messages[-1]["role"] == "system"
    assert messages[-1]["content"]["error_code"] == "TOO_MANY_TOOL_FAILURES"


# ---------------------------------------------------------------------------
# 取消
# ---------------------------------------------------------------------------


def test_cancel_pending_run_directly_cancels(api: TestClient):  # noqa: ANN001
    document_id = _import_ready(api, ENGLISH)["document_id"]
    anchor = _anchor_for(document_id)
    session = _create_session(api, document_id, anchor)
    # 第一个 Run 占住单 worker（网关 sleep 等待），第二个保持 pending
    manager = get_run_manager()
    gate_calls = {"n": 0}

    def slow_gateway() -> FakeModelGateway:
        return FakeModelGateway(
            responses=[ModelResponse(assistant_message={"role": "assistant", "content": "慢"})],
            delay_seconds=0.5,
        )

    manager.set_gateway_factory(slow_gateway)
    first = _start_run(api, session["id"], anchor, query="第一个问题")
    second = _start_run(api, session["id"], anchor, query="第二个问题")
    pending = api.get(f"/api/v1/study/runs/{second['run_id']}").json()
    if pending["status"] == "pending":
        cancel = api.post(f"/api/v1/study/runs/{second['run_id']}/cancel")
        assert cancel.status_code == 200
        assert cancel.json()["status"] == "cancelled"
        events = api.get(f"/api/v1/study/runs/{second['run_id']}/trace").json()["events"]
        assert events[-1]["event_type"] == "run.cancelled"
    # 清理：等第一个 Run 结束
    _wait_terminal(api, first["run_id"])
    gate_calls["n"] += 1


def test_cancel_running_run_emits_run_cancelled_and_keeps_evidence(api: TestClient):  # noqa: ANN001
    import threading

    document_id = _import_ready(api, ENGLISH)["document_id"]
    anchor = _anchor_for(document_id)
    session = _create_session(api, document_id, anchor)
    slow_started = threading.Event()
    release = threading.Event()

    def read_span_call(request: Any) -> ModelResponse:
        for message in reversed(request.messages):
            if message.get("role") == "tool" and message.get("name") == "search_exact":
                payload = json.loads(message["content"])
                hit = ((payload.get("data") or {}).get("items") or [])[0]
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
        raise AssertionError("缺少 search_exact 观察")

    def slow_final(request: Any) -> ModelResponse:
        slow_started.set()
        release.wait(2.0)
        return ModelResponse(
            assistant_message={"role": "assistant", "content": "不应到达"},
            finish_reason="stop",
        )

    gateway = FakeModelGateway(
        responses=[
            ModelResponse(
                assistant_message={"role": "assistant", "content": ""},
                tool_calls=[
                    {
                        "id": "call_search",
                        "name": "search_exact",
                        "arguments": {
                            "scope": {"document_ids": [document_id]},
                            "query": "Shadows",
                            "limit": 2,
                        },
                    }
                ],
                finish_reason="tool_calls",
            ),
            read_span_call,
            slow_final,
        ]
    )
    get_run_manager().set_gateway_factory(lambda: gateway)
    created = _start_run(api, session["id"], anchor)
    assert slow_started.wait(3.0), "worker 未进入慢速模型调用"
    resp = api.post(f"/api/v1/study/runs/{created['run_id']}/cancel")
    assert resp.status_code == 200
    assert resp.json()["status"] == "running"
    release.set()
    run = _wait_terminal(api, created["run_id"])
    assert run["status"] == "cancelled"
    events = api.get(f"/api/v1/study/runs/{created['run_id']}/trace").json()["events"]
    assert events[-1]["event_type"] == "run.cancelled"
    assert any(e["event_type"] == "evidence.collected" for e in events)
    messages = api.get(f"/api/v1/study/sessions/{session['id']}/messages").json()["items"]
    assert messages[-1]["role"] == "system"
    assert messages[-1]["content"]["status"] == "cancelled"
    assert messages[-1]["content"]["evidence_span_ids"], "取消不丢已读证据"
    assert messages[-1]["citations"], "取消消息保留证据卡片"
    again = api.post(f"/api/v1/study/runs/{created['run_id']}/cancel")
    assert again.status_code == 200
    assert again.json()["status"] == "cancelled"


# ---------------------------------------------------------------------------
# SSE
# ---------------------------------------------------------------------------


def test_sse_replays_all_events_and_resumes_from_cursor(api: TestClient):  # noqa: ANN001
    document_id = _import_ready(api, ENGLISH)["document_id"]
    anchor = _anchor_for(document_id)
    session = _create_session(api, document_id, anchor)
    get_run_manager().set_gateway_factory(
        lambda: FakeModelGateway(
            responses=[
                ModelResponse(
                    assistant_message={"role": "assistant", "content": "草稿"},
                    finish_reason="stop",
                )
            ]
        )
    )
    created = _start_run(api, session["id"], anchor)
    _wait_terminal(api, created["run_id"])

    full = api.get(f"/api/v1/study/runs/{created['run_id']}/events")
    assert full.status_code == 200
    frames = _parse_sse(full.text)
    assert [f["id"] for f in frames] == ["0", "1", "2", "3", "4"]
    assert frames[0]["event"] == "run.started"
    assert frames[-1]["event"] == "run.completed"
    assert frames[-2]["event"] == "answer.validation_failed"
    envelope = json.loads(frames[0]["data"])
    assert set(envelope) == {"run_id", "sequence", "event_type", "created_at", "payload"}
    assert envelope["sequence"] == 0

    # after_sequence 续传：只收到 > 1 的事件
    resumed = api.get(
        f"/api/v1/study/runs/{created['run_id']}/events", params={"after_sequence": 1}
    )
    resumed_ids = [f["id"] for f in _parse_sse(resumed.text)]
    assert resumed_ids == ["2", "3", "4"]

    # Last-Event-ID 头优先于 after_sequence
    header_resumed = api.get(
        f"/api/v1/study/runs/{created['run_id']}/events",
        params={"after_sequence": 0},
        headers={"Last-Event-ID": "3"},
    )
    header_ids = [f["id"] for f in _parse_sse(header_resumed.text)]
    assert header_ids == ["4"]

    missing = api.get("/api/v1/study/runs/run_missing/events")
    assert missing.status_code == 404
    assert missing.json()["error"]["code"] == "RUN_NOT_FOUND"


# ---------------------------------------------------------------------------
# resume / trace / 启动恢复
# ---------------------------------------------------------------------------


def _make_awaiting_run(api: TestClient, document_id: str, anchor: Any, *, run_id: str) -> str:
    # 用 RunManager 注入网关创建正常 run，再手工把状态推进到 awaiting_confirmation
    get_run_manager().set_gateway_factory(
        lambda: FakeModelGateway(
            responses=[
                ModelResponse(
                    assistant_message={"role": "assistant", "content": "d"},
                    finish_reason="stop",
                )
            ]
        )
    )
    session = _create_session(api, document_id, anchor)
    with repo_db.get_session_factory()() as db:
        s = db.get(StudySession, session["id"])
        assert s is not None
        run = StudyRun(
            id=run_id,
            session_id=s.id,
            status=RunStatus.AWAITING_CONFIRMATION.value,
            request_json={"query": "q", "mode": "locate", "anchor": anchor.model_dump(mode="json")},
            model_name="fake",
            prompt_version="locate-test",
        )
        db.add(run)
        db.commit()
    return run_id


def test_resume_reject_completes_and_is_idempotent(api: TestClient):  # noqa: ANN001
    document_id = _import_ready(api, ENGLISH)["document_id"]
    anchor = _anchor_for(document_id)
    session = _create_session(api, document_id, anchor)
    run_id = _make_awaiting_run(api, document_id, anchor, run_id="run_awaiting_1")

    # 非 reject 在 M12 前不可用，且不改状态
    blocked = api.post(
        f"/api/v1/study/runs/{run_id}/resume",
        json={"proposal_id": "proposal_1", "decision": "approve"},
    )
    assert blocked.status_code == 422
    assert blocked.json()["error"]["details"]["reason"] == "graph_not_available"
    assert api.get(f"/api/v1/study/runs/{run_id}").json()["status"] == "awaiting_confirmation"

    resumed = api.post(
        f"/api/v1/study/runs/{run_id}/resume",
        json={"proposal_id": "proposal_1", "decision": "reject"},
    )
    assert resumed.status_code == 200
    body = resumed.json()
    assert body["status"] == "completed"
    assert body["final_payload"]["status"] == "insufficient_evidence"
    assert body["final_payload"]["resumed_decision"] == "reject"
    assert "用户拒绝了记忆提案。" in body["final_payload"]["warnings"]

    events = api.get(f"/api/v1/study/runs/{run_id}/trace").json()["events"]
    assert [e["event_type"] for e in events] == ["run.resumed", "run.completed"]
    assert [e["sequence"] for e in events] == [0, 1]

    # 重复 resume：幂等返回当前状态，不重复发事件
    again = api.post(
        f"/api/v1/study/runs/{run_id}/resume",
        json={"proposal_id": "proposal_1", "decision": "reject"},
    )
    assert again.status_code == 200
    assert again.json()["status"] == "completed"
    events_after = api.get(f"/api/v1/study/runs/{run_id}/trace").json()["events"]
    assert len(events_after) == 2

    messages = api.get(f"/api/v1/study/sessions/{session['id']}/messages").json()["items"]
    assert any(m["content"].get("resumed_decision") == "reject" for m in messages)

    # 非 awaiting_confirmation 的 Run resume 返回 422
    other = _create_session(api, document_id, anchor)
    get_run_manager().set_gateway_factory(
        lambda: FakeModelGateway(
            responses=[
                ModelResponse(
                    assistant_message={"role": "assistant", "content": "d"},
                    finish_reason="stop",
                )
            ]
        )
    )
    done = _start_run(api, other["id"], anchor)
    _wait_terminal(api, done["run_id"])
    invalid = api.post(
        f"/api/v1/study/runs/{done['run_id']}/resume",
        json={"decision": "reject"},
    )
    assert invalid.status_code == 422


def test_trace_merges_graph_trace_jsonl(api: TestClient):  # noqa: ANN001
    document_id = _import_ready(api, ENGLISH)["document_id"]
    anchor = _anchor_for(document_id)
    session = _create_session(api, document_id, anchor)
    get_run_manager().set_gateway_factory(
        lambda: FakeModelGateway(
            responses=[
                ModelResponse(
                    assistant_message={"role": "assistant", "content": "d"},
                    finish_reason="stop",
                )
            ]
        )
    )
    created = _start_run(api, session["id"], anchor)
    _wait_terminal(api, created["run_id"])

    path = get_settings().resolved_graph_trace_path
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps({"run_id": created["run_id"], "event": "graph.node.start", "node": "draft"})
        + "\n"
        + json.dumps({"run_id": "run_other", "event": "graph.node.start", "node": "x"})
        + "\n",
        encoding="utf-8",
    )
    trace = api.get(f"/api/v1/study/runs/{created['run_id']}/trace").json()
    assert trace["events"]
    assert [e["node"] for e in trace["graph_events"]] == ["draft"]

    # 节点事件只进 trace，不进 agent_events/SSE
    assert all(e["event_type"] != "graph.node.start" for e in trace["events"])


def test_general_discussion_endpoint_requires_refusal_run(api: TestClient):  # noqa: ANN001
    """M13b（v1.12）：一般性讨论仅对无证据拒答的已完成 Run 可用；其它 Run 422。"""
    document_id = _import_ready(api, ENGLISH)["document_id"]
    anchor = _anchor_for(document_id)
    session = _create_session(api, document_id, anchor)
    get_run_manager().set_gateway_factory(
        lambda: FakeModelGateway(
            responses=[
                ModelResponse(
                    assistant_message={"role": "assistant", "content": "d"},
                    finish_reason="stop",
                )
            ]
        )
    )
    created = _start_run(api, session["id"], anchor)
    _wait_terminal(api, created["run_id"])
    # 纯文本 draft 未通过校验 → final_payload=null，不是拒答终态
    resp = api.post(f"/api/v1/study/runs/{created['run_id']}/general-discussion")
    assert resp.status_code == 422
    assert resp.json()["error"]["details"]["reason"] == "discussion_not_applicable"


# ---------------------------------------------------------------------------
# 启动恢复（spec 8.7，D45）
# ---------------------------------------------------------------------------


def test_recover_interrupted_runs_three_branches(api: TestClient):  # noqa: ANN001
    with repo_db.get_session_factory()() as db:
        s = study_repo.create_session(
            db, anchor=None, scope=__import__("app.domain.models", fromlist=["BookScope"]).BookScope(), mode="locate", session_id="session_recover"
        )
        running = study_repo.create_run(db, session_id=s.id, model_name="fake", run_id="run_rec_running")
        study_repo.transition_run(db, running, RunStatus.RUNNING)
        study_repo.create_run(db, session_id=s.id, model_name="fake", run_id="run_rec_pending")
        awaiting = study_repo.create_run(db, session_id=s.id, model_name="fake", run_id="run_rec_awaiting")
        study_repo.transition_run(db, awaiting, RunStatus.RUNNING)
        study_repo.transition_run(db, awaiting, RunStatus.AWAITING_CONFIRMATION)
        db.commit()

    count = study_repo.recover_interrupted_runs()
    assert count == 2
    with repo_db.get_session_factory()() as db:
        assert study_repo.get_run(db, "run_rec_running").status == "failed"
        assert study_repo.get_run(db, "run_rec_running").error_code == "RUN_INTERRUPTED"
        assert study_repo.get_run(db, "run_rec_pending").status == "cancelled"
        assert study_repo.get_run(db, "run_rec_awaiting").status == "awaiting_confirmation"


def test_app_lifespan_recovers_runs_on_startup(tmp_path, monkeypatch):  # noqa: ANN001
    """经 TestClient lifespan 启动路径验证：running→failed(RUN_INTERRUPTED)。"""
    from app.main import create_app

    monkeypatch.setenv("APP_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("APP_DATABASE_URL", f"sqlite:///{tmp_path / 'startup.db'}")
    get_settings.cache_clear()
    repo_db.reset_engine()
    try:
        from alembic import command
        from alembic.config import Config

        cfg = Config(str(PROJECT_ROOT / "alembic.ini"))
        cfg.set_main_option("script_location", str(PROJECT_ROOT / "migrations"))
        cfg.set_main_option("sqlalchemy.url", get_settings().database_url)
        command.upgrade(cfg, "head")

        with repo_db.get_session_factory()() as db:
            s = study_repo.create_session(
                db, anchor=None, scope=__import__("app.domain.models", fromlist=["BookScope"]).BookScope(), mode="locate", session_id="session_startup"
            )
            run = study_repo.create_run(db, session_id=s.id, model_name="fake", run_id="run_startup")
            study_repo.transition_run(db, run, RunStatus.RUNNING)
            db.commit()

        with TestClient(create_app()) as c:
            body = c.get("/api/v1/study/runs/run_startup").json()
            assert body["status"] == "failed"
            assert body["error_code"] == "RUN_INTERRUPTED"
    finally:
        repo_db.reset_engine()
        get_settings.cache_clear()
