"""M9 学习会话范围：study_sessions.scope_json

Revision ID: 0006
Revises: 0005
Create Date: 2026-12-14

契约来源：DEVELOPMENT_SPEC v1.5 第 6.3、8.7 节与附录 A.9（D34）。

要点：
- `scope_json` 保存会话绑定的 `BookScope`；会话模式为空 `document_ids` 的书库范围；
- `user_anchor` 继续只存 `ReadingAnchor` 或 null，不把范围混入锚点；
- 迁移只加可空列，不回填：历史会话（M9 之前从未写入）没有范围语义，
  读取方遇到 null 时按“未指定范围”处理，由 M11 建会话时写值。
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0006"
down_revision: str | None = "0005"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("study_sessions", sa.Column("scope_json", sa.JSON(), nullable=True))


def downgrade() -> None:
    op.drop_column("study_sessions", "scope_json")
