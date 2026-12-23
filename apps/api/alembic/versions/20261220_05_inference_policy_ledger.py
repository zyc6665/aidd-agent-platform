"""项目推理策略与推理尝试账迁移（DEV12 / 设计 v2.0 推理专篇 DD02）。

新增 3 张表：``model_policy_versions`` / ``inference_attempts`` /
``inference_usage_entries``；并维护 ``arch_v2_table_ownership`` 归属账本。

结构签名与归属（任何 DDL 前预检）：

* 期望结构在本迁移内以固定版本参考元数据定义，不读取实时 ORM/Base.metadata；
  类型按当前 bind 方言 ``dialect_impl`` 编译归一（JSON/JSONB 区分；无长度
  VARCHAR/TEXT/CLOB 归一为 TEXT）；主键通过 ``get_pk_constraint`` 有序比较；
  唯一约束/索引/外键完整校验；
* ``20260624_01_workflow_contract_baseline.py`` 会用 ``Base.metadata.create_all``
  预建当前 metadata 注册的全部表（含本迁移新增的 3 张表），而
  ``20261220_01a_baseline_ownership.py`` 的固定清单不含它们。因此目标表已存在
  但账本没有对应行时：校验结构匹配则接纳，并登记
  ``revision="20260624_01", ownership="baseline"`` 的表行+列行；结构不一致则
  RuntimeError 且不执行任何 DDL；目标表缺失则 create_table 并登记
  ``revision="20261220_05", ownership="migration"``；
* 已存在合法账本记录（baseline 或本 revision）时幂等通过；
* downgrade：校验存在表/账本归属（本 revision 或 baseline 行），按子→父删除
  3 张表并清理对应表/列归属行（含 baseline 行，使重升级走接纳路径），删除本
  revision 账本行；不触碰其他表。

Revision ID: 20261220_05
Revises: 20261220_04
"""

from __future__ import annotations

import re
import uuid
from typing import Any

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

from app.common.time import utcnow

revision = "20261220_05"
down_revision = "20261220_04"
branch_labels = None
depends_on = None
BASELINE_REVISION = "20260624_01"

TABLE_NAMES: tuple[str, ...] = (
    "model_policy_versions",
    "inference_attempts",
    "inference_usage_entries",
)

#: 降级删除顺序：子表在前、父表在后。
DOWNGRADE_TABLE_ORDER: tuple[str, ...] = (
    "inference_usage_entries",
    "inference_attempts",
    "model_policy_versions",
)

OWNERSHIP_TABLE = "arch_v2_table_ownership"
OWNERSHIP_OBJECT_TABLE = "table"
OWNERSHIP_OBJECT_COLUMN = "column"
OWNERSHIP_BASELINE = "baseline"
OWNERSHIP_MIGRATION = "migration"
OWNERSHIP_LEGACY_PREEXISTING = "preexisting"
OWNERSHIP_VALUES: frozenset[str] = frozenset(
    {OWNERSHIP_BASELINE, OWNERSHIP_MIGRATION}
)

EXPECTED_COLUMNS: dict[str, frozenset[str]] = {
    "model_policy_versions": frozenset(
        {
            "id",
            "project_id",
            "version",
            "mode",
            "external",
            "allowed",
            "preferred",
            "outbound_classes",
            "currency",
            "limit_minor",
            "grant_ref",
            "state",
            "actor_id",
            "digest",
            "created_at",
            "updated_at",
        }
    ),
    "inference_attempts": frozenset(
        {
            "id",
            "project_id",
            "campaign_id",
            "request_key",
            "attempt_no",
            "role_ref",
            "context_ref",
            "policy_version",
            "deployment_id",
            "model_ref",
            "data_manifest_digest",
            "status",
            "external_request_id",
            "estimated_minor",
            "actual_minor",
            "currency",
            "created_at",
            "updated_at",
        }
    ),
    "inference_usage_entries": frozenset(
        {
            "id",
            "project_id",
            "attempt_id",
            "currency",
            "kind",
            "units_minor",
            "receipt_ref",
            "source_event",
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

    sa.Table(
        "projects",
        metadata,
        sa.Column("id", sa.String(length=36), primary_key=True),
    )
    sa.Table(
        "campaigns",
        metadata,
        sa.Column("id", sa.String(length=36), primary_key=True),
    )
    sa.Table(
        "users",
        metadata,
        sa.Column("id", sa.String(length=36), primary_key=True),
    )

    sa.Table(
        "model_policy_versions",
        metadata,
        sa.Column("id", sa.String(length=36), primary_key=True),
        sa.Column(
            "project_id",
            sa.String(length=36),
            sa.ForeignKey("projects.id"),
            nullable=False,
        ),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column(
            "mode",
            sa.String(length=32),
            nullable=False,
            server_default="internal_only",
        ),
        sa.Column(
            "external",
            sa.Boolean(),
            nullable=False,
            server_default=sa.false(),
        ),
        sa.Column("allowed", _json_type(), nullable=False, server_default="[]"),
        sa.Column("preferred", sa.String(length=64), nullable=False),
        sa.Column(
            "outbound_classes", _json_type(), nullable=False, server_default="[]"
        ),
        sa.Column("currency", sa.String(length=8), nullable=False),
        sa.Column("limit_minor", sa.Integer(), nullable=False),
        sa.Column("grant_ref", sa.String(length=255), nullable=False),
        sa.Column(
            "state",
            sa.String(length=32),
            nullable=False,
            server_default="published",
        ),
        sa.Column(
            "actor_id",
            sa.String(length=36),
            sa.ForeignKey("users.id"),
            nullable=False,
        ),
        sa.Column("digest", sa.String(length=128), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.CheckConstraint(
            "limit_minor >= 0",
            name="ck_model_policy_versions_limit_non_negative",
        ),
        sa.UniqueConstraint(
            "project_id",
            "version",
            name="uq_model_policy_versions_project_version",
        ),
        sa.Index(
            "ix_model_policy_versions_project_version",
            "project_id",
            "version",
        ),
    )

    sa.Table(
        "inference_attempts",
        metadata,
        sa.Column("id", sa.String(length=36), primary_key=True),
        sa.Column(
            "project_id",
            sa.String(length=36),
            sa.ForeignKey("projects.id"),
            nullable=False,
        ),
        sa.Column(
            "campaign_id",
            sa.String(length=36),
            sa.ForeignKey("campaigns.id"),
            nullable=True,
        ),
        sa.Column("request_key", sa.String(length=128), nullable=False),
        sa.Column("attempt_no", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("role_ref", sa.String(length=64), nullable=False),
        sa.Column("context_ref", sa.String(length=128), nullable=False),
        sa.Column("policy_version", sa.Integer(), nullable=False),
        sa.Column("deployment_id", sa.String(length=128), nullable=False),
        sa.Column("model_ref", sa.String(length=128), nullable=True),
        sa.Column("data_manifest_digest", sa.String(length=128), nullable=True),
        sa.Column(
            "status",
            sa.String(length=32),
            nullable=False,
            server_default="reserved",
        ),
        sa.Column("external_request_id", sa.String(length=128), nullable=True),
        sa.Column("estimated_minor", sa.Integer(), nullable=False),
        sa.Column("actual_minor", sa.Integer(), nullable=True),
        sa.Column("currency", sa.String(length=8), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.CheckConstraint(
            "estimated_minor >= 0",
            name="ck_inference_attempts_estimated_non_negative",
        ),
        sa.CheckConstraint(
            "actual_minor IS NULL OR actual_minor >= 0",
            name="ck_inference_attempts_actual_non_negative",
        ),
        sa.UniqueConstraint(
            "project_id",
            "request_key",
            "attempt_no",
            name="uq_inference_attempts_project_request_attempt",
        ),
        sa.Index(
            "ix_inference_attempts_project_status",
            "project_id",
            "status",
        ),
    )

    sa.Table(
        "inference_usage_entries",
        metadata,
        sa.Column("id", sa.String(length=36), primary_key=True),
        sa.Column(
            "project_id",
            sa.String(length=36),
            sa.ForeignKey("projects.id"),
            nullable=False,
        ),
        sa.Column(
            "attempt_id",
            sa.String(length=36),
            sa.ForeignKey("inference_attempts.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("currency", sa.String(length=8), nullable=False),
        sa.Column("kind", sa.String(length=32), nullable=False),
        sa.Column("units_minor", sa.Integer(), nullable=False),
        sa.Column("receipt_ref", sa.String(length=128), nullable=True),
        sa.Column("source_event", sa.String(length=128), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.CheckConstraint(
            "kind IN ('reserve', 'settle', 'release', 'adjust')",
            name="ck_inference_usage_entries_kind_valid",
        ),
        sa.CheckConstraint(
            "units_minor >= 0",
            name="ck_inference_usage_entries_units_non_negative",
        ),
        sa.UniqueConstraint(
            "attempt_id",
            "kind",
            name="uq_inference_usage_entries_attempt_kind",
        ),
        sa.UniqueConstraint(
            "project_id",
            "receipt_ref",
            "kind",
            name="uq_inference_usage_entries_project_receipt_kind",
        ),
        sa.Index(
            "ix_inference_usage_entries_project_currency",
            "project_id",
            "currency",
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
    table_name: REFERENCE_METADATA.tables[table_name] for table_name in TABLE_NAMES
}
OWNERSHIP_MODEL_TABLE: sa.Table = REFERENCE_METADATA.tables[OWNERSHIP_TABLE]


def _normalize_ownership(value: str) -> str:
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
            "迁移 20261220_05 拒绝执行：归属账本含非法归属值：" + "；".join(invalid)
        )


def _expected_column_type(column: sa.Column, dialect: sa.engine.Dialect) -> str:
    column_type = column.type
    try:
        impl_type = column_type.dialect_impl(dialect)
    except Exception:
        impl_type = column_type
    return _normalize_type(impl_type, dialect)


def _normalize_type(type_value: Any, dialect: sa.engine.Dialect) -> str:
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
) -> list[str]:
    diffs: list[str] = []
    if expected["type"] != actual["type"]:
        diffs.append(f"类型不一致（期望 {expected['type']}，实际 {actual['type']}）")
    if expected["nullable"] != actual["nullable"]:
        diffs.append(f"nullable 不一致（期望 {expected['nullable']}，实际 {actual['nullable']}）")
    if expected["server_default"] != actual["server_default"]:
        diffs.append(
            "server_default 不一致"
            f"（期望 {expected['server_default']!r}，实际 {actual['server_default']!r}）"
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
        for detail in _diff_column_signatures(
            expected_columns[name], actual_columns[name]
        ):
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
    if problems:
        raise RuntimeError(
            f"迁移 20261220_05 拒绝{action}：已存在对象结构签名与迁移期望不一致："
            + " || ".join(problems)
            + "。未执行任何建表/删表。"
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


def _create_model_policy_versions() -> None:
    op.create_table(
        "model_policy_versions",
        sa.Column("id", sa.String(length=36), primary_key=True),
        sa.Column(
            "project_id",
            sa.String(length=36),
            sa.ForeignKey("projects.id"),
            nullable=False,
        ),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column(
            "mode",
            sa.String(length=32),
            nullable=False,
            server_default="internal_only",
        ),
        sa.Column(
            "external",
            sa.Boolean(),
            nullable=False,
            server_default=sa.false(),
        ),
        sa.Column("allowed", _json_type(), nullable=False, server_default="[]"),
        sa.Column("preferred", sa.String(length=64), nullable=False),
        sa.Column(
            "outbound_classes", _json_type(), nullable=False, server_default="[]"
        ),
        sa.Column("currency", sa.String(length=8), nullable=False),
        sa.Column("limit_minor", sa.Integer(), nullable=False),
        sa.Column("grant_ref", sa.String(length=255), nullable=False),
        sa.Column(
            "state",
            sa.String(length=32),
            nullable=False,
            server_default="published",
        ),
        sa.Column(
            "actor_id",
            sa.String(length=36),
            sa.ForeignKey("users.id"),
            nullable=False,
        ),
        sa.Column("digest", sa.String(length=128), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.CheckConstraint(
            "limit_minor >= 0",
            name="ck_model_policy_versions_limit_non_negative",
        ),
        sa.UniqueConstraint(
            "project_id",
            "version",
            name="uq_model_policy_versions_project_version",
        ),
    )
    op.create_index(
        "ix_model_policy_versions_project_version",
        "model_policy_versions",
        ["project_id", "version"],
    )


def _create_inference_attempts() -> None:
    op.create_table(
        "inference_attempts",
        sa.Column("id", sa.String(length=36), primary_key=True),
        sa.Column(
            "project_id",
            sa.String(length=36),
            sa.ForeignKey("projects.id"),
            nullable=False,
        ),
        sa.Column(
            "campaign_id",
            sa.String(length=36),
            sa.ForeignKey("campaigns.id"),
            nullable=True,
        ),
        sa.Column("request_key", sa.String(length=128), nullable=False),
        sa.Column("attempt_no", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("role_ref", sa.String(length=64), nullable=False),
        sa.Column("context_ref", sa.String(length=128), nullable=False),
        sa.Column("policy_version", sa.Integer(), nullable=False),
        sa.Column("deployment_id", sa.String(length=128), nullable=False),
        sa.Column("model_ref", sa.String(length=128), nullable=True),
        sa.Column("data_manifest_digest", sa.String(length=128), nullable=True),
        sa.Column(
            "status",
            sa.String(length=32),
            nullable=False,
            server_default="reserved",
        ),
        sa.Column("external_request_id", sa.String(length=128), nullable=True),
        sa.Column("estimated_minor", sa.Integer(), nullable=False),
        sa.Column("actual_minor", sa.Integer(), nullable=True),
        sa.Column("currency", sa.String(length=8), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.CheckConstraint(
            "estimated_minor >= 0",
            name="ck_inference_attempts_estimated_non_negative",
        ),
        sa.CheckConstraint(
            "actual_minor IS NULL OR actual_minor >= 0",
            name="ck_inference_attempts_actual_non_negative",
        ),
        sa.UniqueConstraint(
            "project_id",
            "request_key",
            "attempt_no",
            name="uq_inference_attempts_project_request_attempt",
        ),
    )
    op.create_index(
        "ix_inference_attempts_project_status",
        "inference_attempts",
        ["project_id", "status"],
    )


def _create_inference_usage_entries() -> None:
    op.create_table(
        "inference_usage_entries",
        sa.Column("id", sa.String(length=36), primary_key=True),
        sa.Column(
            "project_id",
            sa.String(length=36),
            sa.ForeignKey("projects.id"),
            nullable=False,
        ),
        sa.Column(
            "attempt_id",
            sa.String(length=36),
            sa.ForeignKey("inference_attempts.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("currency", sa.String(length=8), nullable=False),
        sa.Column("kind", sa.String(length=32), nullable=False),
        sa.Column("units_minor", sa.Integer(), nullable=False),
        sa.Column("receipt_ref", sa.String(length=128), nullable=True),
        sa.Column("source_event", sa.String(length=128), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.CheckConstraint(
            "kind IN ('reserve', 'settle', 'release', 'adjust')",
            name="ck_inference_usage_entries_kind_valid",
        ),
        sa.CheckConstraint(
            "units_minor >= 0",
            name="ck_inference_usage_entries_units_non_negative",
        ),
        sa.UniqueConstraint(
            "attempt_id",
            "kind",
            name="uq_inference_usage_entries_attempt_kind",
        ),
        sa.UniqueConstraint(
            "project_id",
            "receipt_ref",
            "kind",
            name="uq_inference_usage_entries_project_receipt_kind",
        ),
    )
    op.create_index(
        "ix_inference_usage_entries_project_currency",
        "inference_usage_entries",
        ["project_id", "currency"],
    )


_CREATE_FUNCTIONS = {
    "model_policy_versions": _create_model_policy_versions,
    "inference_attempts": _create_inference_attempts,
    "inference_usage_entries": _create_inference_usage_entries,
}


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


def _insert_ownership_rows(
    bind: sa.engine.Connection,
    records: list[tuple[str, str, str, str]],
) -> None:
    """按修订号插入账本行；已存在的 ``(revision, object_type, object_name)`` 跳过。"""
    if not records:
        return
    existing_by_revision: dict[str, set[tuple[str, str]]] = {}
    for record_revision, _, _, _ in records:
        if record_revision not in existing_by_revision:
            existing_by_revision[record_revision] = set(
                _read_ownership_rows(bind, record_revision).keys()
            )
    now = utcnow()
    rows: list[dict[str, object]] = []
    for record_revision, object_type, object_name, ownership in records:
        key = (object_type, object_name)
        seen = existing_by_revision[record_revision]
        if key in seen:
            continue
        seen.add(key)
        rows.append(
            {
                "id": str(uuid.uuid4()),
                "revision": record_revision,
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


def _delete_ownership_rows(bind: sa.engine.Connection) -> None:
    bind.execute(
        sa.text(f"DELETE FROM {OWNERSHIP_TABLE} WHERE revision = :revision"),
        {"revision": revision},
    )


def _delete_baseline_table_ownership_rows(
    bind: sa.engine.Connection,
    table_names: list[str],
) -> None:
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


def _prior_ownership(
    bind: sa.engine.Connection,
    object_type: str,
    object_name: str,
) -> str | None:
    """查询前序迁移为该对象记录的归属（用于 clean 链沿用已建账本表来源）。"""
    result = bind.execute(
        sa.text(
            f"SELECT ownership FROM {OWNERSHIP_TABLE} "
            "WHERE object_type = :object_type AND object_name = :object_name "
            "ORDER BY revision DESC"
        ),
        {"object_type": object_type, "object_name": object_name},
    ).fetchall()
    for (value,) in result:
        normalized = _normalize_ownership(value)
        if normalized in OWNERSHIP_VALUES:
            return normalized
    return None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    dialect = bind.dialect
    existing_tables = set(inspector.get_table_names())
    # 任何 DDL 之前先校验已存在目标表/账本表的结构签名：
    # 结构不一致（包括外部预建）立即 RuntimeError，不执行任何建表/记账。
    _validate_existing_structure(
        inspector,
        existing_tables,
        dialect,
        action="执行",
    )

    ownership_table_exists = OWNERSHIP_TABLE in existing_tables
    raw_ledger = _read_ownership_rows(bind) if ownership_table_exists else {}
    _validate_ledger_values(raw_ledger)
    existing_ledger = {
        key: _normalize_ownership(value)
        for key, value in raw_ledger.items()
    }
    baseline_raw = (
        _read_ownership_rows(bind, BASELINE_REVISION)
        if ownership_table_exists
        else {}
    )
    _validate_ledger_values(baseline_raw)
    baseline_owned_keys = {
        key
        for key, value in baseline_raw.items()
        if _normalize_ownership(value) == OWNERSHIP_BASELINE
    }

    ownership_key = (OWNERSHIP_OBJECT_TABLE, OWNERSHIP_TABLE)
    ownership_table_ownership: str
    if ownership_table_exists:
        if ownership_key in existing_ledger:
            ownership_table_ownership = existing_ledger[ownership_key]
        elif ownership_key in baseline_owned_keys:
            ownership_table_ownership = OWNERSHIP_BASELINE
        else:
            prior = _prior_ownership(bind, OWNERSHIP_OBJECT_TABLE, OWNERSHIP_TABLE)
            if prior is None:
                raise RuntimeError(
                    "迁移 20261220_05 拒绝执行：归属账本表已存在但无 baseline 或前序/"
                    "本 revision 归属凭据（视为外部预建）。未执行任何 DDL。"
                )
            ownership_table_ownership = prior
    else:
        ownership_table_ownership = OWNERSHIP_MIGRATION

    revision_records: list[tuple[str, str, str, str]] = []
    baseline_records: list[tuple[str, str, str, str]] = []
    tables_to_create: list[str] = []

    for table_name in TABLE_NAMES:
        if table_name in existing_tables:
            # 已存在：结构签名已校验通过，接纳并补记归属。
            if (OWNERSHIP_OBJECT_TABLE, table_name) not in existing_ledger:
                revision_records.append(
                    (
                        revision,
                        OWNERSHIP_OBJECT_TABLE,
                        table_name,
                        OWNERSHIP_BASELINE,
                    )
                )
            if (OWNERSHIP_OBJECT_TABLE, table_name) not in baseline_owned_keys:
                baseline_records.append(
                    (
                        BASELINE_REVISION,
                        OWNERSHIP_OBJECT_TABLE,
                        table_name,
                        OWNERSHIP_BASELINE,
                    )
                )
            for column_name in sorted(EXPECTED_COLUMNS[table_name]):
                column_key = (
                    OWNERSHIP_OBJECT_COLUMN,
                    f"{table_name}.{column_name}",
                )
                if column_key not in baseline_owned_keys:
                    baseline_records.append(
                        (
                            BASELINE_REVISION,
                            OWNERSHIP_OBJECT_COLUMN,
                            column_key[1],
                            OWNERSHIP_BASELINE,
                        )
                    )
        else:
            tables_to_create.append(table_name)
            if (OWNERSHIP_OBJECT_TABLE, table_name) not in existing_ledger:
                revision_records.append(
                    (
                        revision,
                        OWNERSHIP_OBJECT_TABLE,
                        table_name,
                        OWNERSHIP_MIGRATION,
                    )
                )

    if ownership_key not in existing_ledger:
        revision_records.append(
            (
                revision,
                OWNERSHIP_OBJECT_TABLE,
                OWNERSHIP_TABLE,
                ownership_table_ownership,
            )
        )

    if not ownership_table_exists:
        _create_ownership_table()
    for table_name in tables_to_create:
        _CREATE_FUNCTIONS[table_name]()
    _insert_ownership_rows(bind, baseline_records)
    _insert_ownership_rows(bind, revision_records)


def downgrade() -> None:
    """预检签名/账本后按子→父删除 3 张表并清理归属行（含 baseline 行）。"""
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
    baseline_raw = (
        _read_ownership_rows(bind, BASELINE_REVISION)
        if ownership_table_exists
        else {}
    )
    _validate_ledger_values(baseline_raw)
    baseline_owned_keys = {
        key
        for key, value in baseline_raw.items()
        if _normalize_ownership(value) == OWNERSHIP_BASELINE
    }

    existing_targets = [
        table_name for table_name in TABLE_NAMES if table_name in existing_tables
    ]
    missing_records = [
        f"{OWNERSHIP_OBJECT_TABLE}:{table_name}"
        for table_name in existing_targets
        if (OWNERSHIP_OBJECT_TABLE, table_name) not in ledger
        and (OWNERSHIP_OBJECT_TABLE, table_name) not in baseline_owned_keys
    ]
    if missing_records:
        raise RuntimeError(
            "迁移 20261220_05 拒绝回滚：缺少归属账本记录，无法证明对象归属："
            + "；".join(missing_records)
            + "。未删除任何表。"
        )

    ownership_key = (OWNERSHIP_OBJECT_TABLE, OWNERSHIP_TABLE)
    ownership_table_ownership = ledger.get(ownership_key)
    if ownership_table_ownership is None and ownership_table_exists:
        if ownership_key in baseline_owned_keys:
            ownership_table_ownership = OWNERSHIP_BASELINE
        else:
            ownership_table_ownership = _prior_ownership(
                bind, OWNERSHIP_OBJECT_TABLE, OWNERSHIP_TABLE
            )
        if ownership_table_ownership is None:
            raise RuntimeError(
                "迁移 20261220_05 拒绝回滚：归属账本表缺少归属凭据，无法证明归属。"
                "未删除任何表。"
            )

    for table_name in DOWNGRADE_TABLE_ORDER:
        if table_name in existing_tables:
            op.drop_table(table_name)

    if ownership_table_exists:
        _delete_baseline_table_ownership_rows(bind, list(TABLE_NAMES))
        _delete_ownership_rows(bind)
        if ownership_table_ownership == OWNERSHIP_MIGRATION:
            remaining = bind.execute(
                sa.text(f"SELECT COUNT(*) FROM {OWNERSHIP_TABLE}")
            ).scalar_one()
            if int(remaining) == 0:
                op.drop_table(OWNERSHIP_TABLE)
