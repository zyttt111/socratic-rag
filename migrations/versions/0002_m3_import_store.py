"""M3 落库：作者、TOC、source_role、阅读位置、标签与笔记

Revision ID: 0002
Revises: 0001
Create Date: 2026-12-13

契约来源：DEVELOPMENT_SPEC v1.1 第 6.3、7.1、7.7、7.8、14.8 节与附录 A.5 D8。

要点：
- `text_hash` / `quote_hash` 保留 `sha256:` 前缀，宽度 64 → 128（A.5 D8）；
- `blocks.source_role` NOT NULL，历史行默认 `primary_text`；
- `reading_positions` 的 `block_id` / `section_id` 不建外键（7.8 的 POSITION_STALE 语义）；
- `notes` 不挂 documents 级联外键，删书时由应用层标记 source_stale；
- 全部改列使用 batch 模式，避免 SQLite 重建时丢约束。
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0002"
down_revision: str | None = "0001"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "authors",
        sa.Column("id", sa.String(length=64), nullable=False),
        sa.Column("canonical_name", sa.String(length=256), nullable=False),
        sa.Column("aliases_json", sa.JSON(), nullable=True),
        sa.Column("status", sa.String(length=32), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(), server_default=sa.text("(CURRENT_TIMESTAMP)"), nullable=False
        ),
        sa.Column(
            "updated_at", sa.DateTime(), server_default=sa.text("(CURRENT_TIMESTAMP)"), nullable=False
        ),
        sa.PrimaryKeyConstraint("id"),
    )

    with op.batch_alter_table("works") as batch:
        batch.add_column(sa.Column("author_id", sa.String(length=64), nullable=True))
        batch.add_column(sa.Column("author_key", sa.String(length=256), nullable=True))
        batch.create_foreign_key(
            "fk_works_author_id", "authors", ["author_id"], ["id"], ondelete="SET NULL"
        )
        batch.create_index("ix_works_author_id", ["author_id"], unique=False)
        batch.create_index("ix_works_author_key", ["author_key"], unique=False)

    with op.batch_alter_table("documents") as batch:
        batch.add_column(sa.Column("toc_json", sa.JSON(), nullable=True))
        # 上传阶段先建行（status=uploaded），解析成功后才回填 edition_id；
        # 001 的 NOT NULL 会让上传去重无法实现。
        batch.alter_column("edition_id", existing_type=sa.String(length=64), nullable=True)

    with op.batch_alter_table("import_jobs") as batch:
        batch.add_column(
            sa.Column(
                "cancel_requested", sa.Boolean(), server_default=sa.text("0"), nullable=False
            )
        )
        # 标记"该 Job 只是重复上传的回应"，与"原 Job 后来完成变 ready"区分
        batch.add_column(
            sa.Column("duplicate", sa.Boolean(), server_default=sa.text("0"), nullable=False)
        )

    with op.batch_alter_table("blocks") as batch:
        batch.add_column(
            sa.Column(
                "source_role",
                sa.String(length=32),
                server_default="primary_text",
                nullable=False,
            )
        )
        batch.alter_column(
            "text_hash", existing_type=sa.String(length=64), type_=sa.String(length=128)
        )

    with op.batch_alter_table("spans") as batch:
        batch.alter_column(
            "quote_hash", existing_type=sa.String(length=64), type_=sa.String(length=128)
        )

    op.create_index(
        "uq_block_links_edge",
        "block_links",
        ["source_block_id", "target_block_id", "link_type"],
        unique=True,
    )

    op.create_table(
        "reading_positions",
        sa.Column("id", sa.String(length=64), nullable=False),
        sa.Column("document_id", sa.String(length=64), nullable=False),
        sa.Column("section_id", sa.String(length=64), nullable=True),
        sa.Column("block_id", sa.String(length=64), nullable=True),
        sa.Column("selection_start", sa.Integer(), nullable=True),
        sa.Column("selection_end", sa.Integer(), nullable=True),
        sa.Column("pinned", sa.Boolean(), server_default=sa.text("0"), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(), server_default=sa.text("(CURRENT_TIMESTAMP)"), nullable=False
        ),
        sa.Column(
            "updated_at", sa.DateTime(), server_default=sa.text("(CURRENT_TIMESTAMP)"), nullable=False
        ),
        sa.ForeignKeyConstraint(["document_id"], ["documents.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_reading_positions_document_id",
        "reading_positions",
        ["document_id"],
        unique=True,
    )

    op.create_table(
        "document_tags",
        sa.Column("id", sa.String(length=64), nullable=False),
        sa.Column("document_id", sa.String(length=64), nullable=False),
        sa.Column("tag_type", sa.String(length=32), nullable=False),
        sa.Column("label", sa.String(length=256), nullable=False),
        sa.Column("source", sa.String(length=32), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(), server_default=sa.text("(CURRENT_TIMESTAMP)"), nullable=False
        ),
        sa.Column(
            "updated_at", sa.DateTime(), server_default=sa.text("(CURRENT_TIMESTAMP)"), nullable=False
        ),
        sa.ForeignKeyConstraint(["document_id"], ["documents.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("document_id", "tag_type", "label"),
    )
    op.create_index("ix_document_tags_document_id", "document_tags", ["document_id"], unique=False)

    op.create_table(
        "notes",
        sa.Column("id", sa.String(length=64), nullable=False),
        sa.Column("document_id", sa.String(length=64), nullable=False),
        sa.Column("work_id", sa.String(length=64), nullable=True),
        sa.Column("block_id", sa.String(length=64), nullable=False),
        sa.Column("selection_start", sa.Integer(), nullable=True),
        sa.Column("selection_end", sa.Integer(), nullable=True),
        sa.Column("note_type", sa.String(length=32), nullable=False),
        sa.Column("origin", sa.String(length=16), nullable=False),
        sa.Column("body_md", sa.Text(), nullable=False),
        sa.Column("source_run_id", sa.String(length=64), nullable=True),
        sa.Column("source_span_ids", sa.JSON(), nullable=True),
        sa.Column("status", sa.String(length=32), nullable=False),
        sa.Column("revision", sa.Integer(), server_default=sa.text("1"), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(), server_default=sa.text("(CURRENT_TIMESTAMP)"), nullable=False
        ),
        sa.Column(
            "updated_at", sa.DateTime(), server_default=sa.text("(CURRENT_TIMESTAMP)"), nullable=False
        ),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_notes_document_id", "notes", ["document_id"], unique=False)
    op.create_index("ix_notes_work_id", "notes", ["work_id"], unique=False)
    op.create_index("ix_notes_block_id", "notes", ["block_id"], unique=False)


def downgrade() -> None:
    op.drop_index("ix_notes_block_id", table_name="notes")
    op.drop_index("ix_notes_work_id", table_name="notes")
    op.drop_index("ix_notes_document_id", table_name="notes")
    op.drop_table("notes")

    op.drop_index("ix_document_tags_document_id", table_name="document_tags")
    op.drop_table("document_tags")

    op.drop_index("ix_reading_positions_document_id", table_name="reading_positions")
    op.drop_table("reading_positions")

    op.drop_index("uq_block_links_edge", table_name="block_links")

    with op.batch_alter_table("spans") as batch:
        batch.alter_column(
            "quote_hash", existing_type=sa.String(length=128), type_=sa.String(length=64)
        )

    with op.batch_alter_table("blocks") as batch:
        batch.alter_column(
            "text_hash", existing_type=sa.String(length=128), type_=sa.String(length=64)
        )
        batch.drop_column("source_role")

    with op.batch_alter_table("import_jobs") as batch:
        batch.drop_column("duplicate")
        batch.drop_column("cancel_requested")

    with op.batch_alter_table("documents") as batch:
        batch.alter_column("edition_id", existing_type=sa.String(length=64), nullable=False)
        batch.drop_column("toc_json")

    with op.batch_alter_table("works") as batch:
        batch.drop_index("ix_works_author_key")
        batch.drop_index("ix_works_author_id")
        batch.drop_constraint("fk_works_author_id", type_="foreignkey")
        batch.drop_column("author_key")
        batch.drop_column("author_id")

    op.drop_table("authors")
