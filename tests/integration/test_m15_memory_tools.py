"""M15 记忆工具、召回与直接 Loop 确认闭环测试（DEVELOPMENT_SPEC 10.8–10.9、13、14.5，v1.14）。"""

from __future__ import annotations

import asyncio
import time
from typing import Any

import pytest
from fastapi.testclient import TestClient

from app.config import PROJECT_ROOT
from app.domain.enums import StudyMode
from app.domain.harness import AgentLoopRequest, ModelResponse
from app.domain.models import BookScope
from app.domain.spans import text_hash
from app.harness.agent_loop import build_initial_messages
from app.harness.model_gateway import FakeModelGateway
from app.harness.run_manager import get_run_manager
from app.harness.tool_runtime import ToolRuntime
from app.repository import db as repo_db
from app.repository.models import Block, Memory, MemoryProposal, Span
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


def _first_span(document_id: str) -> str:
    anchor = _anchor_for(document_id)
    with repo_db.get_session_factory()() as session:
        block = session.get(Block, anchor.block_id)
        span = Span(
            id=f"span_m15_{block.id[:8]}",
            block_id=block.id,
            start=0,
            end=min(8, len(block.text)),
            quote_hash=text_hash(block.text[: min(8, len(block.text))]),
            source_role=block.source_role,
        )
        session.merge(span)
        session.commit()
        return span.id


def _wait_status(api: TestClient, run_id: str, statuses: set[str], timeout: float = 6.0) -> dict:
    deadline = time.time() + timeout
    while time.time() < deadline:
        body = api.get(f"/api/v1/study/runs/{run_id}").json()
        if body["status"] in statuses:
            return body
        time.sleep(0.02)
    raise AssertionError(f"run {run_id} 未达到 {statuses}")


# ---------------------------------------------------------------------------
# 工具：get_learner_memory / propose_memory_write
# ---------------------------------------------------------------------------


def test_get_learner_memory_tool_filters_active_and_work(api: TestClient):  # noqa: ANN001
    document_id = _import_ready(api, ENGLISH)["document_id"]
    work_id = api.get(f"/api/v1/documents/{document_id}").json()["work_id"]
    with repo_db.get_session_factory()() as session:
        session.add_all(
            [
                Memory(
                    id="mem_active",
                    memory_type="learner_note",
                    payload={"text": "active 记忆"},
                    status="active",
                    scope_work_id=work_id,
                ),
                Memory(
                    id="mem_revoked",
                    memory_type="learner_note",
                    payload={"text": "revoked 记忆"},
                    status="revoked",
                    scope_work_id=work_id,
                ),
                Memory(
                    id="mem_other",
                    memory_type="learner_note",
                    payload={"text": "其他书"},
                    status="active",
                    scope_work_id="work_other",
                ),
                MemoryProposal(
                    id="prop_pending",
                    memory_type="learner_note",
                    payload={"text": "pending"},
                    status="pending",
                    scope_work_id=work_id,
                ),
            ]
        )
        session.commit()

    with ToolRuntime() as runtime:
        result = asyncio.run(
            runtime.execute("get_learner_memory", {"work_id": work_id})
        )
    assert result.ok is True, result.error
    ids = [item["id"] for item in result.data["items"]]
    assert ids == ["mem_active"]


def test_propose_memory_write_only_creates_pending_proposal(api: TestClient):  # noqa: ANN001
    document_id = _import_ready(api, ENGLISH)["document_id"]
    work_id = api.get(f"/api/v1/documents/{document_id}").json()["work_id"]
    span_id = _first_span(document_id)

    with ToolRuntime() as runtime:
        result = asyncio.run(
            runtime.execute(
                "propose_memory_write",
                {
                    "memory_type": "concept_card",
                    "payload": {"concept_name": "洞穴", "work_id": work_id},
                    "evidence_span_ids": [span_id],
                    "reason": "用户要求保存",
                },
                context=_ctx(evidence_whitelist=frozenset({span_id})),
            )
        )
        assert result.ok is True, result.error
        proposal_id = result.data["proposal_id"]
        assert result.data["status"] == "pending"
        assert result.data["memory_type"] == "concept_card"

        # 白名单外 Span 被拒绝
        rejected = asyncio.run(
            runtime.execute(
                "propose_memory_write",
                {
                    "memory_type": "concept_card",
                    "payload": {"concept_name": "洞穴", "work_id": work_id},
                    "evidence_span_ids": [span_id],
                },
                context=_ctx(evidence_whitelist=frozenset()),
            )
        )
        assert rejected.ok is False
        assert rejected.error.code == "INVALID_ARGUMENTS"
        # 空证据被拒绝
        empty = asyncio.run(
            runtime.execute(
                "propose_memory_write",
                {
                    "memory_type": "concept_card",
                    "payload": {"concept_name": "洞穴", "work_id": work_id},
                    "evidence_span_ids": [],
                },
            )
        )
        assert empty.ok is False

    with repo_db.get_session_factory()() as session:
        proposal = session.get(MemoryProposal, proposal_id)
        assert proposal is not None
        assert proposal.status == "pending"
        assert proposal.scope_work_id == work_id
        assert proposal.evidence == [{"span_id": span_id, "status": "active"}]
        assert session.query(Memory).count() == 0  # 工具不写正式记忆


def _ctx(*, evidence_whitelist: frozenset[str] | None = None):
    from app.harness.tool_runtime import ToolContext

    return ToolContext(evidence_whitelist=evidence_whitelist)


def test_learner_memory_injected_into_context_block():
    request = AgentLoopRequest(
        question="继续",
        mode=StudyMode.LOCATE,
        scope=BookScope(),
        learner_memory=[
            {
                "memory_id": "mem_1",
                "memory_type": "concept_card",
                "concept_name": "洞穴",
                "ai_summary": "AI 摘要",
                "learner_paraphrase": "我的复述",
            }
        ],
    )
    messages = build_initial_messages(request)
    content = messages[-1]["content"]
    assert "已确认的学习记忆" in content
    assert "洞穴" in content
    assert "AI 摘要" in content
    assert "我的复述" in content


# ---------------------------------------------------------------------------
# 直接 Loop：propose_memory_write → awaiting_confirmation → resume
# ---------------------------------------------------------------------------


def _answer_json(span_id: str) -> str:
    return (
        '{"status": "answered", "claims": [{"text": "洞穴寓言", '
        '"claim_type": "textual_fact", "frame": "per_author", "author_key": "plato", '
        f'"evidence_span_ids": ["{span_id}"]}}], '
        '"general_discussion": null, "discussion_mode": false, "unresolved_issues": []}'
    )


def _tool_response(name: str, arguments: dict[str, Any], call_id: str) -> ModelResponse:
    return ModelResponse(
        assistant_message={"role": "assistant", "content": ""},
        tool_calls=[{"id": call_id, "name": name, "arguments": arguments}],
        finish_reason="tool_calls",
    )


def test_direct_loop_propose_memory_enters_awaiting_confirmation_and_resumes(api: TestClient):  # noqa: ANN001
    document_id = _import_ready(api, ENGLISH)["document_id"]
    anchor = _anchor_for(document_id)
    span_id = _first_span(document_id)

    def read_call(request: Any) -> ModelResponse:  # noqa: ARG001
        return _tool_response(
            "read_span",
            {"span_id": span_id},
            "call_read",
        )

    def propose_call(request: Any) -> ModelResponse:  # noqa: ARG001
        return _tool_response(
            "propose_memory_write",
            {
                "memory_type": "concept_card",
                "payload": {
                    "concept_name": "洞穴",
                    "work_id": anchor.work_id,
                    "ai_summary": "洞穴寓言",
                },
                "evidence_span_ids": [span_id],
                "reason": "用户要求保存",
            },
            "call_propose",
        )

    def final(request: Any) -> ModelResponse:  # noqa: ARG001
        return ModelResponse(
            assistant_message={"role": "assistant", "content": _answer_json(span_id)},
            finish_reason="stop",
        )

    manager = get_run_manager()
    manager.set_gateway_factory(
        lambda: FakeModelGateway(responses=[read_call, propose_call, final])
    )
    session = api.post(
        "/api/v1/study/sessions",
        json={
            "anchor": anchor.model_dump(mode="json"),
            "scope": {"document_ids": [document_id]},
            "mode": "locate",
        },
    ).json()
    created = api.post(
        "/api/v1/study/runs",
        json={
            "session_id": session["id"],
            "query": "请记住洞穴寓言",
            "mode": "locate",
            "anchor": anchor.model_dump(mode="json"),
        },
    )
    assert created.status_code == 202, created.text
    run = _wait_status(
        api, created.json()["run_id"], {"awaiting_confirmation", "completed", "failed"}
    )
    assert run["status"] == "awaiting_confirmation", run
    interrupt = run["interrupt"]
    assert interrupt["kind"] == "await_confirmation"
    proposal_id = interrupt["proposal_id"]
    assert proposal_id.startswith("proposal_")

    # 批准：直接 Loop 的 resume 创建 active 记忆
    resumed = api.post(
        f"/api/v1/study/runs/{created.json()['run_id']}/resume",
        json={"proposal_id": proposal_id, "decision": "approve"},
    )
    assert resumed.status_code == 200, resumed.text
    done = _wait_status(api, created.json()["run_id"], {"completed", "failed"})
    assert done["status"] == "completed"
    assert done["final_payload"]["memory_proposals"] == [
        {"proposal_id": proposal_id, "status": "approved"}
    ]
    with repo_db.get_session_factory()() as session:
        memory = session.get(Memory, f"memory_{proposal_id}")
        assert memory is not None
        assert memory.status == "active"
        assert memory.source_proposal_id == proposal_id
        assert memory.scope_work_id == anchor.work_id


def test_direct_loop_reject_proposal(api: TestClient):  # noqa: ANN001
    document_id = _import_ready(api, ENGLISH)["document_id"]
    anchor = _anchor_for(document_id)
    span_id = _first_span(document_id)

    def read_call(request: Any) -> ModelResponse:  # noqa: ARG001
        return _tool_response("read_span", {"span_id": span_id}, "call_read")

    def propose_call(request: Any) -> ModelResponse:  # noqa: ARG001
        return _tool_response(
            "propose_memory_write",
            {
                "memory_type": "open_question",
                "payload": {"question": "这里的洞穴指什么？"},
                "evidence_span_ids": [span_id],
            },
            "call_propose",
        )

    def final(request: Any) -> ModelResponse:  # noqa: ARG001
        return ModelResponse(
            assistant_message={"role": "assistant", "content": _answer_json(span_id)},
            finish_reason="stop",
        )

    manager = get_run_manager()
    manager.set_gateway_factory(
        lambda: FakeModelGateway(responses=[read_call, propose_call, final])
    )
    session = api.post(
        "/api/v1/study/sessions",
        json={
            "anchor": anchor.model_dump(mode="json"),
            "scope": {"document_ids": [document_id]},
            "mode": "locate",
        },
    ).json()
    created = api.post(
        "/api/v1/study/runs",
        json={
            "session_id": session["id"],
            "query": "保存这个问题",
            "mode": "locate",
            "anchor": anchor.model_dump(mode="json"),
        },
    ).json()
    run = _wait_status(api, created["run_id"], {"awaiting_confirmation", "completed", "failed"})
    assert run["status"] == "awaiting_confirmation"
    proposal_id = run["interrupt"]["proposal_id"]

    resumed = api.post(
        f"/api/v1/study/runs/{created['run_id']}/resume",
        json={"proposal_id": proposal_id, "decision": "reject"},
    )
    assert resumed.status_code == 200, resumed.text
    done = _wait_status(api, created["run_id"], {"completed", "failed"})
    assert done["status"] == "completed"
    with repo_db.get_session_factory()() as session:
        proposal = session.get(MemoryProposal, proposal_id)
        assert proposal is not None and proposal.status == "rejected"
        assert session.query(Memory).count() == 0
