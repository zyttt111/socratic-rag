"""M11 学习会话消息与 Run 请求快照

Revision ID: 0007
Revises: 0006
Create Date: 2026-12-15

契约来源：DEVELOPMENT_SPEC v1.7/v1.8 第 6.3、8.7、14.5 节。

要点：
- `study_runs.request_json` 保存本次 Run 的 query/mode/anchor/scope；
  创建后不可改写（回放与 Trace 还原的事实来源）；
- `study_messages` 只追加，`run_id` 可为空（会话开场系统消息），
  `run_id` 随 Run 删除置 NULL，消息本体保留；
- `ordinal` 为会话内单调递增整数（v1.8，D55），会话恢复按它排序，
  不依赖秒级 `created_at` 或哈希 `id`；
- 索引 `(session_id, ordinal)` 支撑会话恢复时的稳定排序；
- 迁移只加列与表，不回填：M11 之前的会话没有消息，读取方按空列表处理。
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0007"
down_revision: str | None = "0006"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("study_runs", sa.Column("request_json", sa.JSON(), nullable=True))

    op.create_table(
        "study_messages",
        sa.Column("id", sa.String(length=64), primary_key=True),
        sa.Column(
            "session_id",
            sa.String(length=64),
            sa.ForeignKey("study_sessions.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "run_id",
            sa.String(length=64),
            sa.ForeignKey("study_runs.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("ordinal", sa.Integer(), nullable=False),
        sa.Column("role", sa.String(length=16), nullable=False),
        sa.Column("content_json", sa.JSON(), nullable=False),
        sa.Column("anchor_json", sa.JSON(), nullable=True),
        sa.Column("citations_json", sa.JSON(), nullable=True),
        sa.Column("origin", sa.String(length=16), nullable=False, server_default="system"),
        sa.Column(
            "created_at",
            sa.DateTime(),
            server_default=sa.text("(CURRENT_TIMESTAMP)"),
            nullable=False,
        ),
    )
    op.create_index("ix_study_messages_session_id", "study_messages", ["session_id"])
    op.create_index("ix_study_messages_run_id", "study_messages", ["run_id"])
    op.create_index(
        "ix_study_messages_session_order",
        "study_messages",
        ["session_id", "ordinal"],
    )


def downgrade() -> None:
    op.drop_index("ix_study_messages_session_order", table_name="study_messages")
    op.drop_index("ix_study_messages_run_id", table_name="study_messages")
    op.drop_index("ix_study_messages_session_id", table_name="study_messages")
    op.drop_table("study_messages")
    op.drop_column("study_runs", "request_json")
