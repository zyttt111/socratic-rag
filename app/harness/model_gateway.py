"""模型网关（DEVELOPMENT_SPEC 9.2、18.1，v1.5）。

项目只依赖自有 `ModelGateway` Protocol；LangChain 只作为 Adapter 的实现细节。
厂商响应字段（OpenAI 的 `finish_reason`、Anthropic 的 `content` block 等）
必须在本模块内转换为 `ModelResponse`，不得泄漏到业务层。

- `FakeModelGateway`：离线测试脚本化响应，不访问网络；
- `OpenAICompatibleGateway`：OpenAI 兼容 `/chat/completions`（可指向自托管端点）；
- `AnthropicGateway`：Anthropic Messages API；
- `create_model_gateway()`：按配置创建；未配置返回 None（能力降级，不抛错）。
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, Protocol

from app.config import Settings, get_settings
from app.domain.harness import ModelRequest, ModelResponse

logger = logging.getLogger("app.harness.model")

DEFAULT_OPENAI_BASE_URL = "https://api.openai.com/v1"
SUPPORTED_PROVIDERS = ("openai", "anthropic")


class GatewayError(Exception):
    """网关统一错误；`code` 来自 spec 9.4，业务层不接触厂商异常类型。"""

    def __init__(self, code: str, message: str, retryable: bool = False):
        super().__init__(message)
        self.code = code
        self.message = message
        self.retryable = retryable


class ModelGateway(Protocol):
    async def complete(self, request: ModelRequest) -> ModelResponse: ...


def _extract_content(message: Any) -> str:
    """把 AIMessage.content（str 或 block 列表）压成纯文本，供统一信封使用。"""
    content = getattr(message, "content", "")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for block in content:
            if isinstance(block, str):
                parts.append(block)
            elif isinstance(block, dict) and isinstance(block.get("text"), str):
                parts.append(block["text"])
        return "".join(parts)
    return str(content or "")


def _extract_usage(message: Any) -> dict[str, int | float]:
    """只保留 Provider 真实返回的 token 计数；没有数据时返回空 dict（17.7）。"""
    usage = getattr(message, "usage_metadata", None) or {}
    result: dict[str, int | float] = {}
    for key in ("input_tokens", "output_tokens", "total_tokens"):
        value = usage.get(key) if isinstance(usage, dict) else None
        if isinstance(value, (int, float)):
            result[key] = value
    return result


def _extract_tool_calls(message: Any) -> list[dict[str, Any]]:
    calls: list[dict[str, Any]] = []
    for call in getattr(message, "tool_calls", None) or []:
        if not isinstance(call, dict):
            continue
        arguments = call.get("args")
        if arguments is None:
            arguments = {}
        if not isinstance(arguments, dict):
            raise GatewayError("INTERNAL_ERROR", "模型返回的工具参数不是对象。")
        calls.append(
            {"id": str(call.get("id") or ""), "name": str(call.get("name") or ""), "arguments": arguments}
        )
    return calls


def _extract_finish_reason(message: Any) -> str:
    metadata = getattr(message, "response_metadata", None) or {}
    for key in ("finish_reason", "stop_reason"):
        value = metadata.get(key) if isinstance(metadata, dict) else None
        if isinstance(value, str) and value:
            return value
    return "stop"


def _to_response(message: Any, *, role: str) -> ModelResponse:
    return ModelResponse(
        assistant_message={"role": "assistant", "content": _extract_content(message)},
        tool_calls=_extract_tool_calls(message),
        finish_reason=_extract_finish_reason(message),
        usage=_extract_usage(message),
    )


def _messages_for_lc(request: ModelRequest, *, provider: str) -> list[dict[str, Any]]:
    """统一消息格式转 LangChain dict；只做角色与内容形状校验，不做语义改写。

    spec 9.2（v1.6）历史回放形状：
    - assistant 轮可携带 `tool_calls: [{"id","name","arguments"}]`；
    - tool 轮必须带 `tool_call_id`（与前置 assistant 轮的 id 对应）。

    LangChain 的 dict 转换只认 OpenAI 风格 `tool_calls[].function.{name,arguments}` 或
    `{name,args,id}`；这里把项目中性形状映射为 LangChain 形状。厂商字段仍不出 Adapter。
    """
    messages: list[dict[str, Any]] = []
    for raw in request.messages:
        role = raw.get("role")
        if role not in {"system", "user", "assistant", "tool"}:
            raise GatewayError("INVALID_ARGUMENTS", f"不支持的消息角色：{role}")
        if role == "tool" and "tool_call_id" not in raw:
            raise GatewayError("INVALID_ARGUMENTS", "tool 消息缺少 tool_call_id。")
        converted = {key: value for key, value in raw.items() if value is not None}
        if role == "assistant" and converted.get("tool_calls"):
            converted["tool_calls"] = _tool_calls_for_lc(converted["tool_calls"])
        messages.append(converted)
    return messages


def _tool_calls_for_lc(tool_calls: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """中性 `{id,name,arguments}` → LangChain `{id,name,args}`；非法形状显式失败。"""
    mapped: list[dict[str, Any]] = []
    for call in tool_calls:
        call_id = call.get("id")
        name = call.get("name")
        arguments = call.get("arguments", {})
        if not isinstance(call_id, str) or not call_id:
            raise GatewayError("INVALID_ARGUMENTS", "assistant tool_call 缺少非空 id。")
        if not isinstance(name, str) or not name:
            raise GatewayError("INVALID_ARGUMENTS", "assistant tool_call 缺少工具名。")
        if not isinstance(arguments, dict):
            raise GatewayError("INVALID_ARGUMENTS", "assistant tool_call arguments 必须是对象。")
        mapped.append({"id": call_id, "name": name, "args": arguments})
    return mapped


@dataclass
class FakeModelGateway:
    """离线测试用的脚本化网关。

    `responses` 依次返回；元素可以是 `ModelResponse`、GatewayError 或可调用对象
    （接收 `ModelRequest` 返回 `ModelResponse`）。响应耗尽后抛 `INTERNAL_ERROR`。
    """

    responses: list[Any] = field(default_factory=list)
    delay_seconds: float = 0.0
    requests: list[ModelRequest] = field(default_factory=list)
    provider: str = "fake"

    async def complete(self, request: ModelRequest) -> ModelResponse:
        self.requests.append(request)
        if self.delay_seconds:
            await asyncio.sleep(self.delay_seconds)
        if not self.responses:
            raise GatewayError("INTERNAL_ERROR", "FakeGateway 没有剩余响应。")
        response = self.responses.pop(0)
        if isinstance(response, GatewayError):
            raise response
        if callable(response):
            response = response(request)
        if not isinstance(response, ModelResponse):
            raise GatewayError("INTERNAL_ERROR", "FakeGateway 响应类型不正确。")
        return response


@dataclass(frozen=True)
class _AdapterConfig:
    model: str
    api_key: str
    base_url: str
    timeout: float
    provider: str


def _build_chat_model(config: _AdapterConfig) -> Any:
    """构造 LangChain ChatModel；import 放这里，未配置模型的进程不加载厂商 SDK。"""
    if config.provider == "openai":
        from langchain_openai import ChatOpenAI

        return ChatOpenAI(
            model=config.model,
            api_key=config.api_key,
            base_url=config.base_url or DEFAULT_OPENAI_BASE_URL,
            timeout=config.timeout,
            max_retries=0,  # 重试由本模块统一控制，避免与 LangChain 叠加
        )
    if config.provider == "anthropic":
        from langchain_anthropic import ChatAnthropic

        return ChatAnthropic(
            model=config.model,
            anthropic_api_key=config.api_key,
            anthropic_api_url=config.base_url or None,
            default_request_timeout=config.timeout,
            max_retries=0,
        )
    raise GatewayError("PROVIDER_UNAVAILABLE", f"未知 MODEL_PROVIDER：{config.provider}")


@dataclass(frozen=True)
class _LangChainGateway:
    """共享的 LangChain Adapter 主体；厂商差异只在 `_build_chat_model`。"""

    config: _AdapterConfig

    async def complete(self, request: ModelRequest) -> ModelResponse:
        try:
            messages = _messages_for_lc(request, provider=self.config.provider)
        except GatewayError:
            raise
        attempts = 0
        while True:
            attempts += 1
            try:
                message = await self._invoke(messages, request)
                break
            except GatewayError as exc:
                if not exc.retryable or attempts >= 2:
                    raise
                await asyncio.sleep(0.2 * attempts)
            except Exception as exc:  # noqa: BLE001 - 未识别的异常不得泄漏给业务层
                logger.warning("模型调用出现未识别异常：%s", type(exc).__name__)
                raise GatewayError("INTERNAL_ERROR", "模型调用失败。") from None
        return _to_response(message, role=self.config.provider)

    async def _invoke(self, messages: list[dict[str, Any]], request: ModelRequest) -> Any:
        model = _build_chat_model(self.config)
        runnable = model.bind_tools(request.tools) if request.tools else model
        try:
            return await runnable.ainvoke(messages)
        except Exception as exc:  # noqa: BLE001
            if _is_transient(exc):
                raise GatewayError(
                    "PROVIDER_UNAVAILABLE", "模型服务暂时不可用。", retryable=True
                ) from exc
            if _is_timeout(exc):
                raise GatewayError("TIMEOUT", "模型调用超时。", retryable=True) from exc
            raise


def _is_transient(exc: Exception) -> bool:
    """保守判定：只把网络/5xx 视为可重试，4xx 配置错误不重试。"""
    status = getattr(exc, "status_code", None) or getattr(exc, "status", None)
    if isinstance(status, int) and status >= 500:
        return True
    name = type(exc).__name__.lower()
    return any(token in name for token in ("connection", "apiconnection", "internalserver"))


def _is_timeout(exc: Exception) -> bool:
    name = type(exc).__name__.lower()
    return "timeout" in name or "timedout" in name


@dataclass(frozen=True)
class OpenAICompatibleGateway:
    config: _AdapterConfig

    @classmethod
    def from_settings(cls, settings: Settings) -> OpenAICompatibleGateway:
        return cls(
            _AdapterConfig(
                model=settings.model_name,
                api_key=settings.model_api_key,
                base_url=settings.model_base_url,
                timeout=settings.model_timeout_seconds,
                provider="openai",
            )
        )

    async def complete(self, request: ModelRequest) -> ModelResponse:
        return await _LangChainGateway(self.config).complete(request)


@dataclass(frozen=True)
class AnthropicGateway:
    config: _AdapterConfig

    @classmethod
    def from_settings(cls, settings: Settings) -> AnthropicGateway:
        return cls(
            _AdapterConfig(
                model=settings.model_name,
                api_key=settings.model_api_key,
                base_url=settings.model_base_url,
                timeout=settings.model_timeout_seconds,
                provider="anthropic",
            )
        )

    async def complete(self, request: ModelRequest) -> ModelResponse:
        return await _LangChainGateway(self.config).complete(request)


def model_gateway_configured(settings: Settings | None = None) -> bool:
    """与 `/api/v1/capabilities` 的 `llm` 判定保持一致（spec 18.3）。"""
    settings = settings or get_settings()
    return bool(
        settings.model_provider in SUPPORTED_PROVIDERS
        and settings.model_name
        and settings.model_api_key
    )


def create_model_gateway(
    settings: Settings | None = None,
    gateway_cls: Callable[..., Any] | None = None,
) -> ModelGateway | None:
    """按配置创建网关；未配置或未知 Provider 返回 None，不抛异常。

    `gateway_cls` 供测试注入假 Provider 类（例如在测试中禁用网络 SDK）。
    """
    settings = settings or get_settings()
    if not model_gateway_configured(settings):
        if settings.model_provider and settings.model_provider not in SUPPORTED_PROVIDERS:
            logger.warning("忽略未知 MODEL_PROVIDER：%s", settings.model_provider)
        return None
    provider = settings.model_provider
    if callback := gateway_cls:
        return callback(provider=provider, settings=settings)
    if provider == "openai":
        return OpenAICompatibleGateway.from_settings(settings)
    return AnthropicGateway.from_settings(settings)


def parse_tool_arguments(raw: str | dict[str, Any] | None) -> dict[str, Any]:
    """解析模型给出的工具参数 JSON；只接受对象。Parser 错误交给 Tool Runtime 映射。"""
    if raw is None:
        return {}
    if isinstance(raw, dict):
        return raw
    try:
        value = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ValueError(f"工具参数不是合法 JSON：{exc}") from exc
    if not isinstance(value, dict):
        raise ValueError("工具参数必须是 JSON 对象")
    return value
