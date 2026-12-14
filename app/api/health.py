"""健康检查与能力探测（DEVELOPMENT_SPEC 第 14.2、18.3 节）。

原则：非关键能力缺失只降级对应功能，不让整个应用不可用。
"""

import sqlite3
from pathlib import Path

from fastapi import APIRouter, Depends
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.config import get_settings
from app.repository.db import get_engine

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
    settings = get_settings()
    path = settings.calibre_converter_path
    return bool(path) and Path(path).exists()


def _model_configured() -> bool:
    settings = get_settings()
    return bool(settings.model_provider and settings.model_name and settings.model_api_key)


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
    """只返回非敏感配置；密钥永不回显。"""
    settings = get_settings()
    return {
        "app_host": settings.app_host,
        "app_port": settings.app_port,
        "app_data_dir": str(settings.app_data_dir),
        "app_log_level": settings.app_log_level,
        "calibre_configured": bool(settings.calibre_converter_path),
        "model_provider": settings.model_provider or None,
        "model_name": settings.model_name or None,
        "embedding_provider": settings.embedding_provider or None,
        "embedding_model": settings.embedding_model or None,
        "embedding_dim": settings.embedding_dim,
        "embedding_batch_size": settings.embedding_batch_size,
        "agent_max_steps": settings.agent_max_steps,
        "agent_max_tool_failures": settings.agent_max_tool_failures,
        "retrieval_limit": settings.retrieval_limit,
        "retrieval_rrf_k": settings.retrieval_rrf_k,
    }


@page_router.get("/healthz", include_in_schema=False)
async def healthz():
    """k8s/脚本用探针，不依赖数据库。"""
    return {"status": "ok"}
