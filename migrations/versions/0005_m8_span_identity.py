"""M8 Span 身份：坐标与来源身份唯一

Revision ID: 0005
Revises: 0004
Create Date: 2026-12-14

契约来源：DEVELOPMENT_SPEC v1.4 第 6.3、8.2.2 节与附录 A.8。

要点：
- 证据坐标的身份键是 `(block_id, start, end, source_role)`；
- 唯一索引保证同一坐标重复物化返回同一行，而不是堆积重复 Span；
- `quote_hash` 是后端现算的校验值，不参与身份键（同一坐标只能有一个正确的哈希）；
- 迁移只加索引，不回填历史行：Gate A 脚手架曾按相同坐标写入，
  若本地库存在重复坐标，先运行 `scripts/reindex.py` 重建或人工清理后再升级。
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0005"
down_revision: str | None = "0004"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_index(
        "uq_spans_identity",
        "spans",
        ["block_id", "start", "end", "source_role"],
        unique=True,
    )


def downgrade() -> None:
    op.drop_index("uq_spans_identity", table_name="spans")
