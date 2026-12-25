"""健康检查与能力探测（DEVELOPMENT_SPEC 第 14.2、18.3 节）。

原则：非关键能力缺失只降级对应功能，不让整个应用不可用。
"""

import sqlite3

from fastapi import APIRouter, Depends
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.config import get_settings
from app.repository.db import get_engine
from app.services.settings import SettingsUpdate

router = APIRouter()
page_router = APIRouter()


def _db_session():
    from app.repository.db import get_session_factory

    session = get_session_factory()()
    try:
        yield session
    finally:
        session.close()


def _migration_status() -> str:
    """读取 alembic_version；未迁移时返回 not_migrated。"""
    engine = get_engine()
    try:
        with engine.connect() as conn:
            version = conn.execute(text("SELECT version_num FROM alembic_version")).scalar()
        return version or "empty"
    except Exception:
        return "not_migrated"


def _calibre_available() -> bool:
    """M16：路径存在且可执行才算可用（只配置路径不意味着能运行）。"""
    from app.importers.mobi import calibre_available

    return calibre_available(get_settings())


def _model_configured() -> bool:
    from app.harness.model_gateway import model_gateway_configured

    return model_gateway_configured(get_settings())


def _embedding_configured() -> bool:
    settings = get_settings()
    return bool(settings.embedding_provider and settings.embedding_model)


@router.get("/health")
async def health(session: Session = Depends(_db_session)):  # noqa: B008
    settings = get_settings()

    db_state = "ok"
    try:
        session.execute(text("SELECT 1"))
    except Exception:
        db_state = "error"

    data_writable = False
    try:
        probe = settings.app_data_dir / ".health_probe"
        settings.app_data_dir.mkdir(parents=True, exist_ok=True)
        probe.write_text("ok", encoding="utf-8")
        probe.unlink()
        data_writable = True
    except OSError:
        data_writable = False

    return {
        "status": "ok" if db_state == "ok" and data_writable else "degraded",
        "database": db_state,
        "migrations": _migration_status(),
        "data_dir_writable": data_writable,
        "frontend_built": (settings.app_frontend_dist / "index.html").exists(),
        "sqlite_version": sqlite3.sqlite_version,
    }


@router.get("/capabilities")
async def capabilities():
    settings = get_settings()
    return {
        "epub": True,
        "mobi": _calibre_available(),
        "calibre_path_configured": bool(settings.calibre_converter_path),
        "embedding": _embedding_configured(),
        "embedding_model": settings.embedding_model or None,
        "embedding_dim": settings.embedding_dim,
        "semantic_index_status": "configured" if _embedding_configured() else "not_configured",
        "llm": _model_configured(),
        "vector_index": "numpy",  # sqlite-vec 未落地前的默认适配器，见 spec 附录 A
        "exact_index": "fts5",
    }


@router.get("/settings")
async def read_settings():
    """只返回非敏感配置与数据发送模式；密钥永不回显（spec 14.2，M21）。"""
    from app.services.settings import settings_payload

    return settings_payload(get_settings())


@router.put("/settings")
async def update_settings(body: SettingsUpdate):
    """修改本地设置并持久化到 `{APP_DATA_DIR}/settings.json`（spec 14.2，M21）。

    省略 = 不变；null = 删除本地覆盖并回退环境变量／.env；空串 = 显式覆盖为空。
    响应与 GET 同形，密钥永不回显。未知字段/非法值由 RequestValidationError 转 422。
    """
    from app.services.settings import (
        apply_runtime_settings,
        persist_settings_update,
        settings_payload,
    )

    persist_settings_update(body)
    apply_runtime_settings()
    return settings_payload()


@page_router.get("/healthz", include_in_schema=False)
async def healthz():
    """k8s/脚本用探针，不依赖数据库。"""
    return {"status": "ok"}
