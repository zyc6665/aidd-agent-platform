"""智能体（演示版）会话与消息表。

演示功能使用的两张独立表：``agent_sessions`` 保存一次对话的会话级状态
（JSON 里放计划与每一步的执行状态），``agent_messages`` 保存消息流。
不修改任何既有表，``downgrade`` 直接删表即可完全回退。

Revision ID: 20261201_03
Revises: 20261201_02
"""

import sqlalchemy as sa
from alembic import op

revision = "20261201_03"
down_revision = "20261201_02"
branch_labels = None
depends_on = None


def _existing_tables() -> set[str]:
    bind = op.get_bind()
    return set(sa.inspect(bind).get_table_names())


def upgrade() -> None:
    existing = _existing_tables()
    if "agent_sessions" not in existing:
        op.create_table(
            "agent_sessions",
            sa.Column("id", sa.String(length=36), primary_key=True),
            sa.Column(
                "project_id",
                sa.String(length=36),
                sa.ForeignKey("projects.id"),
                nullable=False,
            ),
            sa.Column(
                "user_id",
                sa.String(length=36),
                sa.ForeignKey("users.id"),
                nullable=False,
            ),
            sa.Column("title", sa.String(length=200), nullable=False, server_default="新会话"),
            sa.Column("status", sa.String(length=32), nullable=False, server_default="idle"),
            sa.Column("state", sa.JSON(), nullable=False, server_default="{}"),
            sa.Column("created_at", sa.DateTime(), nullable=False),
            sa.Column("updated_at", sa.DateTime(), nullable=False),
        )
        op.create_index("ix_agent_sessions_project_id", "agent_sessions", ["project_id"])
        op.create_index("ix_agent_sessions_user_id", "agent_sessions", ["user_id"])
        op.create_index("ix_agent_sessions_status", "agent_sessions", ["status"])
        op.create_index(
            "ix_agent_sessions_project_user", "agent_sessions", ["project_id", "user_id"]
        )

    if "agent_messages" not in existing:
        op.create_table(
            "agent_messages",
            sa.Column("id", sa.String(length=36), primary_key=True),
            sa.Column(
                "session_id",
                sa.String(length=36),
                sa.ForeignKey("agent_sessions.id", ondelete="CASCADE"),
                nullable=False,
            ),
            sa.Column("role", sa.String(length=16), nullable=False),
            sa.Column("content", sa.Text(), nullable=False, server_default=""),
            sa.Column("meta", sa.JSON(), nullable=False, server_default="{}"),
            sa.Column("created_at", sa.DateTime(), nullable=False),
            sa.Column("updated_at", sa.DateTime(), nullable=False),
        )
        op.create_index("ix_agent_messages_session_id", "agent_messages", ["session_id"])


def downgrade() -> None:
    existing = _existing_tables()
    if "agent_messages" in existing:
        op.drop_table("agent_messages")
    if "agent_sessions" in existing:
        op.drop_table("agent_sessions")
