"""Phase B 协作运行时数据层（设计 v2.0 §6.1）。

新增 7 张表：branch_dependencies / agent_delegations / agent_deliveries /
agent_waitpoints / wait_members / review_issues / plan_deltas；为
research_branches 追加扩展列 controller / paused / required / input_digest /
route_state；并维护 ``arch_v2_table_ownership`` 归属账本。

结构签名与归属：

* 基线迁移 ``20260624_01`` 通过 ``Base.metadata.create_all(checkfirst=True)`` 建表，
  ``app.models`` 已注册全部模型，因此基线可能提前建出本迁移的表/扩展列。
* **任何 DDL 前**先对全部已存在的目标表做完整结构签名校验：列（name / type /
  nullable / server_default / primary_key）、唯一约束（名称+列组合）、索引（名称+
  列+unique）、外键（本地列→目标表列+ondelete）；JSON 与 JSONB 归一为同一类型。
  任一不匹配抛 ``RuntimeError`` 且不执行任何 DDL。扩展列逐列校验 type/nullable/
  server_default，缺失才追加。
* ``upgrade``：预检 → 记录每个表/扩展列/账本表的归属（已存在且签名匹配记
  ``preexisting``，本迁移创建/加列记 ``migration``）→ 仅创建/补齐缺失项 → upsert
  本 revision 的账本行。
* ``downgrade``：预检 → 每个仍存在的对象必须有本 revision 账本记录，否则
  ``RuntimeError``（无法证明归属，拒绝删除）→ 仅删除归属为 ``migration`` 的对象
  （先扩展列，再逆序删表；``preexisting`` 保留交给 baseline 清理）→ 删除本 revision
  账本行（若账本表本身归属 ``migration`` 且已清空则一并 drop）。

JSONB：规则/清单类列使用 ``sa.JSON().with_variant(JSONB, "postgresql")``。

Revision ID: 20261220_02
Revises: 20261220_01
"""

from __future__ import annotations

import re
import uuid
from typing import Any

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

from app.common.time import utcnow
from app.models.campaigns import ResearchBranch
from app.models.collaboration import (
    AgentDelegation,
    AgentDelivery,
    AgentWaitpoint,
    ArchV2TableOwnership,
    BranchDependency,
    PlanDelta,
    ReviewIssue,
    WaitMember,
)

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

OWNERSHIP_TABLE = "arch_v2_table_ownership"
OWNERSHIP_OBJECT_TABLE = "table"
OWNERSHIP_OBJECT_COLUMN = "column"
OWNERSHIP_MIGRATION = "migration"
OWNERSHIP_PREEXISTING = "preexisting"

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
            "question_digest",
            "input_digest",
            "revision",
            "cycle",
            "branch_id",
            "control_epoch",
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
            "quorum",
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
            "recommendation_version",
            "evidence_snapshot_id",
            "candidate_ref",
            "kind",
            "blocking_scope",
            "reason",
            "filed_by",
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
            "gaps",
            "decision_impact",
            "stop_conditions",
            "alternative_method_refs",
            "authorization_ref",
            "created_at",
            "updated_at",
        }
    ),
}

OWNERSHIP_EXPECTED_COLUMNS: frozenset[str] = frozenset(
    {
        "id",
        "revision",
        "object_type",
        "object_name",
        "ownership",
        "created_at",
        "updated_at",
    }
)

MODEL_TABLES: dict[str, sa.Table] = {
    "branch_dependencies": BranchDependency.__table__,
    "agent_delegations": AgentDelegation.__table__,
    "agent_deliveries": AgentDelivery.__table__,
    "agent_waitpoints": AgentWaitpoint.__table__,
    "wait_members": WaitMember.__table__,
    "review_issues": ReviewIssue.__table__,
    "plan_deltas": PlanDelta.__table__,
}
OWNERSHIP_MODEL_TABLE: sa.Table = ArchV2TableOwnership.__table__


def _json_type() -> sa.types.TypeEngine:
    """PostgreSQL 用 ``JSONB``，SQLite / 达梦沿用通用 ``JSON``。"""
    return sa.JSON().with_variant(JSONB, "postgresql")


def _normalize_type(type_value: Any, dialect: sa.engine.Dialect) -> str:
    """按当前方言归一并比较类型：JSON / JSONB 视为同一族，时间/布尔/整数归一。"""
    if type_value is None:
        return ""
    if isinstance(type_value, str):
        raw = type_value
    else:
        try:
            raw = type_value.compile(dialect=dialect)
        except Exception:
            raw = str(type_value)
    raw = re.sub(r"\s+", " ", raw.upper().strip())
    raw = re.sub(r"\s*\(\s*", "(", raw)
    raw = re.sub(r"\s*\)", ")", raw)
    raw = re.sub(r"\s*,\s*", ",", raw)
    if raw.startswith("JSON"):
        return "JSON"
    if raw.startswith("CHARACTER VARYING"):
        raw = "VARCHAR" + raw[len("CHARACTER VARYING") :]
    if raw in {"TIMESTAMP WITHOUT TIME ZONE", "TIMESTAMP", "DATETIME"}:
        return "DATETIME"
    if raw in {"BOOL", "BOOLEAN"}:
        return "BOOLEAN"
    if raw in {"INT", "INTEGER", "INT4"}:
        return "INTEGER"
    return raw


def _normalize_server_default(value: Any, type_name: str) -> str | None:
    """归一列默认值：去除引号/外括号/PostgreSQL 类型 cast，布尔统一 true/false。"""
    if value is None:
        return None
    if isinstance(value, sa.sql.elements.True_):
        raw = "true"
    elif isinstance(value, sa.sql.elements.False_):
        raw = "false"
    elif hasattr(value, "text") and not isinstance(value, str):
        raw = str(value.text)
    else:
        raw = str(value)
    raw = raw.strip()
    while raw.startswith("(") and raw.endswith(")"):
        inner = raw[1:-1].strip()
        if not inner:
            break
        raw = inner
    raw = re.sub(r"::[A-Za-z0-9_ ]+$", "", raw).strip()
    if type_name == "BOOLEAN":
        token = raw.strip("'\"").lower()
        if token in {"0", "false", "f"}:
            return "false"
        if token in {"1", "true", "t"}:
            return "true"
        return token
    if len(raw) >= 2 and raw[0] == raw[-1] and raw[0] in {"'", '"'}:
        quote = raw[0]
        raw = raw[1:-1].replace(quote * 2, quote)
    return raw


def _expected_column_signature(column: sa.Column, dialect: sa.engine.Dialect) -> dict[str, Any]:
    type_name = _normalize_type(column.type, dialect)
    server_default = None
    if column.server_default is not None:
        server_default = _normalize_server_default(column.server_default.arg, type_name)
    return {
        "name": column.name,
        "type": type_name,
        "nullable": bool(column.nullable),
        "server_default": server_default,
        "primary_key": bool(column.primary_key),
    }


def _reflected_column_signature(
    column: dict[str, Any],
    dialect: sa.engine.Dialect,
) -> dict[str, Any]:
    type_name = _normalize_type(column.get("type"), dialect)
    return {
        "name": column["name"],
        "type": type_name,
        "nullable": bool(column.get("nullable", True)),
        "server_default": _normalize_server_default(column.get("default"), type_name),
        "primary_key": bool(column.get("primary_key")),
    }


def _expected_table_signature(table: sa.Table, dialect: sa.engine.Dialect) -> dict[str, Any]:
    columns = {
        column.name: _expected_column_signature(column, dialect)
        for column in table.columns
    }
    unique_constraints: set[tuple[str, tuple[str, ...]]] = set()
    for constraint in table.constraints:
        if isinstance(constraint, sa.UniqueConstraint):
            unique_constraints.add(
                (
                    constraint.name or "",
                    tuple(column.name for column in constraint.columns),
                )
            )
    indexes: set[tuple[str, tuple[str, ...], bool]] = set()
    for index in table.indexes:
        indexes.add(
            (
                index.name or "",
                tuple(column.name for column in index.columns),
                bool(index.unique),
            )
        )
    foreign_keys: set[tuple[tuple[str, ...], str, tuple[str, ...], str]] = set()
    for fk_constraint in table.foreign_key_constraints:
        local_columns = tuple(column.name for column in fk_constraint.columns)
        targets = [element.target_fullname.split(".", 1) for element in fk_constraint.elements]
        referred_table = targets[0][0] if len({target[0] for target in targets}) == 1 else ",".join(
            sorted({target[0] for target in targets})
        )
        referred_columns = tuple(target[1].split(".")[-1] for target in targets)
        foreign_keys.add(
            (
                local_columns,
                referred_table,
                referred_columns,
                (fk_constraint.ondelete or "").upper(),
            )
        )
    return {
        "columns": columns,
        "unique_constraints": unique_constraints,
        "indexes": indexes,
        "foreign_keys": foreign_keys,
    }


def _reflected_table_signature(
    inspector: sa.engine.reflection.Inspector,
    table_name: str,
    dialect: sa.engine.Dialect,
) -> dict[str, Any]:
    columns = {
        column["name"]: _reflected_column_signature(column, dialect)
        for column in inspector.get_columns(table_name)
    }
    unique_constraints: set[tuple[str, tuple[str, ...]]] = set()
    unique_names: set[str] = set()
    for constraint in inspector.get_unique_constraints(table_name):
        name = constraint.get("name") or ""
        unique_constraints.add((name, tuple(constraint.get("column_names") or ())))
        if name:
            unique_names.add(name)
    indexes: set[tuple[str, tuple[str, ...], bool]] = set()
    for index in inspector.get_indexes(table_name):
        name = index.get("name") or ""
        if not name or name.startswith("sqlite_autoindex_"):
            continue
        if index.get("duplicates_constraint") or name in unique_names:
            continue
        indexes.add(
            (
                name,
                tuple(index.get("column_names") or ()),
                bool(index.get("unique")),
            )
        )
    foreign_keys: set[tuple[tuple[str, ...], str, tuple[str, ...], str]] = set()
    for fk in inspector.get_foreign_keys(table_name):
        foreign_keys.add(
            (
                tuple(fk.get("constrained_columns") or ()),
                fk.get("referred_table") or "",
                tuple(fk.get("referred_columns") or ()),
                ((fk.get("options") or {}).get("ondelete") or "").upper(),
            )
        )
    return {
        "columns": columns,
        "unique_constraints": unique_constraints,
        "indexes": indexes,
        "foreign_keys": foreign_keys,
    }


def _diff_column_signatures(
    expected: dict[str, Any],
    actual: dict[str, Any],
    *,
    allowed_defaults: set[str | None] | None = None,
) -> list[str]:
    diffs: list[str] = []
    if expected["type"] != actual["type"]:
        diffs.append(f"类型不一致（期望 {expected['type']}，实际 {actual['type']}）")
    if expected["nullable"] != actual["nullable"]:
        diffs.append(f"nullable 不一致（期望 {expected['nullable']}，实际 {actual['nullable']}）")
    if allowed_defaults is None:
        if expected["server_default"] != actual["server_default"]:
            diffs.append(
                "server_default 不一致"
                f"（期望 {expected['server_default']!r}，实际 {actual['server_default']!r}）"
            )
    elif actual["server_default"] not in allowed_defaults:
        diffs.append(
            "server_default 不一致"
            f"（期望之一 {sorted(map(str, allowed_defaults))}，实际 {actual['server_default']!r}）"
        )
    if expected["primary_key"] != actual["primary_key"]:
        diffs.append(
            f"主键标记不一致（期望 {expected['primary_key']}，实际 {actual['primary_key']}）"
        )
    return diffs


def _diff_table_signatures(
    expected: dict[str, Any],
    actual: dict[str, Any],
) -> list[str]:
    diffs: list[str] = []
    expected_columns = expected["columns"]
    actual_columns = actual["columns"]
    for name in sorted(set(expected_columns) - set(actual_columns)):
        diffs.append(f"缺少列 {name}")
    for name in sorted(set(actual_columns) - set(expected_columns)):
        diffs.append(f"多出列 {name}")
    for name in sorted(set(expected_columns) & set(actual_columns)):
        column_diffs = _diff_column_signatures(
            expected_columns[name],
            actual_columns[name],
        )
        for detail in column_diffs:
            diffs.append(f"列 {name} {detail}")
    for key, label in (
        ("unique_constraints", "唯一约束"),
        ("indexes", "索引"),
        ("foreign_keys", "外键"),
    ):
        missing = expected[key] - actual[key]
        unexpected = actual[key] - expected[key]
        for item in sorted(missing, key=repr):
            diffs.append(f"缺少{label} {item}")
        for item in sorted(unexpected, key=repr):
            diffs.append(f"多出{label} {item}")
    return diffs


def _validate_existing_structure(
    inspector: sa.engine.reflection.Inspector,
    existing_tables: set[str],
    dialect: sa.engine.Dialect,
    *,
    action: str,
) -> None:
    """任何 DDL 前的全量结构预检；任一不匹配立即抛错。"""
    problems: list[str] = []
    for table_name in TABLE_NAMES:
        if table_name not in existing_tables:
            continue
        expected = _expected_table_signature(MODEL_TABLES[table_name], dialect)
        actual = _reflected_table_signature(inspector, table_name, dialect)
        diffs = _diff_table_signatures(expected, actual)
        if diffs:
            problems.append(f"{table_name}: " + "；".join(diffs))

    if OWNERSHIP_TABLE in existing_tables:
        expected = _expected_table_signature(OWNERSHIP_MODEL_TABLE, dialect)
        actual = _reflected_table_signature(inspector, OWNERSHIP_TABLE, dialect)
        diffs = _diff_table_signatures(expected, actual)
        if diffs:
            problems.append(f"{OWNERSHIP_TABLE}: " + "；".join(diffs))

    if "research_branches" in existing_tables:
        actual_columns = {
            column["name"]: column for column in inspector.get_columns("research_branches")
        }
        for column_name in BRANCH_EXTENSION_COLUMNS:
            if column_name not in actual_columns:
                continue
            expected_column = _expected_column_signature(
                ResearchBranch.__table__.columns[column_name],
                dialect,
            )
            actual_column = _reflected_column_signature(
                actual_columns[column_name],
                dialect,
            )
            # route_state 在 baseline create_all 路径无 DDL 默认（ORM 侧 default=dict），
            # 在迁移补列路径为已有行写入 server_default "{}"，两种形态均视为合规。
            allowed_defaults = (
                {None, "{}"} if column_name == "route_state" else None
            )
            diffs = _diff_column_signatures(
                expected_column,
                actual_column,
                allowed_defaults=allowed_defaults,
            )
            if diffs:
                problems.append(
                    f"research_branches.{column_name}: " + "；".join(diffs)
                )

    if problems:
        raise RuntimeError(
            f"迁移 20261220_02 拒绝{action}：已存在对象结构签名与迁移期望不一致："
            + " || ".join(problems)
            + "。未执行任何建表/加列/删表/删列。"
        )


def _existing_target_columns() -> dict[str, set[str]]:
    """返回已存在的 7 张目标表及其实际列集合（测试/诊断用）。"""
    inspector = sa.inspect(op.get_bind())
    existing_tables = set(inspector.get_table_names())
    return {
        table_name: {column["name"] for column in inspector.get_columns(table_name)}
        for table_name in TABLE_NAMES
        if table_name in existing_tables
    }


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
        sa.Column("question_digest", sa.String(length=128), nullable=False),
        sa.Column("input_digest", sa.String(length=128), nullable=False),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("cycle", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("branch_id", sa.String(length=64), nullable=False),
        sa.Column("control_epoch", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("source_turn", sa.String(length=64), nullable=False),
        sa.Column("target_thread", sa.String(length=64), nullable=True),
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
        sa.Column("quorum", sa.Integer(), nullable=True),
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
        sa.Column("recommendation_version", sa.Integer(), nullable=False),
        sa.Column("evidence_snapshot_id", sa.String(length=128), nullable=False),
        sa.Column("candidate_ref", sa.String(length=128), nullable=False),
        sa.Column("kind", sa.String(length=64), nullable=False),
        sa.Column("blocking_scope", sa.String(length=64), nullable=False),
        sa.Column("reason", sa.Text(), nullable=True),
        sa.Column("filed_by", sa.String(length=64), nullable=True),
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
        sa.Column("gaps", _json_type(), nullable=False, server_default="[]"),
        sa.Column("decision_impact", sa.Text(), nullable=True),
        sa.Column("stop_conditions", _json_type(), nullable=False, server_default="[]"),
        sa.Column(
            "alternative_method_refs",
            _json_type(),
            nullable=False,
            server_default="[]",
        ),
        sa.Column("authorization_ref", sa.String(length=255), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
    )
    op.create_index(
        "ix_plan_deltas_campaign_base_revision",
        "plan_deltas",
        ["campaign_id", "base_revision"],
    )


def _create_ownership_table() -> None:
    op.create_table(
        OWNERSHIP_TABLE,
        sa.Column("id", sa.String(length=36), primary_key=True),
        sa.Column("revision", sa.String(length=32), nullable=False),
        sa.Column("object_type", sa.String(length=16), nullable=False),
        sa.Column("object_name", sa.String(length=255), nullable=False),
        sa.Column("ownership", sa.String(length=16), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.UniqueConstraint(
            "revision",
            "object_type",
            "object_name",
            name="uq_arch_v2_table_ownership_revision_object",
        ),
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


def _extension_column_definitions() -> dict[str, sa.Column]:
    return {
        "controller": sa.Column("controller", sa.String(length=64), nullable=True),
        "paused": sa.Column(
            "paused", sa.Boolean(), nullable=False, server_default=sa.false()
        ),
        "required": sa.Column(
            "required", sa.Boolean(), nullable=False, server_default=sa.false()
        ),
        "input_digest": sa.Column("input_digest", sa.String(length=128), nullable=True),
        "route_state": sa.Column(
            "route_state", _json_type(), nullable=False, server_default="{}"
        ),
    }


def _replace_ownership_rows(
    bind: sa.engine.Connection,
    records: list[tuple[str, str, str]],
) -> None:
    """先删除本 revision 旧账本行，再写入本轮归属记录。"""
    bind.execute(
        sa.text(f"DELETE FROM {OWNERSHIP_TABLE} WHERE revision = :revision"),
        {"revision": revision},
    )
    now = utcnow()
    rows = [
        {
            "id": str(uuid.uuid4()),
            "revision": revision,
            "object_type": object_type,
            "object_name": object_name,
            "ownership": ownership,
            "created_at": now,
            "updated_at": now,
        }
        for object_type, object_name, ownership in records
    ]
    if rows:
        bind.execute(
            sa.text(
                f"INSERT INTO {OWNERSHIP_TABLE} "
                "(id, revision, object_type, object_name, ownership, created_at, updated_at) "
                "VALUES (:id, :revision, :object_type, :object_name, :ownership, "
                ":created_at, :updated_at)"
            ),
            rows,
        )


def _read_ownership_rows(bind: sa.engine.Connection) -> dict[tuple[str, str], str]:
    result = bind.execute(
        sa.text(
            f"SELECT object_type, object_name, ownership FROM {OWNERSHIP_TABLE} "
            "WHERE revision = :revision"
        ),
        {"revision": revision},
    )
    return {(row[0], row[1]): row[2] for row in result}


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    dialect = bind.dialect
    existing_tables = set(inspector.get_table_names())
    _validate_existing_structure(
        inspector,
        existing_tables,
        dialect,
        action="执行",
    )

    ownership_table_exists = OWNERSHIP_TABLE in existing_tables
    branch_columns: set[str] = set()
    if "research_branches" in existing_tables:
        branch_columns = {
            column["name"] for column in inspector.get_columns("research_branches")
        }

    ownership_records: list[tuple[str, str, str]] = []
    for table_name in TABLE_NAMES:
        ownership_records.append(
            (
                OWNERSHIP_OBJECT_TABLE,
                table_name,
                OWNERSHIP_PREEXISTING if table_name in existing_tables else OWNERSHIP_MIGRATION,
            )
        )
    if "research_branches" in existing_tables:
        for column_name in BRANCH_EXTENSION_COLUMNS:
            ownership_records.append(
                (
                    OWNERSHIP_OBJECT_COLUMN,
                    f"research_branches.{column_name}",
                    OWNERSHIP_PREEXISTING
                    if column_name in branch_columns
                    else OWNERSHIP_MIGRATION,
                )
            )
    ownership_records.append(
        (
            OWNERSHIP_OBJECT_TABLE,
            OWNERSHIP_TABLE,
            OWNERSHIP_PREEXISTING if ownership_table_exists else OWNERSHIP_MIGRATION,
        )
    )

    if not ownership_table_exists:
        _create_ownership_table()

    for table_name in TABLE_NAMES:
        if table_name not in existing_tables:
            _CREATE_FUNCTIONS[table_name]()

    if "research_branches" in existing_tables:
        definitions = _extension_column_definitions()
        for column_name in BRANCH_EXTENSION_COLUMNS:
            if column_name not in branch_columns:
                op.add_column("research_branches", definitions[column_name])

    _replace_ownership_rows(bind, ownership_records)


def downgrade() -> None:
    """预检签名与账本归属后，仅删除归属 migration 的对象，最后清理账本行。"""
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    dialect = bind.dialect
    existing_tables = set(inspector.get_table_names())
    _validate_existing_structure(
        inspector,
        existing_tables,
        dialect,
        action="回滚",
    )

    ownership_table_exists = OWNERSHIP_TABLE in existing_tables
    ledger = _read_ownership_rows(bind) if ownership_table_exists else {}

    branch_columns: set[str] = set()
    if "research_branches" in existing_tables:
        branch_columns = {
            column["name"] for column in inspector.get_columns("research_branches")
        }

    existing_objects: list[tuple[str, str]] = [
        (OWNERSHIP_OBJECT_TABLE, table_name)
        for table_name in TABLE_NAMES
        if table_name in existing_tables
    ]
    for column_name in BRANCH_EXTENSION_COLUMNS:
        if column_name in branch_columns:
            existing_objects.append(
                (OWNERSHIP_OBJECT_COLUMN, f"research_branches.{column_name}")
            )
    if ownership_table_exists:
        existing_objects.append((OWNERSHIP_OBJECT_TABLE, OWNERSHIP_TABLE))

    missing_records = [
        f"{object_type}:{object_name}"
        for object_type, object_name in existing_objects
        if (object_type, object_name) not in ledger
    ]
    invalid_records = [
        f"{object_type}:{object_name}={ledger[(object_type, object_name)]}"
        for object_type, object_name in existing_objects
        if (object_type, object_name) in ledger
        and ledger[(object_type, object_name)]
        not in {OWNERSHIP_MIGRATION, OWNERSHIP_PREEXISTING}
    ]
    if missing_records or invalid_records:
        raise RuntimeError(
            "迁移 20261220_02 拒绝回滚：缺少或无法识别归属账本记录，无法证明对象归属："
            + "；".join(missing_records + invalid_records)
            + "。未删除任何表或列。"
        )

    ownership_table_ownership = (
        ledger.get((OWNERSHIP_OBJECT_TABLE, OWNERSHIP_TABLE))
        if ownership_table_exists
        else None
    )

    extension_to_drop = [
        column_name
        for column_name in reversed(BRANCH_EXTENSION_COLUMNS)
        if column_name in branch_columns
        and ledger.get((OWNERSHIP_OBJECT_COLUMN, f"research_branches.{column_name}"))
        == OWNERSHIP_MIGRATION
    ]
    if extension_to_drop:
        with op.batch_alter_table("research_branches") as batch_op:
            for column_name in extension_to_drop:
                batch_op.drop_column(column_name)

    for table_name in reversed(TABLE_NAMES):
        if (
            table_name in existing_tables
            and ledger.get((OWNERSHIP_OBJECT_TABLE, table_name)) == OWNERSHIP_MIGRATION
        ):
            op.drop_table(table_name)

    if ownership_table_exists:
        bind.execute(
            sa.text(f"DELETE FROM {OWNERSHIP_TABLE} WHERE revision = :revision"),
            {"revision": revision},
        )
        if ownership_table_ownership == OWNERSHIP_MIGRATION:
            remaining = bind.execute(
                sa.text(f"SELECT COUNT(*) FROM {OWNERSHIP_TABLE}")
            ).scalar_one()
            if int(remaining) == 0:
                op.drop_table(OWNERSHIP_TABLE)
