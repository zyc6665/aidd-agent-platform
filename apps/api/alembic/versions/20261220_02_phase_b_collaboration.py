"""Phase B 协作运行时数据层（设计 v2.0 §6.1）。

新增 7 张表：branch_dependencies / agent_delegations / agent_deliveries /
agent_waitpoints / wait_members / review_issues / plan_deltas；并为
research_branches 追加扩展列 controller / paused / required / input_digest /
route_state。

幂等语义：基线迁移 ``20260624_01`` 通过 ``Base.metadata.create_all(checkfirst=True)``
建表，``app.models`` 已注册全部模型，因此基线会提前建出这 7 张表以及
research_branches 的扩展列。本迁移沿用仓库约定：

* 7 张新表：upgrade 先核对已存在目标表的列签名，结构不一致则 ``RuntimeError`` 且
  不创建任何表；结构一致则跳过，仅创建缺失表。downgrade 先校验签名，任一不匹配即
  ``RuntimeError`` 且不删除任何表；匹配则逆序删除存在的表。
* research_branches 扩展列：upgrade 仅对缺失列 ``add_column``（不存在的表由 A 迁移
  创建）；downgrade 先删扩展列，再逆序删除本迁移新增表，绝不触碰 A 阶段四张表。

JSONB：规则/清单类列使用 ``sa.JSON().with_variant(JSONB, "postgresql")``，保证
PostgreSQL 生成 ``JSONB``、SQLite 与达梦 8 仍可编译。

Revision ID: 20261220_02
Revises: 20261220_01
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "20261220_02"
down_revision = "20261220_01"
branch_labels = None
depends_on = None

TABLE_NAMES: tuple[str, ...] = (
    "branch_dependencies",
    "agent_delegations",
    "agent_deliveries",
    "agent_waitpoints",
    "wait_members",
    "review_issues",
    "plan_deltas",
)

BRANCH_EXTENSION_COLUMNS: tuple[str, ...] = (
    "controller",
    "paused",
    "required",
    "input_digest",
    "route_state",
)

#: 7 张新表的期望列签名（与 app/models/collaboration.py 及本迁移 create_table 一致）。
EXPECTED_COLUMNS: dict[str, frozenset[str]] = {
    "branch_dependencies": frozenset(
        {
            "id",
            "campaign_id",
            "parent_branch_id",
            "child_branch_id",
            "required_ref",
            "condition",
            "satisfied_by",
            "created_at",
            "updated_at",
        }
    ),
    "agent_delegations": frozenset(
        {
            "id",
            "campaign_id",
            "delegation_key",
            "attempt",
            "source_turn",
            "target_thread",
            "role",
            "role_version",
            "scope_ref",
            "deliverable",
            "deadline",
            "question",
            "input_refs",
            "allowed_actions",
            "grant_ref",
            "state",
            "created_at",
            "updated_at",
        }
    ),
    "agent_deliveries": frozenset(
        {
            "id",
            "campaign_id",
            "task",
            "digest",
            "source_epoch",
            "snapshot_ref",
            "usable",
            "reason",
            "payload",
            "created_at",
            "updated_at",
        }
    ),
    "agent_waitpoints": frozenset(
        {
            "id",
            "campaign_id",
            "thread_id",
            "turn",
            "generation",
            "policy",
            "state",
            "deadline",
            "created_at",
            "updated_at",
        }
    ),
    "wait_members": frozenset(
        {
            "id",
            "waitpoint_id",
            "task",
            "required",
            "state",
            "created_at",
            "updated_at",
        }
    ),
    "review_issues": frozenset(
        {
            "id",
            "campaign_id",
            "recommendation_id",
            "candidate_ref",
            "kind",
            "blocking_scope",
            "refs",
            "resolution_ref",
            "status",
            "created_at",
            "updated_at",
        }
    ),
    "plan_deltas": frozenset(
        {
            "id",
            "campaign_id",
            "base_revision",
            "cycle",
            "affected",
            "reuse_refs",
            "invalidated_refs",
            "cost_bound",
            "decision",
            "plan_digest",
            "created_at",
            "updated_at",
        }
    ),
}


def _json_type() -> sa.types.TypeEngine:
    """PostgreSQL 用 ``JSONB``，SQLite / 达梦沿用通用 ``JSON``。"""
    return sa.JSON().with_variant(JSONB, "postgresql")


def _inspector() -> sa.engine.reflection.Inspector:
    return sa.inspect(op.get_bind())


def _existing_target_columns() -> dict[str, set[str]]:
    """返回已存在的 7 张目标表及其实际列集合。"""
    inspector = _inspector()
    existing_tables = set(inspector.get_table_names())
    return {
        table_name: {column["name"] for column in inspector.get_columns(table_name)}
        for table_name in TABLE_NAMES
        if table_name in existing_tables
    }


def _column_mismatches(
    existing_columns: dict[str, set[str]],
) -> dict[str, dict[str, list[str]]]:
    """比较已存在目标表的列集合与期望签名，返回差异明细。"""
    mismatches: dict[str, dict[str, list[str]]] = {}
    for table_name, actual_columns in existing_columns.items():
        expected = set(EXPECTED_COLUMNS[table_name])
        if actual_columns != expected:
            mismatches[table_name] = {
                "missing": sorted(expected - actual_columns),
                "unexpected": sorted(actual_columns - expected),
            }
    return mismatches


def _format_mismatches(mismatches: dict[str, dict[str, list[str]]]) -> str:
    return "；".join(
        f"{table_name}（缺少列：{detail['missing'] or '无'}，"
        f"多出列：{detail['unexpected'] or '无'}）"
        for table_name, detail in sorted(mismatches.items())
    )


def _existing_columns(table_name: str) -> set[str] | None:
    """返回指定表实际列集合；表不存在时返回 None。"""
    inspector = _inspector()
    if table_name not in set(inspector.get_table_names()):
        return None
    return {column["name"] for column in inspector.get_columns(table_name)}


def _create_branch_dependencies() -> None:
    op.create_table(
        "branch_dependencies",
        sa.Column("id", sa.String(length=36), primary_key=True),
        sa.Column(
            "campaign_id",
            sa.String(length=36),
            sa.ForeignKey("campaigns.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "parent_branch_id",
            sa.String(length=36),
            sa.ForeignKey("research_branches.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "child_branch_id",
            sa.String(length=36),
            sa.ForeignKey("research_branches.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("required_ref", sa.String(length=255), nullable=False),
        sa.Column("condition", _json_type(), nullable=False, server_default="{}"),
        sa.Column("satisfied_by", _json_type(), nullable=False, server_default="{}"),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.UniqueConstraint(
            "campaign_id",
            "parent_branch_id",
            "child_branch_id",
            "required_ref",
            name="uq_branch_dependencies_parent_child_required",
        ),
    )
    op.create_index(
        "ix_branch_dependencies_campaign_child",
        "branch_dependencies",
        ["campaign_id", "child_branch_id"],
    )


def _create_agent_delegations() -> None:
    op.create_table(
        "agent_delegations",
        sa.Column("id", sa.String(length=36), primary_key=True),
        sa.Column(
            "campaign_id",
            sa.String(length=36),
            sa.ForeignKey("campaigns.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("delegation_key", sa.String(length=128), nullable=False),
        sa.Column("attempt", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("source_turn", sa.String(length=64), nullable=False),
        sa.Column("target_thread", sa.String(length=64), nullable=False),
        sa.Column("role", sa.String(length=64), nullable=False),
        sa.Column("role_version", sa.String(length=64), nullable=False),
        sa.Column("scope_ref", sa.String(length=255), nullable=False),
        sa.Column("deliverable", sa.String(length=255), nullable=False),
        sa.Column("deadline", sa.DateTime(), nullable=True),
        sa.Column("question", sa.Text(), nullable=False),
        sa.Column("input_refs", _json_type(), nullable=False, server_default="[]"),
        sa.Column("allowed_actions", _json_type(), nullable=False, server_default="[]"),
        sa.Column("grant_ref", sa.String(length=36), nullable=True),
        sa.Column("state", sa.String(length=32), nullable=False, server_default="pending"),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.UniqueConstraint(
            "delegation_key",
            "attempt",
            name="uq_agent_delegations_key_attempt",
        ),
    )
    op.create_index(
        "ix_agent_delegations_campaign_state",
        "agent_delegations",
        ["campaign_id", "state"],
    )


def _create_agent_deliveries() -> None:
    op.create_table(
        "agent_deliveries",
        sa.Column("id", sa.String(length=36), primary_key=True),
        sa.Column(
            "campaign_id",
            sa.String(length=36),
            sa.ForeignKey("campaigns.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("task", sa.String(length=64), nullable=False),
        sa.Column("digest", sa.String(length=128), nullable=False),
        sa.Column("source_epoch", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("snapshot_ref", sa.String(length=255), nullable=True),
        sa.Column("usable", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("reason", sa.Text(), nullable=True),
        sa.Column("payload", _json_type(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.UniqueConstraint(
            "campaign_id",
            "task",
            "digest",
            name="uq_agent_deliveries_campaign_task_digest",
        ),
    )
    op.create_index("ix_agent_deliveries_digest", "agent_deliveries", ["digest"])


def _create_agent_waitpoints() -> None:
    op.create_table(
        "agent_waitpoints",
        sa.Column("id", sa.String(length=36), primary_key=True),
        sa.Column(
            "campaign_id",
            sa.String(length=36),
            sa.ForeignKey("campaigns.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("thread_id", sa.String(length=64), nullable=False),
        sa.Column("turn", sa.String(length=64), nullable=False),
        sa.Column("generation", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("policy", sa.String(length=64), nullable=False),
        sa.Column("state", sa.String(length=32), nullable=False, server_default="waiting"),
        sa.Column("deadline", sa.DateTime(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.UniqueConstraint(
            "thread_id",
            "turn",
            "generation",
            name="uq_agent_waitpoints_thread_turn_generation",
        ),
    )
    op.create_index(
        "ix_agent_waitpoints_campaign_state",
        "agent_waitpoints",
        ["campaign_id", "state"],
    )


def _create_wait_members() -> None:
    op.create_table(
        "wait_members",
        sa.Column("id", sa.String(length=36), primary_key=True),
        sa.Column(
            "waitpoint_id",
            sa.String(length=36),
            sa.ForeignKey("agent_waitpoints.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("task", sa.String(length=64), nullable=False),
        sa.Column("required", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("state", sa.String(length=32), nullable=False, server_default="pending"),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.UniqueConstraint(
            "waitpoint_id",
            "task",
            name="uq_wait_members_waitpoint_task",
        ),
    )


def _create_review_issues() -> None:
    op.create_table(
        "review_issues",
        sa.Column("id", sa.String(length=36), primary_key=True),
        sa.Column(
            "campaign_id",
            sa.String(length=36),
            sa.ForeignKey("campaigns.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("recommendation_id", sa.String(length=64), nullable=False),
        sa.Column("candidate_ref", sa.String(length=128), nullable=False),
        sa.Column("kind", sa.String(length=64), nullable=False),
        sa.Column("blocking_scope", sa.String(length=64), nullable=False),
        sa.Column("refs", _json_type(), nullable=False, server_default="[]"),
        sa.Column("resolution_ref", sa.String(length=255), nullable=True),
        sa.Column("status", sa.String(length=32), nullable=False, server_default="open"),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
    )
    op.create_index(
        "ix_review_issues_campaign_recommendation",
        "review_issues",
        ["campaign_id", "recommendation_id"],
    )


def _create_plan_deltas() -> None:
    op.create_table(
        "plan_deltas",
        sa.Column("id", sa.String(length=36), primary_key=True),
        sa.Column(
            "campaign_id",
            sa.String(length=36),
            sa.ForeignKey("campaigns.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("base_revision", sa.Integer(), nullable=False),
        sa.Column("cycle", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("affected", _json_type(), nullable=False, server_default="[]"),
        sa.Column("reuse_refs", _json_type(), nullable=False, server_default="[]"),
        sa.Column("invalidated_refs", _json_type(), nullable=False, server_default="[]"),
        sa.Column("cost_bound", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("decision", sa.String(length=64), nullable=False, server_default="proposed"),
        sa.Column("plan_digest", sa.String(length=128), nullable=False, server_default=""),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
    )
    op.create_index(
        "ix_plan_deltas_campaign_base_revision",
        "plan_deltas",
        ["campaign_id", "base_revision"],
    )


_CREATE_FUNCTIONS = {
    "branch_dependencies": _create_branch_dependencies,
    "agent_delegations": _create_agent_delegations,
    "agent_deliveries": _create_agent_deliveries,
    "agent_waitpoints": _create_agent_waitpoints,
    "wait_members": _create_wait_members,
    "review_issues": _create_review_issues,
    "plan_deltas": _create_plan_deltas,
}


def _add_branch_extension_columns() -> None:
    """若 research_branches 存在，仅补齐缺失的扩展列。"""
    existing_columns = _existing_columns("research_branches")
    if existing_columns is None:
        return
    column_defs = {
        "controller": lambda: sa.Column("controller", sa.String(length=64), nullable=True),
        "paused": lambda: sa.Column(
            "paused", sa.Boolean(), nullable=False, server_default=sa.false()
        ),
        "required": lambda: sa.Column(
            "required", sa.Boolean(), nullable=False, server_default=sa.false()
        ),
        "input_digest": lambda: sa.Column("input_digest", sa.String(length=128), nullable=True),
        "route_state": lambda: sa.Column(
            "route_state", _json_type(), nullable=False, server_default="{}"
        ),
    }
    for column_name in BRANCH_EXTENSION_COLUMNS:
        if column_name in existing_columns:
            continue
        op.add_column("research_branches", column_defs[column_name]())


def _drop_branch_extension_columns() -> None:
    """若 research_branches 存在，删除存在的扩展列（SQLite/PG 均用 batch）。"""
    existing_columns = _existing_columns("research_branches")
    if existing_columns is None:
        return
    to_drop = [
        column_name
        for column_name in reversed(BRANCH_EXTENSION_COLUMNS)
        if column_name in existing_columns
    ]
    if not to_drop:
        return
    with op.batch_alter_table("research_branches") as batch_op:
        for column_name in to_drop:
            batch_op.drop_column(column_name)


def upgrade() -> None:
    existing = _existing_target_columns()
    mismatches = _column_mismatches(existing)
    if mismatches:
        raise RuntimeError(
            "迁移 20261220_02 拒绝执行：已存在同名表但列签名与迁移期望不一致："
            f"{_format_mismatches(mismatches)}。请人工确认这些表的来源后处理；"
            "本迁移不会跳过结构不匹配的表，也不会部分创建。"
        )

    for table_name in TABLE_NAMES:
        if table_name not in existing:
            _CREATE_FUNCTIONS[table_name]()

    _add_branch_extension_columns()


def downgrade() -> None:
    """先校验新表签名，再删 research_branches 扩展列，最后逆序删除新增表。"""
    existing = _existing_target_columns()
    mismatches = _column_mismatches(existing)
    if mismatches:
        raise RuntimeError(
            "迁移 20261220_02 拒绝回滚：已存在同名表但列签名与迁移期望不一致："
            f"{_format_mismatches(mismatches)}。未删除任何表或列，请人工确认来源。"
        )

    _drop_branch_extension_columns()

    for table_name in reversed(TABLE_NAMES):
        if table_name in existing:
            op.drop_table(table_name)
