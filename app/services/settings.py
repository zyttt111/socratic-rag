"""运行时可修改的本地设置（DEVELOPMENT_SPEC 14.2、18.1，M21/v1.20，D128–D130）。

- `read_settings_payload()`：`GET /api/v1/settings` 的响应（非敏感配置 + 数据发送模式）；
- `validate_settings_update()`：`PUT /api/v1/settings` 请求体校验与「省略/空串/null」语义；
- `persist_settings_overrides()`：原子写 `{APP_DATA_DIR}/settings.json`（0600）；
- `derive_data_sending()`：按当前 provider 配置只读推导 16.5 的五类数据去向；
- `apply_runtime_settings()`：清配置缓存后刷新日志脱敏密钥与运行中服务持有的 settings。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.config import (
    SETTINGS_OVERRIDE_KEYS,
    Settings,
    get_settings,
    read_settings_overrides,
    write_settings_overrides,
)
from app.services.errors import ServiceError

SUPPORTED_MODEL_PROVIDERS = ("", "openai", "anthropic")
LOCAL_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})


class SettingsUpdate(BaseModel):
    """`PUT /api/v1/settings` 请求体；未知字段 422（extra=forbid）。"""

    model_config = ConfigDict(extra="forbid")

    calibre_converter_path: str | None = None
    model_provider: str | None = None
    model_name: str | None = None
    model_base_url: str | None = None
    model_api_key: str | None = None
    embedding_provider: str | None = None
    embedding_model: str | None = None
    embedding_base_url: str | None = None
    embedding_api_key: str | None = None
    embedding_dim: int | None = Field(default=None, ge=1)

    @field_validator("model_provider")
    @classmethod
    def _check_model_provider(cls, value: str | None) -> str | None:
        if value is not None and value not in SUPPORTED_MODEL_PROVIDERS:
            raise ValueError(f"model_provider 必须是 {sorted(SUPPORTED_MODEL_PROVIDERS)} 之一")
        return value


def _url_host(url: str) -> str:
    try:
        parsed = urlparse(url)
    except ValueError:
        return ""
    return (parsed.hostname or "").lower()


def _sending_for(*, configured: bool, base_url: str) -> str:
    if not configured:
        return "not_configured"
    if base_url and _url_host(base_url) in LOCAL_HOSTS:
        return "local"
    # 留空 base_url 使用各 Provider 的默认端点（云端）。
    return "cloud"


def derive_data_sending(settings: Settings) -> dict[str, str]:
    """spec 16.5 的五类数据去向（只读推导，不提供强制开关）。"""
    llm = _sending_for(
        configured=bool(settings.model_provider and settings.model_name),
        base_url=settings.model_base_url,
    )
    embedding = _sending_for(
        configured=bool(settings.embedding_provider and settings.embedding_model),
        base_url=settings.embedding_base_url,
    )
    return {
        "book_parsing": "local",
        "index_storage": "local",
        "llm": llm,
        "embedding": embedding,
        "memory_and_export": "local",
    }


def data_sending_mode(data_sending: dict[str, str]) -> str:
    return "cloud_enabled" if "cloud" in (data_sending.get("llm"), data_sending.get("embedding")) else "local_only"


def settings_payload(settings: Settings | None = None) -> dict[str, Any]:
    """`GET /api/v1/settings` 响应。密钥永不回显，只返回 `*_configured` 布尔。"""
    settings = settings or get_settings()
    data_sending = derive_data_sending(settings)
    return {
        "app_host": settings.app_host,
        "app_port": settings.app_port,
        "app_data_dir": str(settings.app_data_dir),
        "app_log_level": settings.app_log_level,
        "calibre_configured": bool(settings.calibre_converter_path),
        "calibre_converter_path": settings.calibre_converter_path or "",
        "model_provider": settings.model_provider or None,
        "model_name": settings.model_name or None,
        "model_base_url": settings.model_base_url or "",
        "model_api_key_configured": bool(settings.model_api_key),
        "embedding_provider": settings.embedding_provider or None,
        "embedding_model": settings.embedding_model or None,
        "embedding_base_url": settings.embedding_base_url or "",
        "embedding_api_key_configured": bool(settings.embedding_api_key),
        "embedding_dim": settings.embedding_dim,
        "embedding_batch_size": settings.embedding_batch_size,
        "agent_max_steps": settings.agent_max_steps,
        "agent_max_tool_failures": settings.agent_max_tool_failures,
        "retrieval_limit": settings.retrieval_limit,
        "retrieval_rrf_k": settings.retrieval_rrf_k,
        "study_graph_enabled": settings.study_graph_enabled,
        "data_sending_mode": data_sending_mode(data_sending),
        "data_sending": data_sending,
    }


def update_to_overrides(
    body: SettingsUpdate, existing: dict[str, Any]
) -> dict[str, Any]:
    """把请求体合并到现有覆盖：省略 = 不变；null = 删除覆盖；空串 = 显式覆盖为空。"""
    merged = dict(existing)
    for field in SETTINGS_OVERRIDE_KEYS:
        if field not in body.model_fields_set:
            continue
        value = getattr(body, field)
        if value is None:
            merged.pop(field, None)
        else:
            merged[field] = value
    return merged


def persist_settings_update(
    body: SettingsUpdate, *, base_settings: Settings | None = None
) -> dict[str, Any]:
    """校验并写入本地覆盖文件，返回写入后的覆盖内容（写前不改变运行中配置）。"""
    base = base_settings or get_settings()
    path: Path = base.settings_overrides_path
    try:
        existing = read_settings_overrides(path)
        merged = update_to_overrides(body, existing)
        changed = merged != existing
        if changed:
            write_settings_overrides(path, merged)
    except OSError as exc:
        raise ServiceError(
            "INTERNAL_ERROR", "无法写入本地设置文件。", 500, {"reason": "settings_write_failed"}
        ) from exc
    return merged


def apply_runtime_settings() -> Settings:
    """清缓存重读覆盖文件，并刷新日志脱敏密钥与运行中服务持有的 settings。"""
    from app.harness.run_manager import get_run_manager
    from app.logging import refresh_secrets
    from app.services.imports import get_import_service

    get_settings.cache_clear()
    settings = get_settings()
    refresh_secrets(settings)
    get_import_service().update_settings(settings)
    get_run_manager().update_settings(settings)
    return settings


__all__ = [
    "SettingsUpdate",
    "apply_runtime_settings",
    "data_sending_mode",
    "derive_data_sending",
    "persist_settings_update",
    "settings_payload",
    "update_to_overrides",
]
