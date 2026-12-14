"""M7 语义索引：Block 向量记录与 manifest

Revision ID: 0004
Revises: 0003
Create Date: 2026-12-14

契约来源：DEVELOPMENT_SPEC v1.3 第 6.3、8.2.1、18.1 节与附录 A.2、A.7。

要点：
- `block_embeddings` 只存向量与可过滤元数据，不存文本副本；随 Block 级联删除；
- `vector_index_meta` 记录 provider/model/dim/parser_version 的 manifest 身份；
  与当前配置不一致时由服务层返回 INDEX_NOT_READY，不静默混用；
- 语义索引是派生数据，删除向量记录后精确检索与正文读取不受影响。
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0004"
down_revision: str | None = "0003"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "block_embeddings",
        sa.Column(
            "block_id",
            sa.String(length=64),
            sa.ForeignKey("blocks.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("document_id", sa.String(length=64), nullable=False),
        sa.Column("section_id", sa.String(length=64), nullable=True),
        sa.Column("author_key", sa.String(length=256), nullable=False, server_default=""),
        sa.Column(
            "source_role", sa.String(length=32), nullable=False, server_default="primary_text"
        ),
        sa.Column("block_type", sa.String(length=16), nullable=False, server_default="paragraph"),
        sa.Column("reading_order", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("provider", sa.String(length=64), nullable=False, server_default=""),
        sa.Column("model", sa.String(length=256), nullable=False, server_default=""),
        sa.Column("dim", sa.Integer(), nullable=False),
        sa.Column("index_version", sa.String(length=32), nullable=False, server_default="1"),
        sa.Column("embedding", sa.LargeBinary(), nullable=False),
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
    op.create_index(
        "ix_block_embeddings_document_id", "block_embeddings", ["document_id"], unique=False
    )

    op.create_table(
        "vector_index_meta",
        sa.Column(
            "document_id",
            sa.String(length=64),
            sa.ForeignKey("documents.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("provider", sa.String(length=64), nullable=False, server_default=""),
        sa.Column("model", sa.String(length=256), nullable=False, server_default=""),
        sa.Column("dim", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("index_version", sa.String(length=32), nullable=False, server_default="1"),
        sa.Column("parser_version", sa.String(length=64), nullable=True),
        sa.Column("status", sa.String(length=32), nullable=False, server_default="pending"),
        sa.Column("row_count", sa.Integer(), nullable=False, server_default="0"),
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
    op.drop_table("vector_index_meta")
    op.drop_index("ix_block_embeddings_document_id", table_name="block_embeddings")
    op.drop_table("block_embeddings")
