"""M6 精确检索索引：FTS5 虚表与索引状态

Revision ID: 0003
Revises: 0002
Create Date: 2026-12-14

契约来源：DEVELOPMENT_SPEC v1.2 第 6.3、7.4.2、14.4.1 节与附录 A.1、A.6。

要点：
- `search_exact_index` 是 FTS5 派生索引，可从 `blocks` 与文档元数据完整重建；
  SQLAlchemy 不映射虚表，`migrations/env.py` 的 include_object 将其排除在漂移检测之外；
- `shadow` 列由 CJK 2-gram + 英文/数字词组成，索引与查询共用同一函数（7.4.2）；
- `exact_index_meta` 每文档一行，记录真实构建状态；没有行或 status != ready 视为未就绪；
- 索引失败不阻断正文：meta 标记 degraded，正文仍进入 ready。
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0003"
down_revision: str | None = "0002"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


# 虚表 SQL 单独常量，便于升级与重建脚本共用同一列定义。
FTS_COLUMNS = (
    "block_id UNINDEXED, document_id UNINDEXED, section_id UNINDEXED, "
    "author_key UNINDEXED, source_role UNINDEXED, block_type UNINDEXED, "
    "reading_order UNINDEXED, shadow"
)


def upgrade() -> None:
    # 虚表无需 IF NOT EXISTS 以外的 Alembic 抽象；SQLite 的 FTS5 建表语法直接执行。
    op.execute(
        "CREATE VIRTUAL TABLE IF NOT EXISTS search_exact_index "
        f"USING fts5({FTS_COLUMNS}, tokenize='unicode61')"
    )

    op.create_table(
        "exact_index_meta",
        sa.Column(
            "document_id",
            sa.String(length=64),
            sa.ForeignKey("documents.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("status", sa.String(length=32), nullable=False, server_default="pending"),
        sa.Column("row_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("tokenizer", sa.String(length=64), nullable=False),
        sa.Column("index_version", sa.String(length=32), nullable=False),
        sa.Column("build_started_at", sa.DateTime(), nullable=True),
        sa.Column("build_finished_at", sa.DateTime(), nullable=True),
        sa.Column("error_code", sa.String(length=64), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(),
            server_default=sa.text("(CURRENT_TIMESTAMP)"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(),
            server_default=sa.text("(CURRENT_TIMESTAMP)"),
            nullable=False,
        ),
    )


def downgrade() -> None:
    op.drop_table("exact_index_meta")
    op.execute("DROP TABLE IF EXISTS search_exact_index")
