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

# M6 精确检索 FTS5 虚表及其影子表统一前缀（spec 7.4.2）。
FTS_TABLE_PREFIX = "search_exact_index"


def include_object(object, name, type_, reflected, compare_to):  # noqa: ANN001, ANN201
    """把 M6 的 FTS5 虚表排除在 autogenerate 漂移检测之外。

    `search_exact_index` 是派生虚表，FTS5 还会为之自动生成 `_content`／`_idx`／`_data`
    等影子表；它们均由迁移显式创建、由检索服务维护。SQLAlchemy 不映射它们，若参与比较
    会在 `alembic check` 中反复报“应删除”。其余表一律正常比较。
    """
    return not (type_ == "table" and name.startswith(FTS_TABLE_PREFIX))


def run_migrations_offline() -> None:
    url = config.get_main_option("sqlalchemy.url")
    context.configure(
        url=url,
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
        include_object=include_object,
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
        context.configure(
            connection=connection,
            target_metadata=target_metadata,
            include_object=include_object,
        )
        with context.begin_transaction():
            context.run_migrations()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
