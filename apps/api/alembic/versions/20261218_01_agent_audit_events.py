"""智能体审计事件表（run manifest 证据链）。

只追加的哈希链事件表 ``agent_audit_events``：记录工具调用、方案审批/驳回等
「谁、何时、基于什么」的审计事实。不修改任何既有表，``downgrade`` 直接删表
即可完全回退。

为避免与外部 / 历史遗留的同名表混淆，``upgrade`` 与 ``downgrade`` 在表已存在
时都会先校验列签名：仅当列集合与本迁移期望完全一致才幂等跳过或删除；签名
不一致时 fail-fast 抛 ``RuntimeError``，不做部分创建，也不误删同名外部表。

Revision ID: 20261218_01
Revises: 20261210_01
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import context, op

revision = "20261218_01"
down_revision = "20261210_01"
branch_labels = None
depends_on = None

_TABLE_NAME = "agent_audit_events"
_EXPECTED_COLUMNS = frozenset(
    {
        "id",
        "session_id",
        "project_id",
        "plan_id",
        "kind",
        "actor_user_id",
        "payload",
        "prev_hash",
        "event_hash",
        "created_at",
        "updated_at",
    }
)


def _existing_tables() -> set[str]:
    """在线模式读取现有表；离线 ``--sql`` 模式无法 inspect，视为空。"""
    if context.is_offline_mode():
        return set()
    return set(sa.inspect(op.get_bind()).get_table_names())


def _existing_columns() -> set[str]:
    if context.is_offline_mode():
        return set()
    inspector = sa.inspect(op.get_bind())
    return {column["name"] for column in inspector.get_columns(_TABLE_NAME)}


def _assert_column_signature() -> None:
    actual = _existing_columns()
    missing = sorted(_EXPECTED_COLUMNS - actual)
    unexpected = sorted(actual - _EXPECTED_COLUMNS)
    if missing or unexpected:
        raise RuntimeError(
            f"迁移 20261218_01 拒绝操作已存在的表 {_TABLE_NAME}：列签名不一致"
            f"（缺少列={missing}，未知列={unexpected}）。"
            "请人工核对同名表来源后再执行迁移，迁移不会覆盖或删除该表。"
        )


def _create_table() -> None:
    op.create_table(
        _TABLE_NAME,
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
        _TABLE_NAME,
        ["session_id", "created_at"],
    )
    op.create_index("ix_agent_audit_events_project", _TABLE_NAME, ["project_id"])


def upgrade() -> None:
    if _TABLE_NAME in _existing_tables():
        # 表已存在：列签名一致才视为已完成（幂等跳过），否则 fail-fast。
        _assert_column_signature()
        return
    _create_table()


def downgrade() -> None:
    if context.is_offline_mode():
        # 离线脚本无法 inspect 现有表；按「表由本迁移创建」的假设输出 DROP。
        op.drop_table(_TABLE_NAME)
        return
    if _TABLE_NAME not in _existing_tables():
        return
    # 仅当列签名与本迁移完全一致时才删除，避免误删外部同名表。
    _assert_column_signature()
    op.drop_table(_TABLE_NAME)
