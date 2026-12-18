"""智能体审计事件表（run manifest 证据链）。

只追加的哈希链事件表 ``agent_audit_events``：记录工具调用、方案审批/驳回等
「谁、何时、基于什么」的审计事实。不修改任何既有表，``downgrade`` 直接删表
即可完全回退。

Revision ID: 20261218_01
Revises: 20261210_01
"""

import sqlalchemy as sa
from alembic import op

revision = "20261218_01"
down_revision = "20261210_01"
branch_labels = None
depends_on = None


def _existing_tables() -> set[str]:
    bind = op.get_bind()
    return set(sa.inspect(bind).get_table_names())


def upgrade() -> None:
    existing = _existing_tables()
    if "agent_audit_events" not in existing:
        op.create_table(
            "agent_audit_events",
            sa.Column("id", sa.String(length=36), primary_key=True),
            sa.Column(
                "session_id",
                sa.String(length=36),
                sa.ForeignKey("agent_sessions.id", ondelete="CASCADE"),
                nullable=False,
            ),
            sa.Column("project_id", sa.String(length=36), sa.ForeignKey("projects.id"), nullable=False),
            sa.Column("plan_id", sa.String(length=64), nullable=True),
            sa.Column("kind", sa.String(length=32), nullable=False),
            sa.Column("actor_user_id", sa.String(length=36), sa.ForeignKey("users.id"), nullable=True),
            sa.Column("payload", sa.JSON(), nullable=False, server_default="{}"),
            sa.Column("prev_hash", sa.String(length=64), nullable=False, server_default=""),
            sa.Column("event_hash", sa.String(length=64), nullable=False, server_default=""),
            sa.Column("created_at", sa.DateTime(), nullable=False),
            sa.Column("updated_at", sa.DateTime(), nullable=False),
        )
        op.create_index(
            "ix_agent_audit_events_session_created",
            "agent_audit_events",
            ["session_id", "created_at"],
        )
        op.create_index("ix_agent_audit_events_project", "agent_audit_events", ["project_id"])


def downgrade() -> None:
    if "agent_audit_events" in _existing_tables():
        op.drop_table("agent_audit_events")
