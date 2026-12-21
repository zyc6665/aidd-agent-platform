"""Phase B 协作运行时数据层（设计 v2.0 §6.1）。

新增 7 张表：branch_dependencies / agent_delegations / agent_deliveries /
agent_waitpoints / wait_members / review_issues / plan_deltas；为
research_branches 追加扩展列 controller / paused / required / input_digest /
route_state；并维护 ``arch_v2_table_ownership`` 归属账本。

结构签名与归属（任何 DDL 前预检）：

* 期望结构（列/主键/唯一约束/索引/FK/扩展列）在本迁移内以固定版本参考元数据
  定义，**不读取实时 ORM/Base.metadata**；类型按当前 bind 方言取 ``dialect_impl``
  后编译归一（PG 期望 JSONB、SQLite 期望 JSON，不跨方言混同）；
* 主键通过 ``inspector.get_pk_constraint(table)["constrained_columns"]`` 有序比较；
* 唯一约束（名称+列组合）、索引（名称+有序列+unique+无额外谓词/表达式/选项）、
  外键（本地列→目标表列+ondelete）；research_branches 扩展列逐列校验。

归属来源由账本凭据决定（不靠表名覆盖/footprint）；baseline 归属行由修正迁移
``20261220_01a_baseline_ownership.py`` 在 A 之后、本迁移之前登记：

* 目标表已存在：仅当存在 baseline 账本行（revision 20260624_01,
  ownership=baseline，该表）或本 revision 已有合法归属记录时接纳；否则视为
  外部预建，RuntimeError 且不做任何 DDL；
* 扩展列已存在：必须存在该列的 baseline 账本行（object_type=column，
  object_name=research_branches.<col>）或本 revision 已有该列合法归属记录，
  不再用 research_branches 表级行替代列凭据；缺失则 add_column 并记 migration；
* 目标表缺失：create_table 并记 migration；重跑 upgrade 校验并沿用既有本 revision
  归属，只对无记录对象补记；
* downgrade：目标表/扩展列必须都有本 revision 归属记录否则拒绝；目标表按子→父
  逆序全部删除并同步删除其 baseline 归属行（保留 research_branches baseline 行
  作为降级后重升级凭据，扩展列仅删 migration、保留 baseline）；最后删本 revision
  账本行，账本表若归属 migration 且已空则 drop。

Revision ID: 20261220_02
Revises: 20261220_01a
"""

from __future__ import annotations

import re
import uuid
from typing import Any

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

from app.common.time import utcnow

revision = "20261220_02"
down_revision = "20261220_01a"
BASELINE_REVISION = "20260624_01"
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
OWNERSHIP_BASELINE = "baseline"
OWNERSHIP_MIGRATION = "migration"
OWNERSHIP_LEGACY_PREEXISTING = "preexisting"
#: 兼容旧名称：新账本统一使用 baseline。
OWNERSHIP_PREEXISTING = OWNERSHIP_BASELINE
OWNERSHIP_VALUES: frozenset[str] = frozenset(
    {OWNERSHIP_BASELINE, OWNERSHIP_MIGRATION}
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

def _json_type() -> sa.types.TypeEngine:
    """PostgreSQL 用 ``JSONB``，SQLite / 达梦沿用通用 ``JSON``。"""
    return sa.JSON().with_variant(JSONB, "postgresql")


def _build_reference_metadata() -> sa.MetaData:
    """固定版本的期望结构常量（不读取实时 ORM 模型/metadata）。"""
    metadata = sa.MetaData()

    # 占位父表用于解析外键目标（只用于构造期望签名，不参与校验）。
    sa.Table(
        "campaigns",
        metadata,
        sa.Column("id", sa.String(length=36), primary_key=True),
    )
    sa.Table(
        "research_branches",
        metadata,
        sa.Column("id", sa.String(length=36), primary_key=True),
        sa.Column("controller", sa.String(length=64), nullable=True),
        sa.Column(
            "paused", sa.Boolean(), nullable=False, server_default=sa.false()
        ),
        sa.Column(
            "required", sa.Boolean(), nullable=False, server_default=sa.false()
        ),
        sa.Column("input_digest", sa.String(length=128), nullable=True),
        sa.Column("route_state", _json_type(), nullable=False),
    )

    sa.Table(
        "branch_dependencies",
        metadata,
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
        sa.Index(
            "ix_branch_dependencies_campaign_child",
            "campaign_id",
            "child_branch_id",
        ),
    )

    sa.Table(
        "agent_delegations",
        metadata,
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
        sa.Index("ix_agent_delegations_campaign_state", "campaign_id", "state"),
    )

    sa.Table(
        "agent_deliveries",
        metadata,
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
        sa.Index("ix_agent_deliveries_digest", "digest"),
    )

    sa.Table(
        "agent_waitpoints",
        metadata,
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
        sa.Index("ix_agent_waitpoints_campaign_state", "campaign_id", "state"),
    )

    sa.Table(
        "wait_members",
        metadata,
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

    sa.Table(
        "review_issues",
        metadata,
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
        sa.Index(
            "ix_review_issues_campaign_recommendation",
            "campaign_id",
            "recommendation_id",
        ),
    )

    sa.Table(
        "plan_deltas",
        metadata,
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
        sa.Index(
            "ix_plan_deltas_campaign_base_revision",
            "campaign_id",
            "base_revision",
        ),
    )

    sa.Table(
        OWNERSHIP_TABLE,
        metadata,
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
    return metadata


REFERENCE_METADATA = _build_reference_metadata()
MODEL_TABLES: dict[str, sa.Table] = {
    "branch_dependencies": REFERENCE_METADATA.tables["branch_dependencies"],
    "agent_delegations": REFERENCE_METADATA.tables["agent_delegations"],
    "agent_deliveries": REFERENCE_METADATA.tables["agent_deliveries"],
    "agent_waitpoints": REFERENCE_METADATA.tables["agent_waitpoints"],
    "wait_members": REFERENCE_METADATA.tables["wait_members"],
    "review_issues": REFERENCE_METADATA.tables["review_issues"],
    "plan_deltas": REFERENCE_METADATA.tables["plan_deltas"],
}
OWNERSHIP_MODEL_TABLE: sa.Table = REFERENCE_METADATA.tables[OWNERSHIP_TABLE]
EXTENSION_REFERENCE_COLUMNS: dict[str, sa.Column] = {
    column_name: REFERENCE_METADATA.tables["research_branches"].columns[column_name]
    for column_name in BRANCH_EXTENSION_COLUMNS
}


def _normalize_ownership(value: str) -> str:
    """把历史 ``preexisting`` 别名归一为 ``baseline``，其余原样返回。"""
    if value == OWNERSHIP_LEGACY_PREEXISTING:
        return OWNERSHIP_BASELINE
    return value


def _validate_ledger_values(ledger: dict[tuple[str, str], str]) -> None:
    invalid = [
        f"{object_type}:{object_name}={value}"
        for (object_type, object_name), value in ledger.items()
        if _normalize_ownership(value) not in OWNERSHIP_VALUES
    ]
    if invalid:
        raise RuntimeError(
            "迁移 20261220_02 拒绝执行：归属账本含非法归属值：" + "；".join(invalid)
        )


def _expected_column_type(column: sa.Column, dialect: sa.engine.Dialect) -> str:
    """按当前 bind 方言取模型列的 ``dialect_impl`` 再归一类型文本。

    注意 asyncpg 方言会把 ``Text`` 的 ``dialect_impl`` 编译成无长度 ``VARCHAR``；
    ``_normalize_type`` 将无长度 VARCHAR/CHARACTER VARYING/TEXT/CLOB 统一归一为
    ``TEXT``，从而与 PostgreSQL 反射得到的 ``TEXT`` 匹配。
    """
    column_type = column.type
    try:
        impl_type = column_type.dialect_impl(dialect)
    except Exception:
        impl_type = column_type
    return _normalize_type(impl_type, dialect)


def _normalize_type(type_value: Any, dialect: sa.engine.Dialect) -> str:
    """编译并归一类型文本；JSON 与 JSONB 在各方言内分别比较，不跨方言混同。"""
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
    if raw.startswith("CHARACTER VARYING"):
        raw = "VARCHAR" + raw[len("CHARACTER VARYING") :]
    # 无长度的 VARCHAR / TEXT / CLOB 在 PG 中语义等价；带长度 VARCHAR(n) 保留。
    if raw in {"VARCHAR", "TEXT", "CLOB"}:
        return "TEXT"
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
    type_name = _expected_column_type(column, dialect)
    server_default = None
    if column.server_default is not None:
        server_default = _normalize_server_default(column.server_default.arg, type_name)
    return {
        "name": column.name,
        "type": type_name,
        "nullable": bool(column.nullable),
        "server_default": server_default,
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
    }


def _has_index_predicate(
    inspector: Any,
    table_name: str,
    index_name: str,
    dialect: sa.engine.Dialect,
) -> bool:
    """检查 SQLite sqlite_master.sql 或 PG pg_indexes.indexdef 是否含 WHERE。"""
    if not index_name:
        return False
    dialect_name = (getattr(dialect, "name", "") or "").lower()
    bind = getattr(inspector, "bind", None)
    if bind is None:
        return False
    try:
        if dialect_name == "sqlite":
            row = bind.execute(
                sa.text(
                    "SELECT sql FROM sqlite_master "
                    "WHERE type='index' AND tbl_name=:table_name AND name=:index_name"
                ),
                {"table_name": table_name, "index_name": index_name},
            ).fetchone()
            sql = row[0] if row else None
        elif dialect_name == "postgresql":
            row = bind.execute(
                sa.text(
                    "SELECT indexdef FROM pg_indexes "
                    "WHERE schemaname = current_schema() AND indexname=:index_name"
                ),
                {"index_name": index_name},
            ).fetchone()
            sql = row[0] if row else None
        else:
            return False
    except Exception:
        return False
    return bool(sql and re.search(r"\bWHERE\b", str(sql), re.IGNORECASE))


def _index_extra_details(
    inspector: Any,
    table_name: str,
    index: dict[str, Any],
    dialect: sa.engine.Dialect,
) -> tuple[str, ...]:
    """收集索引的额外谓词/表达式/选项；非空即视为与模型普通索引不匹配。"""
    details: list[str] = []
    index_name = index.get("name") or ""
    if index.get("expressions"):
        details.append("expression")
    columns = tuple(index.get("column_names") or ())
    if not columns or any(column is None for column in columns):
        details.append("expression")
    dialect_options = index.get("dialect_options") or {}
    for key, value in dialect_options.items():
        if value not in (None, {}, [], ()):
            details.append(f"dialect_options:{key}")
    standard_keys = {
        "name",
        "column_names",
        "unique",
        "dialect_options",
        "duplicates_constraint",
    }
    for key, value in index.items():
        if key in standard_keys:
            continue
        if value not in (None, False, {}, [], ()):
            details.append(f"option:{key}")
    if _has_index_predicate(inspector, table_name, index_name, dialect):
        details.append("partial")
    return tuple(sorted(set(details)))


def _expected_table_signature(table: sa.Table, dialect: sa.engine.Dialect) -> dict[str, Any]:
    columns = {
        column.name: _expected_column_signature(column, dialect)
        for column in table.columns
    }
    primary_key = tuple(column.name for column in table.primary_key.columns)
    unique_constraints: set[tuple[str, tuple[str, ...]]] = set()
    for constraint in table.constraints:
        if isinstance(constraint, sa.UniqueConstraint):
            unique_constraints.add(
                (
                    constraint.name or "",
                    tuple(column.name for column in constraint.columns),
                )
            )
    indexes: set[tuple[str, tuple[str, ...], bool, tuple[str, ...]]] = set()
    for index in table.indexes:
        indexes.add(
            (
                index.name or "",
                tuple(column.name for column in index.columns),
                bool(index.unique),
                (),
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
        "primary_key": primary_key,
        "unique_constraints": unique_constraints,
        "indexes": indexes,
        "foreign_keys": foreign_keys,
    }


def _reflected_table_signature(
    inspector: Any,
    table_name: str,
    dialect: sa.engine.Dialect,
) -> dict[str, Any]:
    columns = {
        column["name"]: _reflected_column_signature(column, dialect)
        for column in inspector.get_columns(table_name)
    }
    pk_getter = getattr(inspector, "get_pk_constraint", None)
    pk_info = pk_getter(table_name) if pk_getter is not None else {}
    primary_key = tuple((pk_info or {}).get("constrained_columns") or ())
    unique_constraints: set[tuple[str, tuple[str, ...]]] = set()
    unique_names: set[str] = set()
    for constraint in inspector.get_unique_constraints(table_name):
        name = constraint.get("name") or ""
        unique_constraints.add((name, tuple(constraint.get("column_names") or ())))
        if name:
            unique_names.add(name)
    indexes: set[tuple[str, tuple[str, ...], bool, tuple[str, ...]]] = set()
    for index in inspector.get_indexes(table_name):
        name = index.get("name") or ""
        if not name or name.startswith("sqlite_autoindex_"):
            continue
        if index.get("duplicates_constraint") or name in unique_names:
            continue
        columns_tuple = tuple(index.get("column_names") or ())
        details = _index_extra_details(inspector, table_name, index, dialect)
        indexes.add((name, columns_tuple, bool(index.get("unique")), details))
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
        "primary_key": primary_key,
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
    if expected["primary_key"] != actual["primary_key"]:
        diffs.append(
            f"主键不一致（期望 {expected['primary_key']}，实际 {actual['primary_key']}）"
        )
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
    inspector: Any,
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
                EXTENSION_REFERENCE_COLUMNS[column_name],
                dialect,
            )
            actual_column = _reflected_column_signature(
                actual_columns[column_name],
                dialect,
            )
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


def _insert_missing_ownership_rows(
    bind: sa.engine.Connection,
    records: list[tuple[str, str, str]],
) -> None:
    """仅向本 revision 账本补记无记录对象；已有记录校验并原样沿用。"""
    existing = _read_ownership_rows(bind)
    _validate_ledger_values(existing)
    now = utcnow()
    rows = []
    for object_type, object_name, ownership in records:
        key = (object_type, object_name)
        if key in existing:
            continue
        rows.append(
            {
                "id": str(uuid.uuid4()),
                "revision": revision,
                "object_type": object_type,
                "object_name": object_name,
                "ownership": ownership,
                "created_at": now,
                "updated_at": now,
            }
        )
    if not rows:
        return
    bind.execute(
        sa.text(
            f"INSERT INTO {OWNERSHIP_TABLE} "
            "(id, revision, object_type, object_name, ownership, created_at, updated_at) "
            "VALUES (:id, :revision, :object_type, :object_name, :ownership, "
            ":created_at, :updated_at)"
        ),
        rows,
    )


def _read_ownership_rows(
    bind: sa.engine.Connection,
    target_revision: str | None = None,
) -> dict[tuple[str, str], str]:
    query_revision = target_revision if target_revision is not None else revision
    result = bind.execute(
        sa.text(
            f"SELECT object_type, object_name, ownership FROM {OWNERSHIP_TABLE} "
            "WHERE revision = :revision"
        ),
        {"revision": query_revision},
    )
    return {(row[0], row[1]): row[2] for row in result}


def _delete_ownership_rows(bind: sa.engine.Connection) -> None:
    bind.execute(
        sa.text(f"DELETE FROM {OWNERSHIP_TABLE} WHERE revision = :revision"),
        {"revision": revision},
    )


def _delete_baseline_table_ownership_rows(
    bind: sa.engine.Connection,
    table_names: list[str],
) -> None:
    """删除已 drop 目标表的 baseline 表行与全部列行（保留 research_branches）。"""
    if not table_names:
        return
    dropped_tables = set(table_names)
    baseline_rows = _read_ownership_rows(bind, BASELINE_REVISION)
    deletions = []
    for object_type, object_name in baseline_rows:
        if object_type == OWNERSHIP_OBJECT_TABLE and object_name in dropped_tables:
            deletions.append((object_type, object_name))
        elif object_type == OWNERSHIP_OBJECT_COLUMN and any(
            object_name.startswith(f"{table_name}.")
            for table_name in dropped_tables
        ):
            deletions.append((object_type, object_name))
    if not deletions:
        return
    bind.execute(
        sa.text(
            f"DELETE FROM {OWNERSHIP_TABLE} "
            "WHERE revision = :baseline_revision "
            "AND object_type = :object_type AND object_name = :object_name"
        ),
        [
            {
                "baseline_revision": BASELINE_REVISION,
                "object_type": object_type,
                "object_name": object_name,
            }
            for object_type, object_name in deletions
        ],
    )

def _baseline_owned(baseline_rows: dict[tuple[str, str], str], object_type: str, object_name: str) -> bool:
    value = baseline_rows.get((object_type, object_name))
    return value is not None and _normalize_ownership(value) == OWNERSHIP_BASELINE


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
    if "research_branches" not in existing_tables:
        raise RuntimeError(
            "迁移 20261220_02 拒绝执行：缺少研究分支基础表 research_branches。"
            "未执行任何 DDL。"
        )

    ownership_table_exists = OWNERSHIP_TABLE in existing_tables
    branch_columns = {
        column["name"] for column in inspector.get_columns("research_branches")
    }
    existing_ledger_raw = (
        _read_ownership_rows(bind) if ownership_table_exists else {}
    )
    _validate_ledger_values(existing_ledger_raw)
    existing_ledger = {
        key: _normalize_ownership(value)
        for key, value in existing_ledger_raw.items()
    }
    baseline_rows = (
        _read_ownership_rows(bind, BASELINE_REVISION)
        if ownership_table_exists
        else {}
    )
    # 任何 DDL 前完成归属凭据校验（拒绝来源不明/外部预建）
    unowned_targets = [
        table_name
        for table_name in TABLE_NAMES
        if table_name in existing_tables
        and (OWNERSHIP_OBJECT_TABLE, table_name) not in existing_ledger
        and not _baseline_owned(baseline_rows, OWNERSHIP_OBJECT_TABLE, table_name)
    ]
    unowned_extensions = [
        column_name
        for column_name in BRANCH_EXTENSION_COLUMNS
        if column_name in branch_columns
        and (
            OWNERSHIP_OBJECT_COLUMN,
            f"research_branches.{column_name}",
        )
        not in existing_ledger
        and not _baseline_owned(
            baseline_rows,
            OWNERSHIP_OBJECT_COLUMN,
            f"research_branches.{column_name}",
        )
    ]
    if unowned_targets or unowned_extensions:
        raise RuntimeError(
            "迁移 20261220_02 拒绝执行：已存在目标对象但无 baseline 或本 revision "
            "归属凭据（视为外部预建）："
            f"tables={unowned_targets}, columns={unowned_extensions}。"
            "未执行任何 DDL。"
        )

    ownership_table_ownership: str
    if ownership_table_exists:
        ownership_key = (OWNERSHIP_OBJECT_TABLE, OWNERSHIP_TABLE)
        if ownership_key in existing_ledger:
            ownership_table_ownership = existing_ledger[ownership_key]
        elif _baseline_owned(
            baseline_rows, OWNERSHIP_OBJECT_TABLE, OWNERSHIP_TABLE
        ):
            ownership_table_ownership = OWNERSHIP_BASELINE
        else:
            raise RuntimeError(
                "迁移 20261220_02 拒绝执行：归属账本表已存在但无 baseline 或本 revision "
                "归属凭据（视为外部预建）。未执行任何 DDL。"
            )
    else:
        ownership_table_ownership = OWNERSHIP_MIGRATION

    proposed: list[tuple[str, str, str]] = []
    for table_name in TABLE_NAMES:
        key = (OWNERSHIP_OBJECT_TABLE, table_name)
        if key in existing_ledger:
            continue
        if table_name in existing_tables:
            proposed.append(
                (OWNERSHIP_OBJECT_TABLE, table_name, OWNERSHIP_BASELINE)
            )
        else:
            proposed.append(
                (OWNERSHIP_OBJECT_TABLE, table_name, OWNERSHIP_MIGRATION)
            )
    for column_name in BRANCH_EXTENSION_COLUMNS:
        key = (
            OWNERSHIP_OBJECT_COLUMN,
            f"research_branches.{column_name}",
        )
        if key in existing_ledger:
            continue
        if column_name in branch_columns:
            proposed.append(
                (
                    OWNERSHIP_OBJECT_COLUMN,
                    f"research_branches.{column_name}",
                    OWNERSHIP_BASELINE,
                )
            )
        else:
            proposed.append(
                (
                    OWNERSHIP_OBJECT_COLUMN,
                    f"research_branches.{column_name}",
                    OWNERSHIP_MIGRATION,
                )
            )
    ownership_key = (OWNERSHIP_OBJECT_TABLE, OWNERSHIP_TABLE)
    if ownership_key not in existing_ledger:
        proposed.append(
            (
                OWNERSHIP_OBJECT_TABLE,
                OWNERSHIP_TABLE,
                ownership_table_ownership,
            )
        )

    if not ownership_table_exists:
        _create_ownership_table()
    for table_name in TABLE_NAMES:
        if table_name not in existing_tables:
            _CREATE_FUNCTIONS[table_name]()
    definitions = _extension_column_definitions()
    for column_name in BRANCH_EXTENSION_COLUMNS:
        if column_name not in branch_columns:
            op.add_column("research_branches", definitions[column_name])

    _insert_missing_ownership_rows(bind, proposed)


def downgrade() -> None:
    """预检签名/账本后先删子表并清理归属对象，最后清理账本行。"""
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
    raw_ledger = _read_ownership_rows(bind) if ownership_table_exists else {}
    _validate_ledger_values(raw_ledger)
    ledger = {
        key: _normalize_ownership(value) for key, value in raw_ledger.items()
    }

    branch_columns = {
        column["name"] for column in inspector.get_columns("research_branches")
    }
    existing_targets = [
        table_name for table_name in TABLE_NAMES if table_name in existing_tables
    ]
    existing_extensions = [
        column_name
        for column_name in BRANCH_EXTENSION_COLUMNS
        if column_name in branch_columns
    ]

    missing_records = [
        f"{OWNERSHIP_OBJECT_TABLE}:{table_name}"
        for table_name in existing_targets
        if (OWNERSHIP_OBJECT_TABLE, table_name) not in ledger
    ] + [
        f"{OWNERSHIP_OBJECT_COLUMN}:research_branches.{column_name}"
        for column_name in existing_extensions
        if (
            OWNERSHIP_OBJECT_COLUMN,
            f"research_branches.{column_name}",
        )
        not in ledger
    ]
    if missing_records:
        raise RuntimeError(
            "迁移 20261220_02 拒绝回滚：缺少归属账本记录，无法证明对象归属："
            + "；".join(missing_records)
            + "。未删除任何表或列。"
        )

    baseline_rows = (
        _read_ownership_rows(bind, BASELINE_REVISION)
        if ownership_table_exists
        else {}
    )
    ownership_table_ownership = ledger.get(
        (OWNERSHIP_OBJECT_TABLE, OWNERSHIP_TABLE)
    )
    if ownership_table_ownership is None and ownership_table_exists:
        if _baseline_owned(
            baseline_rows, OWNERSHIP_OBJECT_TABLE, OWNERSHIP_TABLE
        ):
            ownership_table_ownership = OWNERSHIP_BASELINE
        else:
            raise RuntimeError(
                "迁移 20261220_02 拒绝回滚：归属账本表缺少 baseline 或本 revision "
                "归属凭据，无法证明归属。未删除任何表或列。"
            )

    # 目标表（baseline/migration）按子→父逆序全部删除，保证 A 迁移可删父表。
    for table_name in reversed(TABLE_NAMES):
        if table_name in existing_tables:
            op.drop_table(table_name)

    # 表已删除，同步删除其 baseline 归属行；research_branches baseline 行保留。
    if ownership_table_exists:
        _delete_baseline_table_ownership_rows(bind, existing_targets)

    # 扩展列仅删除归属 migration 的；baseline 扩展列与 research_branches 凭据保留。
    extension_to_drop = [
        column_name
        for column_name in reversed(BRANCH_EXTENSION_COLUMNS)
        if column_name in branch_columns
        and ledger.get(
            (
                OWNERSHIP_OBJECT_COLUMN,
                f"research_branches.{column_name}",
            )
        )
        == OWNERSHIP_MIGRATION
    ]
    if extension_to_drop:
        with op.batch_alter_table(
            "research_branches",
            reflect_kwargs={"resolve_fks": False},
        ) as batch_op:
            for column_name in extension_to_drop:
                batch_op.drop_column(column_name)

    if ownership_table_exists:
        _delete_ownership_rows(bind)
        if ownership_table_ownership == OWNERSHIP_MIGRATION:
            remaining = bind.execute(
                sa.text(f"SELECT COUNT(*) FROM {OWNERSHIP_TABLE}")
            ).scalar_one()
            if int(remaining) == 0:
                op.drop_table(OWNERSHIP_TABLE)
