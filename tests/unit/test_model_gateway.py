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
