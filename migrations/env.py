"""Alembic 环境。

开发期也可用 alembic upgrade head 直接建库；应用启动只做检查，不隐式建表。
"""

from logging.config import fileConfig

from alembic import context
from sqlalchemy import engine_from_config, pool

from app.config import get_settings
from app.repository.models import Base

config = context.config

if config.config_file_name is not None:
    # 迁移通常在独立进程中运行，此时需要 ini 的 logging 配置；但测试与脚本会在
    # 同一进程内调用 Alembic，stdlib fileConfig 会清空 root handler 并禁用已有
    # logger（ini 的 disable_existing_loggers 在这里并不生效）。已有 handler 时跳过，
    # 避免破坏应用日志与 pytest capture。
    import logging

    if not logging.getLogger().handlers:
        fileConfig(config.config_file_name, disable_existing_loggers=False)

# 让 alembic-ini 中的占位 URL 与运行时配置保持一致
config.set_main_option("sqlalchemy.url", get_settings().database_url)

target_metadata = Base.metadata


def run_migrations_offline() -> None:
    url = config.get_main_option("sqlalchemy.url")
    context.configure(
        url=url,
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
    )
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    connectable = engine_from_config(
        config.get_section(config.config_ini_section, {}),
        prefix="sqlalchemy.",
        poolclass=pool.NullPool,
    )
    with connectable.connect() as connection:
        context.configure(connection=connection, target_metadata=target_metadata)
        with context.begin_transaction():
            context.run_migrations()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
