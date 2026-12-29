"""M9 模型网关：Protocol 契约、Adapter 映射、工厂降级与密钥不出日志。

全部离线：主要用 FakeGateway 与 stub ChatModel；真实厂商端点标 `not_run`。
"""

from __future__ import annotations

import logging

import pytest
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage

from app.config import Settings
from app.domain.harness import ModelRequest, ModelResponse
from app.harness.model_gateway import (
    AnthropicGateway,
    FakeModelGateway,
    GatewayError,
    OpenAICompatibleGateway,
    create_model_gateway,
    model_gateway_configured,
    parse_tool_arguments,
)
from app.logging import configure_logging, reset_logging_for_tests


def test_fake_gateway_scripts_responses_and_records_requests():
    response = ModelResponse(
        assistant_message={"role": "assistant", "content": "好的"},
        tool_calls=[{"id": "c1", "name": "search_exact", "arguments": {"query": "先验"}}],
        finish_reason="tool_calls",
    )
    gateway = FakeModelGateway(responses=[response])
    import asyncio

    result = asyncio.run(
        gateway.complete(
            ModelRequest(
                messages=[{"role": "user", "content": "解释先验"}],
                tools=[{"type": "function", "function": {"name": "search_exact"}}],
            )
        )
    )
    assert result.tool_calls[0]["arguments"] == {"query": "先验"}
    assert gateway.requests[0].tools[0]["function"]["name"] == "search_exact"


def test_fake_gateway_error_is_passed_through():
    import asyncio

    gateway = FakeModelGateway(responses=[GatewayError("PROVIDER_UNAVAILABLE", "down", True)])
    with pytest.raises(GatewayError) as excinfo:
        asyncio.run(gateway.complete(ModelRequest(messages=[{"role": "user", "content": "hi"}])))
    assert excinfo.value.code == "PROVIDER_UNAVAILABLE"


def test_factory_returns_none_when_not_configured():
    settings = Settings(model_provider="", model_name="", model_api_key="")
    assert model_gateway_configured(settings) is False
    assert create_model_gateway(settings) is None


def test_factory_rejects_unknown_provider():
    settings = Settings(model_provider="mystery", model_name="m", model_api_key="k")
    assert model_gateway_configured(settings) is False
    assert create_model_gateway(settings) is None


def test_factory_builds_adapters_by_provider():
    openai = Settings(model_provider="openai", model_name="gpt", model_api_key="k")
    anthropic = Settings(model_provider="anthropic", model_name="claude", model_api_key="k")
    assert isinstance(create_model_gateway(openai), OpenAICompatibleGateway)
    assert isinstance(create_model_gateway(anthropic), AnthropicGateway)


def test_openai_adapter_maps_langchain_message(monkeypatch):
    """Adapter 把 LangChain AIMessage 映射成自有 ModelResponse，不泄漏厂商字段。"""
    import asyncio

    captured: dict = {}

    class _Stub:
        def bind_tools(self, tools):  # noqa: ANN001
            captured["tools"] = tools
            return self

        async def ainvoke(self, messages):  # noqa: ANN001
            captured["messages"] = messages
            return AIMessage(
                content="",
                tool_calls=[{"name": "search_exact", "args": {"query": "道"}, "id": "call_1"}],
                usage_metadata={"input_tokens": 3, "output_tokens": 5, "total_tokens": 8},
                response_metadata={"finish_reason": "tool_calls"},
            )

    monkeypatch.setattr(
        "app.harness.model_gateway._build_chat_model", lambda config: _Stub()
    )
    settings = Settings(
        model_provider="openai", model_name="gpt", model_api_key="sk-test-secret",
    )
    gateway = OpenAICompatibleGateway.from_settings(settings)
    response = asyncio.run(
        gateway.complete(
            ModelRequest(
                messages=[{"role": "system", "content": "sys"}, {"role": "user", "content": "道"}],
                tools=[{"type": "function", "function": {"name": "search_exact"}}],
            )
        )
    )
    assert response.assistant_message == {"role": "assistant", "content": ""}
    assert response.tool_calls == [
        {"id": "call_1", "name": "search_exact", "arguments": {"query": "道"}}
    ]
    assert response.usage == {"input_tokens": 3, "output_tokens": 5, "total_tokens": 8}
    assert response.finish_reason == "tool_calls"


def test_anthropic_adapter_flattens_content_blocks(monkeypatch):
    import asyncio

    def stub(config):  # noqa: ANN001, ARG001
        class _Stub:
            def bind_tools(self, tools):  # noqa: ANN001, ARG002
                return self

            async def ainvoke(self, messages):  # noqa: ANN001, ARG002
                return AIMessage(
                    content=[{"type": "text", "text": "第一段"}, {"type": "text", "text": "第二段"}],
                    response_metadata={"stop_reason": "end_turn"},
                )

        return _Stub()

    monkeypatch.setattr("app.harness.model_gateway._build_chat_model", stub)
    settings = Settings(model_provider="anthropic", model_name="claude", model_api_key="k")
    gateway = AnthropicGateway.from_settings(settings)
    response = asyncio.run(
        gateway.complete(ModelRequest(messages=[{"role": "user", "content": "hi"}]))
    )
    assert response.assistant_message["content"] == "第一段第二段"
    assert response.finish_reason == "end_turn"
    assert response.usage == {}


def test_openai_adapter_retries_transient_errors_once(monkeypatch):
    import asyncio

    calls = {"n": 0}

    def stub(config):  # noqa: ANN001, ARG001
        class _Stub:
            def bind_tools(self, tools):  # noqa: ANN001, ARG002
                return self

            async def ainvoke(self, messages):  # noqa: ANN001, ARG002
                calls["n"] += 1
                if calls["n"] == 1:
                    raise ConnectionError("boom")
                return AIMessage(content="恢复", response_metadata={"finish_reason": "stop"})

        return _Stub()

    monkeypatch.setattr("app.harness.model_gateway._build_chat_model", stub)
    gateway = OpenAICompatibleGateway.from_settings(
        Settings(model_provider="openai", model_name="gpt", model_api_key="k")
    )
    response = asyncio.run(
        gateway.complete(ModelRequest(messages=[{"role": "user", "content": "hi"}]))
    )
    assert response.assistant_message["content"] == "恢复"
    assert calls["n"] == 2


def test_openai_adapter_does_not_retry_non_transient_errors(monkeypatch):
    import asyncio

    calls = {"n": 0}

    def stub(config):  # noqa: ANN001, ARG001
        class _Stub:
            def bind_tools(self, tools):  # noqa: ANN001, ARG002
                return self

            async def ainvoke(self, messages):  # noqa: ANN001, ARG002
                calls["n"] += 1
                raise ValueError("bad request")

        return _Stub()

    monkeypatch.setattr("app.harness.model_gateway._build_chat_model", stub)
    gateway = OpenAICompatibleGateway.from_settings(
        Settings(model_provider="openai", model_name="gpt", model_api_key="k")
    )
    with pytest.raises(GatewayError) as excinfo:
        asyncio.run(gateway.complete(ModelRequest(messages=[{"role": "user", "content": "hi"}])))
    assert excinfo.value.code == "INTERNAL_ERROR"
    assert calls["n"] == 1


def test_invalid_message_role_is_rejected(monkeypatch):
    import asyncio

    gateway = OpenAICompatibleGateway.from_settings(
        Settings(model_provider="openai", model_name="gpt", model_api_key="k")
    )
    with pytest.raises(GatewayError) as excinfo:
        asyncio.run(gateway.complete(ModelRequest(messages=[{"role": "tool", "content": "x"}])))
    assert excinfo.value.code == "INVALID_ARGUMENTS"


def test_parse_tool_arguments_accepts_objects_and_rejects_scalars():
    assert parse_tool_arguments(None) == {}
    assert parse_tool_arguments({"query": "a"}) == {"query": "a"}
    assert parse_tool_arguments('{"query": "a"}') == {"query": "a"}
    with pytest.raises(ValueError):
        parse_tool_arguments("[1, 2]")
    with pytest.raises(ValueError):
        parse_tool_arguments("not json")


def test_gateway_errors_never_log_api_key(tmp_data_dir, caplog):
    """异常路径也不得把密钥写进日志（spec 9.3/16.3）。"""
    settings = Settings(
        model_provider="openai",
        model_name="gpt",
        model_api_key="sk-super-secret-key-123456",
        app_data_dir=tmp_data_dir,
    )
    configure_logging(settings, console=False)
    caplog.set_level(logging.DEBUG)
    try:
        gateway = OpenAICompatibleGateway.from_settings(settings)
        import asyncio

        with pytest.raises(Exception):  # noqa: B017 - 只关心日志，不关心错误类型
            asyncio.run(
                gateway.complete(
                    ModelRequest(messages=[{"role": "user", "content": "hi"}], tools=[])
                )
            )
    finally:
        reset_logging_for_tests()
    for record in caplog.records:
        assert "sk-super-secret-key" not in record.getMessage()


def test_unused_langchain_imports_stay_inside_adapter():
    """业务层只依赖 ModelRequest/ModelResponse；LangChain 类型不出现在网关模块导出。"""
    import app.harness.model_gateway as module

    public = {name for name in dir(module) if not name.startswith("_")}
    assert "AIMessage" not in public
    assert "HumanMessage" not in public
    assert "SystemMessage" not in public
    _ = (AIMessage, HumanMessage, SystemMessage)


def test_openai_adapter_applies_response_schema_without_tools(monkeypatch):
    """无工具且带 response_schema 时发送 response_format=json_object 并注入 Schema 提示。"""
    import asyncio

    from langchain_openai import ChatOpenAI

    captured: dict = {"binds": [], "messages": None}
    schema = {"type": "object", "properties": {"status": {"type": "string"}}}

    class _Stub:
        def bind(self, **kwargs):  # noqa: ANN001, ANN003
            captured["binds"].append(kwargs)
            return self

        def bind_tools(self, tools):  # noqa: ANN001, ARG002
            raise AssertionError("无工具结构化请求不应调用 bind_tools")

        async def ainvoke(self, messages):  # noqa: ANN001
            captured["messages"] = messages
            return AIMessage(
                content='{"status": "answered"}',
                response_metadata={"finish_reason": "stop"},
            )

    monkeypatch.setattr("app.harness.model_gateway._build_chat_model", lambda config: _Stub())
    gateway = OpenAICompatibleGateway.from_settings(
        Settings(model_provider="openai", model_name="gpt", model_api_key="k")
    )
    request = ModelRequest(
        messages=[{"role": "system", "content": "sys"}, {"role": "user", "content": "hi"}],
        tools=[],
        response_schema=schema,
    )
    response = asyncio.run(gateway.complete(request))
    assert response.assistant_message["content"] == '{"status": "answered"}'
    assert captured["binds"] == [{"response_format": {"type": "json_object"}}]
    assert "JSON Schema" in captured["messages"][0]["content"]
    assert '"status"' in captured["messages"][0]["content"]
    # 不修改调用方原始 messages，避免多次调用/retry 时重复注入
    assert request.messages[0]["content"] == "sys"

    # 离线验证真实 ChatOpenAI 生成的 HTTP 载荷里确实带有 response_format
    real = ChatOpenAI(model="gpt-4o-mini", api_key="k").bind(**captured["binds"][0])
    payload = real._get_request_payload(captured["messages"], **real.kwargs)
    assert payload["response_format"] == {"type": "json_object"}


def test_openai_adapter_skips_response_format_when_tools_present(monkeypatch):
    """带工具的 Loop 轮次不得强加 response_format，否则会干扰工具调用。"""
    import asyncio

    captured: dict = {"binds": [], "bound_tools": None, "messages": None}

    class _Stub:
        def bind(self, **kwargs):  # noqa: ANN001, ANN003
            captured["binds"].append(kwargs)
            return self

        def bind_tools(self, tools):  # noqa: ANN001
            captured["bound_tools"] = tools
            return self

        async def ainvoke(self, messages):  # noqa: ANN001
            captured["messages"] = messages
            return AIMessage(
                content="",
                tool_calls=[{"name": "search_exact", "args": {"query": "道"}, "id": "call_1"}],
                response_metadata={"finish_reason": "tool_calls"},
            )

    monkeypatch.setattr("app.harness.model_gateway._build_chat_model", lambda config: _Stub())
    gateway = OpenAICompatibleGateway.from_settings(
        Settings(model_provider="openai", model_name="gpt", model_api_key="k")
    )
    tools = [{"type": "function", "function": {"name": "search_exact"}}]
    asyncio.run(
        gateway.complete(
            ModelRequest(
                messages=[{"role": "system", "content": "sys"}, {"role": "user", "content": "道"}],
                tools=tools,
                response_schema={"type": "object"},
            )
        )
    )
    assert captured["binds"] == []
    assert captured["bound_tools"] == tools
    assert captured["messages"][0]["content"] == "sys"


def test_anthropic_adapter_applies_json_schema_response_format(monkeypatch):
    """Anthropic 传原始 JSON Schema，由 LangChain 转成原生 output_config.format。"""
    import asyncio

    from langchain_anthropic import ChatAnthropic

    captured: dict = {"binds": []}
    schema = {"type": "object", "properties": {"status": {"type": "string"}}}

    class _Stub:
        def bind(self, **kwargs):  # noqa: ANN001, ANN003
            captured["binds"].append(kwargs)
            return self

        async def ainvoke(self, messages):  # noqa: ANN001, ARG002
            return AIMessage(
                content='{"status": "answered"}',
                response_metadata={"stop_reason": "end_turn"},
            )

    monkeypatch.setattr("app.harness.model_gateway._build_chat_model", lambda config: _Stub())
    gateway = AnthropicGateway.from_settings(
        Settings(model_provider="anthropic", model_name="claude", model_api_key="k")
    )
    asyncio.run(
        gateway.complete(
            ModelRequest(
                messages=[{"role": "user", "content": "hi"}], tools=[], response_schema=schema
            )
        )
    )
    assert captured["binds"] == [{"response_format": schema}]

    real = ChatAnthropic(model="claude-sonnet-4-5", api_key="k").bind(**captured["binds"][0])
    payload = real._get_request_payload([{"role": "user", "content": "hi"}], **real.kwargs)
    assert payload["output_config"]["format"]["type"] == "json_schema"
    assert "response_format" not in payload


def test_openai_adapter_retries_http_429_with_backoff(monkeypatch):
    """HTTP 429（即使异常类名不含 ratelimit）按可重试处理，最多尝试 3 次。"""
    import asyncio

    class ProviderHttpError(Exception):
        status_code = 429

    calls = {"n": 0}
    sleeps: list[float] = []

    async def fake_sleep(seconds):  # noqa: ANN001
        sleeps.append(seconds)

    class _Stub:
        async def ainvoke(self, messages):  # noqa: ANN001, ARG002
            calls["n"] += 1
            if calls["n"] < 3:
                raise ProviderHttpError("too many requests")
            return AIMessage(content="限流恢复", response_metadata={"finish_reason": "stop"})

    monkeypatch.setattr("app.harness.model_gateway._build_chat_model", lambda config: _Stub())
    monkeypatch.setattr("app.harness.model_gateway.asyncio.sleep", fake_sleep)
    gateway = OpenAICompatibleGateway.from_settings(
        Settings(model_provider="openai", model_name="gpt", model_api_key="k")
    )
    response = asyncio.run(
        gateway.complete(ModelRequest(messages=[{"role": "user", "content": "hi"}]))
    )
    assert response.assistant_message["content"] == "限流恢复"
    assert calls["n"] == 3
    assert sleeps == [0.5, 1.0]


def test_openai_adapter_gives_up_after_three_429_attempts(monkeypatch):
    import asyncio

    class RateLimitError(Exception):  # 类名识别分支
        status_code = 429

    calls = {"n": 0}

    async def fake_sleep(seconds):  # noqa: ANN001, ARG001
        return None

    class _Stub:
        async def ainvoke(self, messages):  # noqa: ANN001, ARG002
            calls["n"] += 1
            raise RateLimitError("still limited")

    monkeypatch.setattr("app.harness.model_gateway._build_chat_model", lambda config: _Stub())
    monkeypatch.setattr("app.harness.model_gateway.asyncio.sleep", fake_sleep)
    gateway = OpenAICompatibleGateway.from_settings(
        Settings(model_provider="openai", model_name="gpt", model_api_key="k")
    )
    with pytest.raises(GatewayError) as excinfo:
        asyncio.run(gateway.complete(ModelRequest(messages=[{"role": "user", "content": "hi"}])))
    assert excinfo.value.code == "PROVIDER_UNAVAILABLE"
    assert excinfo.value.retryable is True
    assert calls["n"] == 3


def test_openai_adapter_does_not_retry_http_400(monkeypatch):
    import asyncio

    class BadRequestError(Exception):
        status_code = 400

    calls = {"n": 0}

    class _Stub:
        async def ainvoke(self, messages):  # noqa: ANN001, ARG002
            calls["n"] += 1
            raise BadRequestError("bad request")

    monkeypatch.setattr("app.harness.model_gateway._build_chat_model", lambda config: _Stub())
    gateway = OpenAICompatibleGateway.from_settings(
        Settings(model_provider="openai", model_name="gpt", model_api_key="k")
    )
    with pytest.raises(GatewayError) as excinfo:
        asyncio.run(gateway.complete(ModelRequest(messages=[{"role": "user", "content": "hi"}])))
    assert excinfo.value.code == "INTERNAL_ERROR"
    assert calls["n"] == 1


def test_chat_model_instances_are_cached_per_config():
    from app.harness.model_gateway import _AdapterConfig, _build_chat_model

    config = _AdapterConfig(
        model="cache-test-model-unique",
        api_key="k-cache",
        base_url="https://api.example.test/v1",
        timeout=30.0,
        provider="openai",
    )
    try:
        first = _build_chat_model(config)
        second = _build_chat_model(config)
        assert first is second
    finally:
        _build_chat_model.cache_clear()
