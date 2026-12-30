"""M10.3 locate 垂直切片：真实 Fixture + 真实 ToolRuntime + 事件落库。

验证：
- 脚本化模型驱动 resolve → search → read_span → draft，Span 真正物化；
- 越界坐标返回 INVALID_ARGUMENTS 供模型改参（v1.21）；哈希被篡改的 Span 仍以 SPAN_INTEGRITY_ERROR 立即停止；
- 事件写入 `agent_events`（sequence 连续、工具事件带 step）；
- 取消路径不发起新的模型调用；
- M10 只发事件、不推进 `study_runs` 状态（终态留给 M11）。
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest
from fastapi.testclient import TestClient

from app.config import PROJECT_ROOT
from app.domain.enums import RunStatus, StudyMode
from app.domain.harness import AgentLoopRequest, ModelResponse
from app.domain.models import BookScope
from app.harness.agent_loop import AgentLoop
from app.harness.cancellation import CancellationToken
from app.harness.events import EventEmitter, SqliteEventStore, event_sink_for, list_events
from app.harness.model_gateway import FakeModelGateway
from app.harness.tool_runtime import ToolRuntime
from app.repository import db as repo_db
from app.repository import study as study_repo
from app.repository.models import Block, Span
from tests.integration.test_events_and_runs import _anchor_for, _create_run_row
from tests.integration.test_import_api import _import_ready

FIXTURES = PROJECT_ROOT / "tests" / "fixtures"
ENGLISH = FIXTURES / "plato_republic_jowett_excerpt.epub"


@pytest.fixture
def api(client: TestClient, migrated_engine):  # noqa: ANN001, ARG001
    return client


def _first_paragraph(document_id: str) -> Block:
    with repo_db.get_session_factory()() as session:
        return (
            session.query(Block)
            .filter(Block.document_id == document_id, Block.block_type == "paragraph")
            .order_by(Block.reading_order)
            .first()
        )


def _search_hit_from(history: list[dict[str, Any]]) -> dict[str, Any]:
    """从最近一次工具 Observation 中取第一条 search_exact 命中。"""
    for message in reversed(history):
        if message.get("role") != "tool" or message.get("name") != "search_exact":
            continue
        payload = json.loads(message["content"])
        items = (payload.get("data") or {}).get("items") or []
        if items:
            return items[0]
    raise AssertionError("脚本缺少 search_exact 命中")


def _run_row(document_id: str, *, run_id: str) -> str:
    _create_run_row(f"session_m10_{run_id}", run_id)
    with repo_db.get_session_factory()() as session:
        run = study_repo.get_run(session, run_id)
        assert run is not None
        study_repo.transition_run(session, run, RunStatus.RUNNING)
        session.commit()
    return run_id


def test_locate_vertical_slice_materializes_span_and_delivers_draft(
    api: TestClient, migrated_engine  # noqa: ANN001, ARG001
):
    document_id = _import_ready(api, ENGLISH)["document_id"]
    anchor = _anchor_for(document_id)
    run_id = _run_row(document_id, run_id="run_m10_locate")
    emitter = EventEmitter(run_id, SqliteEventStore(repo_db.get_session_factory()))

    assert _first_paragraph(document_id) is not None

    def read_span_call(request: Any) -> ModelResponse:
        hit = _search_hit_from(request.messages)
        return ModelResponse(
            assistant_message={"role": "assistant", "content": ""},
            tool_calls=[
                {
                    "id": "call_read",
                    "name": "read_span",
                    "arguments": {"block_id": hit["block_id"], "start": hit["match_start"], "end": hit["match_end"]},
                }
            ],
            finish_reason="tool_calls",
        )

    model = FakeModelGateway(
        responses=[
            ModelResponse(
                assistant_message={"role": "assistant", "content": ""},
                tool_calls=[
                    {"id": "call_resolve", "name": "resolve_reading_context", "arguments": {"anchor": anchor.model_dump(mode="json")}}
                ],
                finish_reason="tool_calls",
            ),
            ModelResponse(
                assistant_message={"role": "assistant", "content": ""},
                tool_calls=[
                    {"id": "call_search", "name": "search_exact", "arguments": {"scope": {"document_ids": [document_id]}, "query": "Shadows", "limit": 3}}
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
    with ToolRuntime(event_sink=event_sink_for(emitter)) as runtime:
        loop = AgentLoop(
            model=model,
            tools=runtime,
            emitter=emitter,
            run_id=run_id,
            session_id=f"session_m10_{run_id}",
            cancel_token=CancellationToken(),
        )
        result = asyncio.run(
            loop.run(AgentLoopRequest(question="定位洞穴寓言的原文", mode=StudyMode.LOCATE, anchor=anchor, scope=BookScope(document_ids=[document_id])))
        )

    assert result.status == "draft", result
    assert result.validated is False
    assert result.steps == 4
    assert result.evidence_span_ids, "read_span 应收集证据 Span"
    span_id = result.evidence_span_ids[0]
    with repo_db.get_session_factory()() as session:
        span = session.get(Span, span_id)
        assert span is not None
        assert span.created_by_run_id == run_id
        span_block = session.get(Block, span.block_id)
        assert span_block is not None
        assert 0 <= span.start < span.end <= len(span_block.text)
        assert span_block.document_id == document_id

    events = list_events(SqliteEventStore(repo_db.get_session_factory()), run_id)
    assert [event.sequence for event in events] == list(range(len(events)))
    types = [event.event_type for event in events]
    assert types.count("model.started") == 4
    assert types.count("model.completed") == 4
    assert types.count("tool.started") == 3
    assert types.count("tool.finished") == 3
    tool_steps = [e.payload.get("step") for e in events if e.event_type == "tool.started"]
    assert tool_steps == [0, 1, 2]

    # M10 只发事件、不推进 Run 状态；终态由 M11 决定。
    with repo_db.get_session_factory()() as session:
        run = study_repo.get_run(session, run_id)
        assert run.status == RunStatus.RUNNING.value


def test_out_of_bounds_read_span_returns_invalid_arguments_for_self_correction(api: TestClient):  # noqa: ANN001
    """v1.21（N1.1）：坐标越界是可自我改参的 INVALID_ARGUMENTS，不物化 Span、不直接终止 Loop。"""
    document_id = _import_ready(api, ENGLISH)["document_id"]
    anchor = _anchor_for(document_id)
    run_id = _run_row(document_id, run_id="run_m10_oob")
    emitter = EventEmitter(run_id, SqliteEventStore(repo_db.get_session_factory()))
    block = _first_paragraph(document_id)

    def corrected_call(request: Any) -> ModelResponse:
        # 模型收到 INVALID_ARGUMENTS + block_length 后改参重试
        payload = json.loads(request.messages[-1]["content"])
        assert payload["error"]["code"] == "INVALID_ARGUMENTS"
        details = payload["error"]["details"]
        assert details["block_length"] == len(block.text)
        assert details["valid_range"] == [0, len(block.text)]
        return ModelResponse(
            assistant_message={"role": "assistant", "content": ""},
            tool_calls=[
                {"id": "call_fixed", "name": "read_span", "arguments": {"block_id": block.id, "start": 0, "end": len(block.text)}}
            ],
            finish_reason="tool_calls",
        )

    model = FakeModelGateway(
        responses=[
            ModelResponse(
                assistant_message={"role": "assistant", "content": ""},
                tool_calls=[
                    {"id": "call_forged", "name": "read_span", "arguments": {"block_id": block.id, "start": 0, "end": len(block.text) + 1}}
                ],
                finish_reason="tool_calls",
            ),
            corrected_call,
            ModelResponse(assistant_message={"role": "assistant", "content": "完成"}, finish_reason="stop"),
        ]
    )
    with ToolRuntime(event_sink=event_sink_for(emitter)) as runtime:
        result = asyncio.run(
            AgentLoop(model=model, tools=runtime, emitter=emitter, run_id=run_id).run(
                AgentLoopRequest(question="越界改参", mode=StudyMode.LOCATE, anchor=anchor, scope=BookScope(document_ids=[document_id]))
            )
        )
    assert result.status == "draft"
    assert result.evidence_span_ids
    with repo_db.get_session_factory()() as session:
        assert session.query(Span).filter(Span.block_id == block.id).count() == 1
    events = list_events(SqliteEventStore(repo_db.get_session_factory()), run_id)
    codes = [e.payload.get("code") for e in events if e.event_type == "tool.finished"]
    assert codes[0] == "INVALID_ARGUMENTS"
    assert codes[-1] is None


def test_tampered_quote_hash_still_stops_loop_with_integrity_error(api: TestClient):  # noqa: ANN001
    """哈希不一致（原文被改）仍是 SPAN_INTEGRITY_ERROR，Loop 立即停止。"""
    document_id = _import_ready(api, ENGLISH)["document_id"]
    anchor = _anchor_for(document_id)
    run_id = _run_row(document_id, run_id="run_m10_tampered")
    emitter = EventEmitter(run_id, SqliteEventStore(repo_db.get_session_factory()))
    block = _first_paragraph(document_id)
    # 先正常物化一个 Span，然后篡改 Block 原文
    from app.services import evidence as evidence_service

    with repo_db.get_session_factory()() as session:
        span = evidence_service.materialize_span(session, block_id=block.id, start=0, end=min(8, len(block.text)))
        session.commit()
        span_id = span.id
        live = session.get(Block, block.id)
        live.text = "篡改" + live.text
        session.commit()

    model = FakeModelGateway(
        responses=[
            ModelResponse(
                assistant_message={"role": "assistant", "content": ""},
                tool_calls=[
                    {"id": "call_tampered", "name": "read_span", "arguments": {"span_id": span_id}}
                ],
                finish_reason="tool_calls",
            ),
        ]
    )
    with ToolRuntime(event_sink=event_sink_for(emitter)) as runtime:
        result = asyncio.run(
            AgentLoop(model=model, tools=runtime, emitter=emitter, run_id=run_id).run(
                AgentLoopRequest(question="篡改引文", mode=StudyMode.LOCATE, anchor=anchor, scope=BookScope(document_ids=[document_id]))
            )
        )
    assert result.status == "failed"
    assert result.error_code == "SPAN_INTEGRITY_ERROR"
    assert len(model.requests) == 1
    events = list_events(SqliteEventStore(repo_db.get_session_factory()), run_id)
    assert events[-1].event_type == "tool.finished"
    assert events[-1].payload["code"] == "SPAN_INTEGRITY_ERROR"


def test_cancel_stops_before_next_model_call(api: TestClient):  # noqa: ANN001
    document_id = _import_ready(api, ENGLISH)["document_id"]
    anchor = _anchor_for(document_id)
    run_id = _run_row(document_id, run_id="run_m10_cancel")
    emitter = EventEmitter(run_id, SqliteEventStore(repo_db.get_session_factory()))
    token = CancellationToken()

    def cancel_after_first(request: Any) -> ModelResponse:  # noqa: ARG001
        token.cancel()
        return ModelResponse(
            assistant_message={"role": "assistant", "content": "已取消"},
            finish_reason="stop",
        )

    model = FakeModelGateway(
        responses=[
            ModelResponse(
                assistant_message={"role": "assistant", "content": ""},
                tool_calls=[{"id": "c1", "name": "search_exact", "arguments": {"scope": {"document_ids": [document_id]}, "query": "Shadows"}}],
                finish_reason="tool_calls",
            ),
            cancel_after_first,
        ]
    )
    with ToolRuntime(event_sink=event_sink_for(emitter)) as runtime:
        result = asyncio.run(
            AgentLoop(model=model, tools=runtime, emitter=emitter, run_id=run_id, cancel_token=token).run(
                AgentLoopRequest(question="q", mode=StudyMode.LOCATE, anchor=anchor, scope=BookScope(document_ids=[document_id]))
            )
        )
    assert result.status == "cancelled"
    assert len(model.requests) == 2  # 第二次请求后检查取消，不再请求第三次
