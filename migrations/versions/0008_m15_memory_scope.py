"""M15 记忆作用域与审计链显式列

Revision ID: 0008
Revises: 0007
Create Date: 2026-12-19

契约来源：DEVELOPMENT_SPEC v1.14 第 6.3、13.2、14.7 节与附录 A.17（D93/D94）。

要点：
- `memories` / `memory_proposals` 增加显式 `scope_work_id`、`scope_document_id`、
  `source_note_id`；`memories` 另增 `source_proposal_id`（审计链，不再只藏在 payload）；
- 回填：历史行若在 `payload_json` 中记录了 `source_proposal_id` / `scope_work_id` /
  `scope_document_id`，迁移时搬到显式列；payload 里的旧键保留，读取方以显式列为准；
- `evidence_json` 形状统一为 `[{"span_id", "status"}]` 由应用层兼容处理，不在迁移中重写，
  避免把用户证据文本写坏；
- 迁移只加可空列与索引，不回填无法推导的数据。
"""

from collections.abc import Sequence
from contextlib import suppress

import sqlalchemy as sa
from alembic import op

revision: str = "0008"
down_revision: str | None = "0007"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    for table in ("memories", "memory_proposals"):
        op.add_column(table, sa.Column("scope_work_id", sa.String(length=64), nullable=True))
        op.add_column(table, sa.Column("scope_document_id", sa.String(length=64), nullable=True))
        op.add_column(table, sa.Column("source_note_id", sa.String(length=64), nullable=True))
        op.create_index(f"ix_{table}_scope_work_id", table, ["scope_work_id"])
        op.create_index(f"ix_{table}_scope_document_id", table, ["scope_document_id"])
        op.create_index(f"ix_{table}_source_note_id", table, ["source_note_id"])

    op.add_column("memories", sa.Column("source_proposal_id", sa.String(length=64), nullable=True))
    op.create_index("ix_memories_source_proposal_id", "memories", ["source_proposal_id"])

    # 回填历史 JSON 中的审计与作用域字段（仅 SQLite 且 JSON1 可用时）。
    bind = op.get_bind()
    if bind.dialect.name == "sqlite":
        for table, keys in (
            ("memories", ("source_proposal_id", "scope_work_id", "scope_document_id")),
            ("memory_proposals", ("scope_work_id", "scope_document_id")),
        ):
            for key in keys:
                with suppress(Exception):  # JSON1 缺失时跳过回填，不阻塞迁移
                    bind.execute(
                        sa.text(
                            f"UPDATE {table} SET {key} = json_extract(payload_json, '$.{key}') "
                            f"WHERE {key} IS NULL "
                            f"AND json_extract(payload_json, '$.{key}') IS NOT NULL"
                        )
                    )


def downgrade() -> None:
    op.drop_index("ix_memories_source_proposal_id", table_name="memories")
    op.drop_column("memories", "source_proposal_id")
    for table in ("memories", "memory_proposals"):
        op.drop_index(f"ix_{table}_source_note_id", table_name=table)
        op.drop_index(f"ix_{table}_scope_document_id", table_name=table)
        op.drop_index(f"ix_{table}_scope_work_id", table_name=table)
        op.drop_column(table, "source_note_id")
        op.drop_column(table, "scope_document_id")
        op.drop_column(table, "scope_work_id")
