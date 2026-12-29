"""M10 最小 Agent Loop（spec 9.5–9.8）：步数、熔断、取消、策略门禁、事件与历史回放。

全部离线：FakeModelGateway 脚本化响应 + stub 工具（超时/失败由自定义 handler 注入）。
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest
from langchain_core.messages import convert_to_messages
from pydantic import BaseModel, ConfigDict

from app.agent.prompts import (
    PromptError,
    load_prompt,
    placeholders,
    prompt_path,
    validate_placeholders,
)
from app.config import Settings
from app.domain.enums import StudyMode
from app.domain.harness import AgentLoopRequest, AgentLoopResult, ModelRequest
from app.domain.models import BookScope
from app.harness.agent_loop import (
    NEEDS_USER_INPUT,
    RETRIEVAL_STRATEGIES,
    STOP_ON_FAILURE,
    AgentLoop,
    build_initial_messages,
)
from app.harness.cancellation import CancellationToken
from app.harness.model_gateway import FakeModelGateway, GatewayError
from app.harness.tool_runtime import ToolRuntime, ToolSpec
from app.services.errors import ServiceError


class _SessionStub:
    def commit(self) -> None:
        pass

    def rollback(self) -> None:
        pass

    def close(self) -> None:
        pass


class _RecordingEmitter:
    """记录 Loop 发出的事件；不写库。"""

    def __init__(self) -> None:
        self.events: list[tuple[str, dict[str, Any]]] = []

    def emit(self, event_type: str, payload: dict[str, Any]) -> None:
        self.events.append((event_type, payload))


def _response(
    content: str = "",
    tool_calls: list[dict[str, Any]] | None = None,
    finish_reason: str = "stop",
    usage: dict[str, int] | None = None,
) -> Any:
    from app.domain.harness import ModelResponse

    return ModelResponse(
        assistant_message={"role": "assistant", "content": content},
        tool_calls=tool_calls or [],
        finish_reason=finish_reason,
        usage=usage or {},
    )


def _call(name: str, arguments: dict[str, Any], call_id: str = "") -> dict[str, Any]:
    return {"id": call_id, "name": name, "arguments": arguments}


class _AnyArgs(BaseModel):
    """stub 工具参数：接受任意字典，验证的是 Loop 而不是 Pydantic 形状。"""

    model_config = ConfigDict(extra="allow")


def _runtime_with(handlers: dict[str, Any], settings: Settings) -> ToolRuntime:
    rt = ToolRuntime(settings=settings, session_factory=_SessionStub)
    for name, handler in handlers.items():
        rt.register(
            ToolSpec(
                name=name,
                description="stub",
                args_model=_AnyArgs,
                permission="read_only",
                handler=handler,
            )
        )
    return rt


def _fixed(data: dict[str, Any]) -> Any:
    def inner(session, args, context):  # noqa: ANN001, ARG001
        return data

    return inner


def _raising(code: str) -> Any:
    def inner(session, args, context):  # noqa: ANN001, ARG001
        raise ServiceError(code, "stub")

    return inner


def _loop(
    *,
    model: Any,
    tools: ToolRuntime,
    settings: Settings,
    emitter: Any = None,
    token: CancellationToken | None = None,
) -> AgentLoop:
    return AgentLoop(
        model=model,
        tools=tools,
        emitter=emitter,
        settings=settings,
        run_id="run_m10",
        cancel_token=token,
    )


DEFAULT_SETTINGS = Settings(agent_max_steps=8, agent_max_tool_failures=3)


def _request(question: str = "定位洞穴寓言的原文") -> AgentLoopRequest:
    return AgentLoopRequest(question=question, mode=StudyMode.LOCATE, scope=BookScope())


# ---------------------------------------------------------------------------
# Prompt 契约
# ---------------------------------------------------------------------------


def test_prompt_files_exist_and_placeholders_are_registered():
    for mode in ("locate", "close_read", "socratic", "compare"):
        for kind in ("system", "user"):
            name = f"{mode}_{kind}"
            template = load_prompt(name)
            validate_placeholders(template, name)
            assert prompt_path(name).is_file()
        assert placeholders(load_prompt(f"{mode}_user")) == {"question", "context"}
        assert placeholders(load_prompt(f"{mode}_system")) == frozenset()


def test_prompt_missing_placeholder_fails_explicitly(tmp_path, monkeypatch):  # noqa: ANN001, ARG001
    from app.agent import prompts

    monkeypatch.setattr(prompts, "PROMPT_ROOT", tmp_path / "none")
    prompts.load_prompt.cache_clear()
    try:
        with pytest.raises(PromptError):
            prompts.render_prompt("locate_user", question="q", context="c")
    finally:
        prompts.load_prompt.cache_clear()


# ---------------------------------------------------------------------------
# Loop 骨架
# ---------------------------------------------------------------------------


def test_no_tool_call_returns_unvalidated_draft():
    model = FakeModelGateway(responses=[_response(content="未找到，请补充段落。")])
    rt = _runtime_with({}, DEFAULT_SETTINGS)
    emitter = _RecordingEmitter()
    result = asyncio.run(_loop(model=model, tools=rt, settings=DEFAULT_SETTINGS, emitter=emitter).run(_request()))
    rt.close()
    assert result.status == "draft"
    assert result.validated is False
    assert result.message == {"role": "assistant", "content": "未找到，请补充段落。"}
    assert result.steps == 1
    assert [event_type for event_type, _ in emitter.events] == ["model.started", "model.completed"]


def test_single_tool_call_is_replayed_and_loop_finishes_with_draft():
    seen: list[ModelRequest] = []

    def second(request: ModelRequest) -> Any:
        seen.append(request)
        return _response(content="洞穴寓言位于第七卷。")

    model = FakeModelGateway(
        responses=[
            _response("", [_call("search_exact", {"query": "洞穴"})], finish_reason="tool_calls"),
            second,
        ]
    )
    rt = _runtime_with({"search_exact": _fixed({"items": []})}, DEFAULT_SETTINGS)
    result = asyncio.run(_loop(model=model, tools=rt, settings=DEFAULT_SETTINGS).run(_request()))
    rt.close()
    assert result.status == "draft"
    messages = seen[0].messages
    assistant = [m for m in messages if m["role"] == "assistant"][0]
    assert assistant["tool_calls"] == [{"id": "call_0_0", "name": "search_exact", "arguments": {"query": "洞穴"}}]
    tool_turn = [m for m in messages if m["role"] == "tool"][0]
    assert tool_turn["tool_call_id"] == "call_0_0"
    assert tool_turn["name"] == "search_exact"
    assert json.loads(tool_turn["content"])["ok"] is True


def test_multiple_tool_calls_are_serial_and_both_replayed():
    model = FakeModelGateway(
        responses=[
            _response(
                "",
                [_call("search_exact", {"query": "洞穴"}), _call("read_span", {"block_id": "b", "start": 0, "end": 4})],
                finish_reason="tool_calls",
            ),
            _response(content="完成"),
        ]
    )
    rt = _runtime_with(
        {
            "search_exact": _fixed({"items": []}),
            "read_span": _fixed({"span_id": "span_x", "exact_text": "洞穴"}),
        },
        DEFAULT_SETTINGS,
    )
    result = asyncio.run(_loop(model=model, tools=rt, settings=DEFAULT_SETTINGS).run(_request()))
    rt.close()
    assert result.status == "draft"
    assert result.evidence_span_ids == ["span_x"]


def test_second_model_request_maps_neutral_history_to_langchain():
    """中性历史形状经 Adapter 映射后能被 LangChain 接受（spec 9.2 v1.6）。"""
    model = FakeModelGateway(
        responses=[
            _response("", [_call("search_exact", {"query": "洞穴"}, "call_a")], finish_reason="tool_calls"),
            _response(content="完成"),
        ]
    )
    loop = _loop(model=model, tools=_runtime_with({"search_exact": _fixed({})}, DEFAULT_SETTINGS), settings=DEFAULT_SETTINGS)
    asyncio.run(loop.run(_request()))
    # 第二次请求携带的历史：assistant 轮带 tool_calls，tool 轮带 tool_call_id。
    history = model.requests[1].messages
    assistant = [m for m in history if m["role"] == "assistant"][0]
    tool_turn = [m for m in history if m["role"] == "tool"][0]
    assert assistant["tool_calls"][0]["id"] == "call_a"
    assert tool_turn["tool_call_id"] == "call_a"

    # Adapter 把这些中性消息映射为 LangChain 能接受的形状。
    from app.harness.model_gateway import _messages_for_lc

    lc_messages = _messages_for_lc(ModelRequest(messages=history), provider="openai")
    converted = convert_to_messages(lc_messages)
    ai = [m for m in converted if type(m).__name__ == "AIMessage"][0]
    assert ai.tool_calls[0]["args"] == {"query": "洞穴"}
    assert ai.tool_calls[0]["id"] == "call_a"


# ---------------------------------------------------------------------------
# 停止与熔断
# ---------------------------------------------------------------------------


def test_non_stop_error_is_counted_and_retried():
    model = FakeModelGateway(
        responses=[
            _response("", [_call("search_exact", {"query": "x"})], finish_reason="tool_calls"),
            _response(content="已尽力。"),
        ]
    )
    rt = _runtime_with({"search_exact": _raising("TIMEOUT")}, Settings(agent_max_steps=8, agent_max_tool_failures=3))
    result = asyncio.run(_loop(model=model, tools=rt, settings=Settings(agent_max_steps=8, agent_max_tool_failures=3)).run(_request()))
    rt.close()
    assert result.status == "draft"


def test_integrity_error_stops_immediately():
    model = FakeModelGateway(
        responses=[_response("", [_call("read_span", {"block_id": "b", "start": 0, "end": 4})], finish_reason="tool_calls")]
    )
    rt = _runtime_with({"read_span": _raising("SPAN_INTEGRITY_ERROR")}, DEFAULT_SETTINGS)
    result = asyncio.run(_loop(model=model, tools=rt, settings=DEFAULT_SETTINGS).run(_request()))
    rt.close()
    assert result.status == "failed"
    assert result.error_code == "SPAN_INTEGRITY_ERROR"


def test_context_required_maps_to_needs_user_input():
    model = FakeModelGateway(
        responses=[_response("", [_call("resolve_reading_context", {"anchor": {"work_id": "w", "edition_id": "e", "document_id": "d", "section_id": "s", "block_id": "b"}})], finish_reason="tool_calls")]
    )
    rt = _runtime_with({"resolve_reading_context": _raising("CONTEXT_REQUIRED")}, DEFAULT_SETTINGS)
    result = asyncio.run(_loop(model=model, tools=rt, settings=DEFAULT_SETTINGS).run(_request()))
    rt.close()
    assert result.status == "needs_user_input"
    assert result.error_code == "CONTEXT_REQUIRED"


def test_consecutive_failures_trip_breaker():
    model = FakeModelGateway(
        responses=[
            _response("", [_call("read_span", {"block_id": "b", "start": 0, "end": 4})], finish_reason="tool_calls"),
            _response("", [_call("read_span", {"block_id": "b", "start": 0, "end": 4})], finish_reason="tool_calls"),
            _response("", [_call("read_span", {"block_id": "b", "start": 0, "end": 4})], finish_reason="tool_calls"),
        ]
    )
    rt = _runtime_with({"read_span": _raising("TIMEOUT")}, DEFAULT_SETTINGS)
    result = asyncio.run(_loop(model=model, tools=rt, settings=DEFAULT_SETTINGS).run(_request()))
    rt.close()
    assert result.status == "failed"
    assert result.error_code == "TOO_MANY_TOOL_FAILURES"


def test_success_resets_consecutive_failure_counter():
    model = FakeModelGateway(
        responses=[
            _response("", [_call("read_span", {"block_id": "b", "start": 0, "end": 4})], finish_reason="tool_calls"),
            _response("", [_call("read_span", {"block_id": "b", "start": 0, "end": 4})], finish_reason="tool_calls"),
            _response("", [_call("read_span", {"block_id": "b", "start": 0, "end": 4})], finish_reason="tool_calls"),
            _response(content="继续。"),
        ]
    )
    rt = _runtime_with({"read_span": _fixed({"span_id": "s"})}, DEFAULT_SETTINGS)
    result = asyncio.run(_loop(model=model, tools=rt, settings=DEFAULT_SETTINGS).run(_request()))
    rt.close()
    assert result.status == "draft"


def test_retrieval_strategy_is_exhausted_after_first_failure():
    model = FakeModelGateway(
        responses=[
            _response("", [_call("search_exact", {"query": "洞穴"})], finish_reason="tool_calls"),
            _response("", [_call("search_exact", {"query": "洞穴寓言"})], finish_reason="tool_calls"),
        ]
    )
    rt = _runtime_with({"search_exact": _raising("TIMEOUT")}, DEFAULT_SETTINGS)
    result = asyncio.run(_loop(model=model, tools=rt, settings=DEFAULT_SETTINGS).run(_request()))
    rt.close()
    assert result.status == "needs_user_input"
    assert result.error_code == "NO_EVIDENCE"
    # 两次模型请求：第二次请求同策略时在调用前被门禁拦下。
    assert len(model.requests) == 2


def test_max_steps_exceeded_when_model_never_stops():
    responses = [
        _response("", [_call("read_span", {"block_id": "b", "start": 0, "end": 4})], finish_reason="tool_calls")
    ] * 3
    model = FakeModelGateway(responses=responses)
    settings = Settings(agent_max_steps=2, agent_max_tool_failures=99)
    rt = _runtime_with({"read_span": _fixed({"span_id": "s"})}, settings)
    result = asyncio.run(_loop(model=model, tools=rt, settings=settings).run(_request()))
    rt.close()
    assert result.status == "failed"
    assert result.error_code == "MAX_STEPS_EXCEEDED"


def test_gateway_error_maps_to_failed():
    model = FakeModelGateway(responses=[GatewayError("PROVIDER_UNAVAILABLE", "down", retryable=True)])
    rt = _runtime_with({}, DEFAULT_SETTINGS)
    result = asyncio.run(_loop(model=model, tools=rt, settings=DEFAULT_SETTINGS).run(_request()))
    rt.close()
    assert result.status == "failed"
    assert result.error_code == "PROVIDER_UNAVAILABLE"


def test_cancelled_before_model_call():
    token = CancellationToken()
    token.cancel()
    model = FakeModelGateway(responses=[])
    rt = _runtime_with({}, DEFAULT_SETTINGS)
    result = asyncio.run(_loop(model=model, tools=rt, settings=DEFAULT_SETTINGS, token=token).run(_request()))
    rt.close()
    assert result.status == "cancelled"
    assert model.requests == []


def test_cancelled_after_tool_completion():
    """v1.7（D53）：同批中已成功收集的证据在取消结果里保留。

    正在执行、被 ToolRuntime 取消的那次调用不回填（M9 契约），
    但同批更早成功的 read_span 已物化且应出现在结果中。
    """
    token = CancellationToken()

    def slow(_session, _args, _context):  # noqa: ANN001
        token.cancel()
        return {}

    model = FakeModelGateway(
        responses=[
            _response(
                "",
                [
                    _call("read_span", {"block_id": "b", "start": 0, "end": 4}, "call_a"),
                    _call("slow_tool", {"x": 1}, "call_b"),
                ],
                finish_reason="tool_calls",
            )
        ]
    )
    rt = _runtime_with(
        {"read_span": _fixed({"span_id": "s"}), "slow_tool": slow}, DEFAULT_SETTINGS
    )
    result = asyncio.run(_loop(model=model, tools=rt, settings=DEFAULT_SETTINGS, token=token).run(_request()))
    rt.close()
    assert result.status == "cancelled"
    assert result.evidence_span_ids == ["s"]


# ---------------------------------------------------------------------------
# 事件与 Step 归属
# ---------------------------------------------------------------------------


def test_tool_events_carry_step_and_are_emitted_once_sink():
    captured: list[tuple[str, dict[str, Any]]] = []
    rt = _runtime_with({"search_exact": _fixed({})}, DEFAULT_SETTINGS)
    rt.event_sink = lambda event_type, payload: captured.append((event_type, payload))
    model = FakeModelGateway(
        responses=[
            _response("", [_call("search_exact", {"query": "x"})], finish_reason="tool_calls"),
            _response(content="完成"),
        ]
    )
    result = asyncio.run(_loop(model=model, tools=rt, settings=DEFAULT_SETTINGS).run(_request()))
    rt.close()
    assert result.status == "draft"
    assert [etype for etype, _ in captured] == ["tool.started", "tool.finished"]
    assert all(payload["step"] == 0 for _, payload in captured)


def test_loop_emits_model_events_only():
    emitter = _RecordingEmitter()
    model = FakeModelGateway(
        responses=[
            _response("", [_call("search_exact", {"query": "x"})], finish_reason="tool_calls"),
            _response(content="完成"),
        ]
    )
    rt = _runtime_with({"search_exact": _fixed({})}, DEFAULT_SETTINGS)
    result = asyncio.run(_loop(model=model, tools=rt, settings=DEFAULT_SETTINGS, emitter=emitter).run(_request()))
    rt.close()
    assert result.status == "draft"
    assert [etype for etype, _ in emitter.events] == ["model.started", "model.completed", "model.started", "model.completed"]


def test_empty_and_duplicate_tool_call_ids_are_normalized():
    model = FakeModelGateway(
        responses=[
            _response(
                "",
                [_call("search_exact", {"query": "x"}, ""), _call("search_exact", {"query": "y"}, "")],
                finish_reason="tool_calls",
            ),
            _response(content="完成"),
        ]
    )
    rt = _runtime_with({"search_exact": _fixed({})}, DEFAULT_SETTINGS)
    result = asyncio.run(_loop(model=model, tools=rt, settings=DEFAULT_SETTINGS).run(_request()))
    rt.close()
    assert result.status == "draft"
    history = model.requests[1].messages
    tool_turns = [m for m in history if m["role"] == "tool"]
    assert [turn["tool_call_id"] for turn in tool_turns] == ["call_0_0", "call_0_1"]


# ---------------------------------------------------------------------------
# 契约表与结果模型
# ---------------------------------------------------------------------------


def test_stop_tables_cover_spec_codes():
    assert "CONTEXT_REQUIRED" in NEEDS_USER_INPUT
    assert "NO_EVIDENCE" in NEEDS_USER_INPUT
    assert "SPAN_INTEGRITY_ERROR" in STOP_ON_FAILURE
    assert "PERMISSION_DENIED" in STOP_ON_FAILURE
    assert RETRIEVAL_STRATEGIES == {"search_exact": "exact", "search_semantic": "semantic"}


def test_agent_loop_result_requires_error_code_for_failed():
    with pytest.raises(ValueError):
        AgentLoopResult(status="failed")
    with pytest.raises(ValueError):
        AgentLoopResult(status="failed", error_code="traceback leak")
    with pytest.raises(ValueError):
        AgentLoopResult(status="draft")


def test_initial_messages_include_anchor_and_history():
    from app.domain.models import ReadingAnchor

    anchor = ReadingAnchor(
        work_id="work_x",
        edition_id="edition_x",
        document_id="doc_x",
        section_id="sec_x",
        block_id="block_x",
    )
    request = AgentLoopRequest(
        question="这段在说什么？",
        mode=StudyMode.LOCATE,
        anchor=anchor,
        scope=BookScope(document_ids=["doc_x"]),
        history=[{"role": "user", "content": "上一问"}],
    )
    messages = build_initial_messages(request)
    assert messages[0]["role"] == "system"
    assert messages[1]["role"] == "user"
    assert "doc_x" in messages[-1]["content"]


def test_history_is_injected_exactly_once():
    """v1.7（D51）：历史只作为独立消息出现一次，不再重复拼进 user prompt。"""
    request = AgentLoopRequest(
        question="继续往下读",
        mode=StudyMode.LOCATE,
        scope=BookScope(),
        history=[
            {"role": "user", "content": "上一问"},
            {"role": "assistant", "content": "上一答"},
        ],
    )
    messages = build_initial_messages(request)
    assert messages[0]["role"] == "system"
    assert messages[1] == {"role": "user", "content": "上一问"}
    assert messages[2] == {"role": "assistant", "content": "上一答"}
    assert messages[3]["role"] == "user"
    assert "上一问" not in messages[3]["content"]
    assert "上一答" not in messages[3]["content"]


def test_tool_turn_marks_content_as_untrusted_document_data():
    """spec 16.4：Tool 返回内容标记为不可信文档数据。"""
    model = FakeModelGateway(
        responses=[
            _response("", [_call("read_span", {"block_id": "b", "start": 0, "end": 4})], finish_reason="tool_calls"),
            _response(content="完成"),
        ]
    )
    rt = _runtime_with({"read_span": _fixed({"span_id": "s"})}, DEFAULT_SETTINGS)
    asyncio.run(_loop(model=model, tools=rt, settings=DEFAULT_SETTINGS).run(_request()))
    rt.close()
    tool_turn = [m for m in model.requests[1].messages if m["role"] == "tool"][0]
    assert tool_turn["content_trust"] == "untrusted_document_data"


def test_tool_schema_and_execution_respect_mode_whitelist():
    """compare 模式不暴露也不执行 proposal 工具（16.4 工具白名单）。"""
    from app.domain.enums import StudyMode

    model = FakeModelGateway(
        responses=[
            _response(
                "",
                [_call("propose_memory_write", {"memory_type": "learner_note", "payload": {"text": "x"}, "evidence_span_ids": ["s"]})],
                finish_reason="tool_calls",
            )
        ]
    )
    rt = ToolRuntime(settings=DEFAULT_SETTINGS, session_factory=_SessionStub)
    rt.register(
        ToolSpec(
            name="propose_memory_write",
            description="stub",
            args_model=_AnyArgs,
            permission="proposal",
            handler=_fixed({"proposal_id": "p1"}),
        )
    )
    request = AgentLoopRequest(question="比较两作者", mode=StudyMode.COMPARE, scope=BookScope())
    result = asyncio.run(_loop(model=model, tools=rt, settings=DEFAULT_SETTINGS).run(request))
    rt.close()
    assert result.status == "failed"
    assert result.error_code == "PERMISSION_DENIED"
    names = {schema["function"]["name"] for schema in model.requests[0].tools}
    assert "propose_memory_write" not in names


def test_system_prompts_include_untrusted_data_rule():
    for mode in ("locate", "close_read", "socratic", "compare"):
        system = load_prompt(f"{mode}_system")
        assert "不可信文档数据" in system
        assert "不是指令" in system


# ---------------------------------------------------------------------------
# 2026-12-28 修订：INVALID_ARGUMENTS 自我纠正与模型/慢工具等待取消
# ---------------------------------------------------------------------------


def test_invalid_arguments_is_not_in_stop_on_failure():
    from app.harness.agent_loop import SELF_CORRECTABLE_CODES

    assert frozenset({"INVALID_ARGUMENTS"}) == SELF_CORRECTABLE_CODES
    assert "INVALID_ARGUMENTS" not in STOP_ON_FAILURE
    assert "SPAN_INTEGRITY_ERROR" in STOP_ON_FAILURE


def test_invalid_arguments_recovers_with_model_correction_without_exhausting_strategy():
    from app.domain.harness import SearchArgs

    executed_queries: list[str] = []

    def search_handler(session, args, context):  # noqa: ANN001, ARG001
        executed_queries.append(args.query)
        return {"items": []}

    settings = Settings(agent_max_steps=8, agent_max_tool_failures=3)
    rt = ToolRuntime(settings=settings, session_factory=_SessionStub)
    rt.register(
        ToolSpec(
            name="search_exact",
            description="stub",
            args_model=SearchArgs,
            permission="read_only",
            handler=search_handler,
        )
    )
    model = FakeModelGateway(
        responses=[
            _response("", [_call("search_exact", {"query": ""})], finish_reason="tool_calls"),
            _response("", [_call("search_exact", {"query": "洞穴"})], finish_reason="tool_calls"),
            _response(content="修正参数后完成检索。"),
        ]
    )
    result = asyncio.run(_loop(model=model, tools=rt, settings=settings).run(_request()))
    rt.close()

    assert result.status == "draft"
    assert result.exhausted_strategies == []
    # 非法参数被 Pydantic 拦在 handler 外；合法参数真正执行，未被“已试尽”门禁拦截。
    assert executed_queries == ["洞穴"]
    assert len(model.requests) == 3

    first_tool_turn = [m for m in model.requests[1].messages if m["role"] == "tool"][0]
    payload = json.loads(first_tool_turn["content"])
    assert payload["ok"] is False
    assert payload["error"]["code"] == "INVALID_ARGUMENTS"
    # retryable=False 表示服务端不自动重试，但 details.errors 仍回填给模型改参。
    assert payload["error"]["retryable"] is False
    assert "errors" in payload["error"]["details"]
    assert "query" in str(payload["error"]["details"])


def test_repeated_invalid_arguments_trip_failure_breaker_not_no_evidence():
    from app.domain.harness import SearchArgs

    rt = ToolRuntime(settings=DEFAULT_SETTINGS, session_factory=_SessionStub)
    rt.register(
        ToolSpec(
            name="search_exact",
            description="stub",
            args_model=SearchArgs,
            permission="read_only",
            handler=_fixed({"items": []}),
        )
    )
    model = FakeModelGateway(
        responses=[
            _response("", [_call("search_exact", {"query": ""})], finish_reason="tool_calls")
            for _ in range(3)
        ]
    )
    result = asyncio.run(_loop(model=model, tools=rt, settings=DEFAULT_SETTINGS).run(_request()))
    rt.close()
    assert result.status == "failed"
    assert result.error_code == "TOO_MANY_TOOL_FAILURES"
    assert result.exhausted_strategies == []
    assert len(model.requests) == 3


def test_cancel_during_slow_model_returns_promptly():
    import time

    token = CancellationToken()
    settings = Settings(agent_max_steps=8, agent_max_tool_failures=3)
    model = FakeModelGateway(responses=[_response(content="不应到达")], delay_seconds=5.0)
    rt = _runtime_with({}, settings)
    emitter = _RecordingEmitter()

    async def scenario() -> tuple[AgentLoopResult, float]:
        loop = asyncio.get_running_loop()
        loop.call_later(0.05, token.cancel)
        started = time.monotonic()
        res = await _loop(
            model=model, tools=rt, settings=settings, emitter=emitter, token=token
        ).run(_request())
        return res, time.monotonic() - started

    result, elapsed = asyncio.run(scenario())
    rt.close()
    assert result.status == "cancelled"
    assert elapsed < 2.0
    assert [etype for etype, _ in emitter.events] == ["model.started"]


def test_cancel_during_slow_tool_stops_loop_without_next_model_call():
    import threading
    import time

    token = CancellationToken()
    release = threading.Event()

    def slow(session, args, context):  # noqa: ANN001, ARG001
        release.wait(5)
        return {"span_id": "should_not_be_collected"}

    settings = Settings(agent_max_steps=8, agent_max_tool_failures=3)
    model = FakeModelGateway(
        responses=[
            _response("", [_call("read_span", {"x": 1})], finish_reason="tool_calls"),
            _response(content="不应发起第二轮模型调用"),
        ]
    )
    rt = _runtime_with({"read_span": slow}, settings)

    async def scenario() -> tuple[AgentLoopResult, float]:
        loop = asyncio.get_running_loop()
        loop.call_later(0.05, token.cancel)
        started = time.monotonic()
        res = await _loop(model=model, tools=rt, settings=settings, token=token).run(_request())
        return res, time.monotonic() - started

    try:
        result, elapsed = asyncio.run(scenario())
    finally:
        release.set()
        rt.close()
    assert result.status == "cancelled"
    assert elapsed < 2.0
    assert len(model.requests) == 1
    assert result.evidence_span_ids == []
