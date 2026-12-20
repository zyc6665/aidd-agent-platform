"""Phase C 平台集成数据层（设计 v2.0 §3.1/§4.1/§5.1/§6.1/§7）。

新增 11 张表：analysis_specs / analysis_attempts / method_versions /
release_manifests / project_memories / memory_edges / model_deployments /
model_routes / sim_events / sim_heads / sim_impacts；并维护
``arch_v2_table_ownership`` 归属账本。

结构签名与归属（任何 DDL 前预检）：

* 期望结构在本迁移内以固定版本参考元数据定义，不读取实时 ORM/Base.metadata；
  类型按当前 bind 方言 ``dialect_impl`` 编译归一（JSON/JSONB 区分；无长度
  VARCHAR/TEXT/CLOB 归一为 TEXT 以兼容 asyncpg Text 反射）；主键通过
  ``get_pk_constraint`` 有序比较；唯一约束/索引/外键完整校验；
* 目标表已存在：仅当存在 baseline 账本表行（revision 20260624_01）或本 revision
  已有合法记录时接纳，否则视为外部预建，RuntimeError 且不做任何 DDL；
* 目标表缺失：create_table 并记 migration；重跑 upgrade 校验并沿用既有归属；
* downgrade：所有仍存在目标表必须持本 revision 记录否则拒绝；按子→父逆序删除
  全部 C 表并同步删除其 baseline 表/列行（保留其他凭据），最后删本 revision
  账本行；账本表若归属 migration 且已空则 drop。

Revision ID: 20261220_03
Revises: 20261220_02
"""

from __future__ import annotations

import re
import uuid
from typing import Any

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

from app.common.time import utcnow

revision = "20261220_03"
down_revision = "20261220_02"
branch_labels = None
depends_on = None
BASELINE_REVISION = "20260624_01"

TABLE_NAMES: tuple[str, ...] = (
    "analysis_specs",
    "analysis_attempts",
    "method_versions",
    "release_manifests",
    "project_memories",
    "memory_edges",
    "model_deployments",
    "model_routes",
    "sim_events",
    "sim_heads",
    "sim_impacts",
)

#: 降级删除顺序：子表在前、父表在后（与设计建议顺序一致）。
DOWNGRADE_TABLE_ORDER: tuple[str, ...] = (
    "sim_impacts",
    "sim_heads",
    "sim_events",
    "memory_edges",
    "project_memories",
    "analysis_attempts",
    "analysis_specs",
    "release_manifests",
    "method_versions",
    "model_routes",
    "model_deployments",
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
    "analysis_specs": frozenset(
        {
            "id",
            "campaign_id",
            "revision",
            "branch_id",
            "grant_ref",
            "input_refs",
            "code_ref",
            "code_digest",
            "image_digest",
            "entrypoint_id",
            "cpu_seconds",
            "memory_mib",
            "wall_seconds",
            "output_mib",
            "pids",
            "network",
            "input_mode",
            "output_slot",
            "output_schema_ref",
            "checks",
            "purpose",
            "parent_analysis_ref",
            "created_at",
            "updated_at",
        }
    ),
    "analysis_attempts": frozenset(
        {
            "id",
            "campaign_id",
            "spec_id",
            "attempt",
            "state",
            "execution_intent_id",
            "preview_ref",
            "digest",
            "cost_units",
            "output_status",
            "verified_artifact_ref",
            "failure_reason",
            "created_at",
            "updated_at",
        }
    ),
    "method_versions": frozenset(
        {
            "id",
            "project_id",
            "name",
            "version",
            "status",
            "content_digest",
            "manifest_ref",
            "dependencies",
            "owner",
            "created_at",
            "updated_at",
        }
    ),
    "release_manifests": frozenset(
        {
            "id",
            "project_id",
            "manifest_ref",
            "version",
            "digest",
            "status",
            "model_version",
            "template_version",
            "role_version",
            "tool_signatures",
            "method_versions",
            "policy_version",
            "data_residency",
            "runtime_config_digest",
            "previous_id",
            "created_by",
            "created_at",
            "updated_at",
        }
    ),
    "project_memories": frozenset(
        {
            "id",
            "project_id",
            "kind",
            "subject_ref",
            "claim",
            "source_ref",
            "source_version",
            "visibility",
            "valid_from",
            "valid_to",
            "recorded_at",
            "supersedes",
            "status",
            "confirmed_by",
            "created_at",
            "updated_at",
        }
    ),
    "memory_edges": frozenset(
        {
            "id",
            "project_id",
            "memory_id",
            "source_ref",
            "source_version",
            "edge_kind",
            "created_at",
            "updated_at",
        }
    ),
    "model_deployments": frozenset(
        {
            "id",
            "project_id",
            "deployment_id",
            "provider_ref",
            "model_id",
            "model_version",
            "quantization",
            "endpoint_ref",
            "residency",
            "interfaces",
            "concurrency",
            "queue_limit",
            "status",
            "credentials_ref",
            "policy_version",
            "created_at",
            "updated_at",
        }
    ),
    "model_routes": frozenset(
        {
            "id",
            "project_id",
            "subject_ref",
            "preference",
            "fallback",
            "policy_version",
            "active_from",
            "created_at",
            "updated_at",
        }
    ),
    "sim_events": frozenset(
        {
            "id",
            "project_id",
            "kind",
            "op",
            "source_system",
            "record_id",
            "event_id",
            "revision",
            "previous_event_id",
            "reason",
            "measurement",
            "status",
            "received_at",
            "created_at",
            "updated_at",
        }
    ),
    "sim_heads": frozenset(
        {
            "id",
            "project_id",
            "source_system",
            "record_id",
            "current_event_id",
            "current_revision",
            "status",
            "created_at",
            "updated_at",
        }
    ),
    "sim_impacts": frozenset(
        {
            "id",
            "project_id",
            "campaign_id",
            "sim_event_id",
            "impact_type",
            "affected_ref",
            "detail",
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
        "campaigns",
        metadata,
        sa.Column("id", sa.String(length=36), primary_key=True),
    )
    sa.Table(
        "projects",
        metadata,
        sa.Column("id", sa.String(length=36), primary_key=True),
    )

    sa.Table(
        "analysis_specs",
        metadata,
        sa.Column("id", sa.String(length=36), primary_key=True),
        sa.Column(
            "campaign_id",
            sa.String(length=36),
            sa.ForeignKey("campaigns.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("revision", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("branch_id", sa.String(length=64), nullable=False),
        sa.Column("grant_ref", sa.String(length=64), nullable=True),
        sa.Column("input_refs", _json_type(), nullable=False, server_default="[]"),
        sa.Column("code_ref", sa.String(length=255), nullable=False),
        sa.Column("code_digest", sa.String(length=128), nullable=False),
        sa.Column("image_digest", sa.String(length=128), nullable=False),
        sa.Column("entrypoint_id", sa.String(length=128), nullable=False),
        sa.Column("cpu_seconds", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("memory_mib", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("wall_seconds", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("output_mib", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("pids", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("network", sa.String(length=32), nullable=False, server_default="disabled"),
        sa.Column("input_mode", sa.String(length=32), nullable=False, server_default="read_only"),
        sa.Column("output_slot", sa.String(length=128), nullable=False),
        sa.Column("output_schema_ref", sa.String(length=255), nullable=False),
        sa.Column("checks", _json_type(), nullable=False, server_default="[]"),
        sa.Column("purpose", sa.Text(), nullable=False),
        sa.Column("parent_analysis_ref", sa.String(length=255), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.Index("ix_analysis_specs_campaign_revision", "campaign_id", "revision"),
    )

    sa.Table(
        "analysis_attempts",
        metadata,
        sa.Column("id", sa.String(length=36), primary_key=True),
        sa.Column(
            "campaign_id",
            sa.String(length=36),
            sa.ForeignKey("campaigns.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "spec_id",
            sa.String(length=36),
            sa.ForeignKey("analysis_specs.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("attempt", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("state", sa.String(length=32), nullable=False, server_default="proposed"),
        sa.Column("execution_intent_id", sa.String(length=36), nullable=True),
        sa.Column("preview_ref", sa.String(length=255), nullable=True),
        sa.Column("digest", sa.String(length=128), nullable=False, server_default=""),
        sa.Column("cost_units", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("output_status", sa.String(length=32), nullable=False, server_default="pending"),
        sa.Column("verified_artifact_ref", sa.String(length=255), nullable=True),
        sa.Column("failure_reason", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.UniqueConstraint("spec_id", "attempt", name="uq_analysis_attempts_spec_attempt"),
        sa.UniqueConstraint(
            "execution_intent_id", name="uq_analysis_attempts_execution_intent"
        ),
        sa.Index("ix_analysis_attempts_campaign_state", "campaign_id", "state"),
    )

    sa.Table(
        "method_versions",
        metadata,
        sa.Column("id", sa.String(length=36), primary_key=True),
        sa.Column("project_id", sa.String(length=36), sa.ForeignKey("projects.id"), nullable=True),
        sa.Column("name", sa.String(length=128), nullable=False),
        sa.Column("version", sa.String(length=64), nullable=False),
        sa.Column("status", sa.String(length=32), nullable=False, server_default="draft"),
        sa.Column("content_digest", sa.String(length=128), nullable=False),
        sa.Column("manifest_ref", sa.String(length=255), nullable=True),
        sa.Column("dependencies", _json_type(), nullable=False, server_default="[]"),
        sa.Column("owner", sa.String(length=64), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.UniqueConstraint("name", "version", name="uq_method_versions_name_version"),
        sa.Index("ix_method_versions_project_status", "project_id", "status"),
    )

    sa.Table(
        "release_manifests",
        metadata,
        sa.Column("id", sa.String(length=36), primary_key=True),
        sa.Column("project_id", sa.String(length=36), sa.ForeignKey("projects.id"), nullable=False),
        sa.Column("manifest_ref", sa.String(length=128), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("digest", sa.String(length=128), nullable=False),
        sa.Column("status", sa.String(length=32), nullable=False, server_default="draft"),
        sa.Column("model_version", sa.String(length=64), nullable=True),
        sa.Column("template_version", sa.String(length=64), nullable=True),
        sa.Column("role_version", sa.String(length=64), nullable=True),
        sa.Column("tool_signatures", _json_type(), nullable=False, server_default="[]"),
        sa.Column("method_versions", _json_type(), nullable=False, server_default="[]"),
        sa.Column("policy_version", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("data_residency", sa.String(length=64), nullable=True),
        sa.Column("runtime_config_digest", sa.String(length=128), nullable=True),
        sa.Column("previous_id", sa.String(length=36), nullable=True),
        sa.Column("created_by", sa.String(length=64), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.UniqueConstraint(
            "project_id",
            "manifest_ref",
            "version",
            name="uq_release_manifests_project_ref_version",
        ),
        sa.Index("ix_release_manifests_project_status", "project_id", "status"),
    )

    sa.Table(
        "project_memories",
        metadata,
        sa.Column("id", sa.String(length=36), primary_key=True),
        sa.Column("project_id", sa.String(length=36), sa.ForeignKey("projects.id"), nullable=False),
        sa.Column("kind", sa.String(length=32), nullable=False),
        sa.Column("subject_ref", sa.String(length=255), nullable=False),
        sa.Column("claim", sa.Text(), nullable=False),
        sa.Column("source_ref", sa.String(length=255), nullable=False),
        sa.Column("source_version", sa.String(length=128), nullable=False),
        sa.Column("visibility", sa.String(length=32), nullable=False, server_default="project"),
        sa.Column("valid_from", sa.DateTime(), nullable=False),
        sa.Column("valid_to", sa.DateTime(), nullable=True),
        sa.Column("recorded_at", sa.DateTime(), nullable=False),
        sa.Column("supersedes", sa.String(length=36), nullable=True),
        sa.Column("status", sa.String(length=32), nullable=False, server_default="proposed"),
        sa.Column("confirmed_by", sa.String(length=64), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.Index("ix_project_memories_project_subject", "project_id", "subject_ref"),
        sa.Index("ix_project_memories_project_kind", "project_id", "kind"),
        sa.Index(
            "ix_project_memories_project_validity",
            "project_id",
            "valid_from",
            "valid_to",
        ),
    )

    sa.Table(
        "memory_edges",
        metadata,
        sa.Column("id", sa.String(length=36), primary_key=True),
        sa.Column("project_id", sa.String(length=36), sa.ForeignKey("projects.id"), nullable=False),
        sa.Column(
            "memory_id",
            sa.String(length=36),
            sa.ForeignKey("project_memories.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("source_ref", sa.String(length=255), nullable=False),
        sa.Column("source_version", sa.String(length=128), nullable=False),
        sa.Column("edge_kind", sa.String(length=32), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.UniqueConstraint(
            "memory_id",
            "source_ref",
            "source_version",
            "edge_kind",
            name="uq_memory_edges_memory_source_version_kind",
        ),
        sa.Index("ix_memory_edges_project_memory", "project_id", "memory_id"),
    )

    sa.Table(
        "model_deployments",
        metadata,
        sa.Column("id", sa.String(length=36), primary_key=True),
        sa.Column("project_id", sa.String(length=36), sa.ForeignKey("projects.id"), nullable=True),
        sa.Column("deployment_id", sa.String(length=128), nullable=False),
        sa.Column("provider_ref", sa.String(length=128), nullable=False),
        sa.Column("model_id", sa.String(length=128), nullable=False),
        sa.Column("model_version", sa.String(length=64), nullable=False),
        sa.Column("quantization", sa.String(length=32), nullable=True),
        sa.Column("endpoint_ref", sa.String(length=255), nullable=False),
        sa.Column("residency", sa.String(length=64), nullable=False),
        sa.Column("interfaces", _json_type(), nullable=False, server_default="[]"),
        sa.Column("concurrency", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("queue_limit", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("status", sa.String(length=32), nullable=False, server_default="active"),
        sa.Column("credentials_ref", sa.String(length=255), nullable=True),
        sa.Column("policy_version", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.UniqueConstraint("deployment_id", name="uq_model_deployments_deployment_id"),
        sa.Index("ix_model_deployments_project_status", "project_id", "status"),
    )

    sa.Table(
        "model_routes",
        metadata,
        sa.Column("id", sa.String(length=36), primary_key=True),
        sa.Column("project_id", sa.String(length=36), sa.ForeignKey("projects.id"), nullable=False),
        sa.Column("subject_ref", sa.String(length=128), nullable=False),
        sa.Column("preference", sa.String(length=128), nullable=False),
        sa.Column("fallback", _json_type(), nullable=False, server_default="[]"),
        sa.Column("policy_version", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("active_from", sa.DateTime(), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.Index("ix_model_routes_project_subject", "project_id", "subject_ref"),
    )

    sa.Table(
        "sim_events",
        metadata,
        sa.Column("id", sa.String(length=36), primary_key=True),
        sa.Column("project_id", sa.String(length=36), nullable=False),
        sa.Column("kind", sa.String(length=64), nullable=False),
        sa.Column("op", sa.String(length=16), nullable=False),
        sa.Column("source_system", sa.String(length=64), nullable=False),
        sa.Column("record_id", sa.String(length=128), nullable=False),
        sa.Column("event_id", sa.String(length=128), nullable=False),
        sa.Column("revision", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("previous_event_id", sa.String(length=128), nullable=True),
        sa.Column("reason", sa.Text(), nullable=False),
        sa.Column("measurement", _json_type(), nullable=True),
        sa.Column("status", sa.String(length=32), nullable=False, server_default="pending"),
        sa.Column("received_at", sa.DateTime(), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.UniqueConstraint("source_system", "event_id", name="uq_sim_events_source_event"),
        sa.Index(
            "ix_sim_events_project_record_revision",
            "project_id",
            "record_id",
            "revision",
        ),
    )

    sa.Table(
        "sim_heads",
        metadata,
        sa.Column("id", sa.String(length=36), primary_key=True),
        sa.Column("project_id", sa.String(length=36), nullable=False),
        sa.Column("source_system", sa.String(length=64), nullable=False),
        sa.Column("record_id", sa.String(length=128), nullable=False),
        sa.Column("current_event_id", sa.String(length=128), nullable=False),
        sa.Column("current_revision", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("status", sa.String(length=32), nullable=False, server_default="pending"),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.UniqueConstraint(
            "project_id",
            "source_system",
            "record_id",
            name="uq_sim_heads_project_source_record",
        ),
    )

    sa.Table(
        "sim_impacts",
        metadata,
        sa.Column("id", sa.String(length=36), primary_key=True),
        sa.Column("project_id", sa.String(length=36), nullable=False),
        sa.Column("campaign_id", sa.String(length=36), sa.ForeignKey("campaigns.id"), nullable=True),
        sa.Column(
            "sim_event_id",
            sa.String(length=36),
            sa.ForeignKey("sim_events.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("impact_type", sa.String(length=64), nullable=False),
        sa.Column("affected_ref", sa.String(length=255), nullable=False),
        sa.Column("detail", _json_type(), nullable=False, server_default="{}"),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.Index("ix_sim_impacts_project_campaign", "project_id", "campaign_id"),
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
            "迁移 20261220_03 拒绝执行：归属账本含非法归属值：" + "；".join(invalid)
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
            f"迁移 20261220_03 拒绝{action}：已存在对象结构签名与迁移期望不一致："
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


def _create_analysis_specs() -> None:
    op.create_table(
        "analysis_specs",
        sa.Column("id", sa.String(length=36), primary_key=True),
        sa.Column(
            "campaign_id",
            sa.String(length=36),
            sa.ForeignKey("campaigns.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("revision", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("branch_id", sa.String(length=64), nullable=False),
        sa.Column("grant_ref", sa.String(length=64), nullable=True),
        sa.Column("input_refs", _json_type(), nullable=False, server_default="[]"),
        sa.Column("code_ref", sa.String(length=255), nullable=False),
        sa.Column("code_digest", sa.String(length=128), nullable=False),
        sa.Column("image_digest", sa.String(length=128), nullable=False),
        sa.Column("entrypoint_id", sa.String(length=128), nullable=False),
        sa.Column("cpu_seconds", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("memory_mib", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("wall_seconds", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("output_mib", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("pids", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("network", sa.String(length=32), nullable=False, server_default="disabled"),
        sa.Column("input_mode", sa.String(length=32), nullable=False, server_default="read_only"),
        sa.Column("output_slot", sa.String(length=128), nullable=False),
        sa.Column("output_schema_ref", sa.String(length=255), nullable=False),
        sa.Column("checks", _json_type(), nullable=False, server_default="[]"),
        sa.Column("purpose", sa.Text(), nullable=False),
        sa.Column("parent_analysis_ref", sa.String(length=255), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
    )
    op.create_index(
        "ix_analysis_specs_campaign_revision", "analysis_specs", ["campaign_id", "revision"]
    )


def _create_analysis_attempts() -> None:
    op.create_table(
        "analysis_attempts",
        sa.Column("id", sa.String(length=36), primary_key=True),
        sa.Column(
            "campaign_id",
            sa.String(length=36),
            sa.ForeignKey("campaigns.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "spec_id",
            sa.String(length=36),
            sa.ForeignKey("analysis_specs.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("attempt", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("state", sa.String(length=32), nullable=False, server_default="proposed"),
        sa.Column("execution_intent_id", sa.String(length=36), nullable=True),
        sa.Column("preview_ref", sa.String(length=255), nullable=True),
        sa.Column("digest", sa.String(length=128), nullable=False, server_default=""),
        sa.Column("cost_units", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("output_status", sa.String(length=32), nullable=False, server_default="pending"),
        sa.Column("verified_artifact_ref", sa.String(length=255), nullable=True),
        sa.Column("failure_reason", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.UniqueConstraint("spec_id", "attempt", name="uq_analysis_attempts_spec_attempt"),
        sa.UniqueConstraint(
            "execution_intent_id", name="uq_analysis_attempts_execution_intent"
        ),
    )
    op.create_index(
        "ix_analysis_attempts_campaign_state", "analysis_attempts", ["campaign_id", "state"]
    )


def _create_method_versions() -> None:
    op.create_table(
        "method_versions",
        sa.Column("id", sa.String(length=36), primary_key=True),
        sa.Column("project_id", sa.String(length=36), sa.ForeignKey("projects.id"), nullable=True),
        sa.Column("name", sa.String(length=128), nullable=False),
        sa.Column("version", sa.String(length=64), nullable=False),
        sa.Column("status", sa.String(length=32), nullable=False, server_default="draft"),
        sa.Column("content_digest", sa.String(length=128), nullable=False),
        sa.Column("manifest_ref", sa.String(length=255), nullable=True),
        sa.Column("dependencies", _json_type(), nullable=False, server_default="[]"),
        sa.Column("owner", sa.String(length=64), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.UniqueConstraint("name", "version", name="uq_method_versions_name_version"),
    )
    op.create_index(
        "ix_method_versions_project_status", "method_versions", ["project_id", "status"]
    )


def _create_release_manifests() -> None:
    op.create_table(
        "release_manifests",
        sa.Column("id", sa.String(length=36), primary_key=True),
        sa.Column("project_id", sa.String(length=36), sa.ForeignKey("projects.id"), nullable=False),
        sa.Column("manifest_ref", sa.String(length=128), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("digest", sa.String(length=128), nullable=False),
        sa.Column("status", sa.String(length=32), nullable=False, server_default="draft"),
        sa.Column("model_version", sa.String(length=64), nullable=True),
        sa.Column("template_version", sa.String(length=64), nullable=True),
        sa.Column("role_version", sa.String(length=64), nullable=True),
        sa.Column("tool_signatures", _json_type(), nullable=False, server_default="[]"),
        sa.Column("method_versions", _json_type(), nullable=False, server_default="[]"),
        sa.Column("policy_version", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("data_residency", sa.String(length=64), nullable=True),
        sa.Column("runtime_config_digest", sa.String(length=128), nullable=True),
        sa.Column("previous_id", sa.String(length=36), nullable=True),
        sa.Column("created_by", sa.String(length=64), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.UniqueConstraint(
            "project_id",
            "manifest_ref",
            "version",
            name="uq_release_manifests_project_ref_version",
        ),
    )
    op.create_index(
        "ix_release_manifests_project_status", "release_manifests", ["project_id", "status"]
    )


def _create_project_memories() -> None:
    op.create_table(
        "project_memories",
        sa.Column("id", sa.String(length=36), primary_key=True),
        sa.Column("project_id", sa.String(length=36), sa.ForeignKey("projects.id"), nullable=False),
        sa.Column("kind", sa.String(length=32), nullable=False),
        sa.Column("subject_ref", sa.String(length=255), nullable=False),
        sa.Column("claim", sa.Text(), nullable=False),
        sa.Column("source_ref", sa.String(length=255), nullable=False),
        sa.Column("source_version", sa.String(length=128), nullable=False),
        sa.Column("visibility", sa.String(length=32), nullable=False, server_default="project"),
        sa.Column("valid_from", sa.DateTime(), nullable=False),
        sa.Column("valid_to", sa.DateTime(), nullable=True),
        sa.Column("recorded_at", sa.DateTime(), nullable=False),
        sa.Column("supersedes", sa.String(length=36), nullable=True),
        sa.Column("status", sa.String(length=32), nullable=False, server_default="proposed"),
        sa.Column("confirmed_by", sa.String(length=64), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
    )
    op.create_index(
        "ix_project_memories_project_subject", "project_memories", ["project_id", "subject_ref"]
    )
    op.create_index(
        "ix_project_memories_project_kind", "project_memories", ["project_id", "kind"]
    )
    op.create_index(
        "ix_project_memories_project_validity",
        "project_memories",
        ["project_id", "valid_from", "valid_to"],
    )


def _create_memory_edges() -> None:
    op.create_table(
        "memory_edges",
        sa.Column("id", sa.String(length=36), primary_key=True),
        sa.Column("project_id", sa.String(length=36), sa.ForeignKey("projects.id"), nullable=False),
        sa.Column(
            "memory_id",
            sa.String(length=36),
            sa.ForeignKey("project_memories.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("source_ref", sa.String(length=255), nullable=False),
        sa.Column("source_version", sa.String(length=128), nullable=False),
        sa.Column("edge_kind", sa.String(length=32), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.UniqueConstraint(
            "memory_id",
            "source_ref",
            "source_version",
            "edge_kind",
            name="uq_memory_edges_memory_source_version_kind",
        ),
    )
    op.create_index(
        "ix_memory_edges_project_memory", "memory_edges", ["project_id", "memory_id"]
    )


def _create_model_deployments() -> None:
    op.create_table(
        "model_deployments",
        sa.Column("id", sa.String(length=36), primary_key=True),
        sa.Column("project_id", sa.String(length=36), sa.ForeignKey("projects.id"), nullable=True),
        sa.Column("deployment_id", sa.String(length=128), nullable=False),
        sa.Column("provider_ref", sa.String(length=128), nullable=False),
        sa.Column("model_id", sa.String(length=128), nullable=False),
        sa.Column("model_version", sa.String(length=64), nullable=False),
        sa.Column("quantization", sa.String(length=32), nullable=True),
        sa.Column("endpoint_ref", sa.String(length=255), nullable=False),
        sa.Column("residency", sa.String(length=64), nullable=False),
        sa.Column("interfaces", _json_type(), nullable=False, server_default="[]"),
        sa.Column("concurrency", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("queue_limit", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("status", sa.String(length=32), nullable=False, server_default="active"),
        sa.Column("credentials_ref", sa.String(length=255), nullable=True),
        sa.Column("policy_version", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.UniqueConstraint("deployment_id", name="uq_model_deployments_deployment_id"),
    )
    op.create_index(
        "ix_model_deployments_project_status", "model_deployments", ["project_id", "status"]
    )


def _create_model_routes() -> None:
    op.create_table(
        "model_routes",
        sa.Column("id", sa.String(length=36), primary_key=True),
        sa.Column("project_id", sa.String(length=36), sa.ForeignKey("projects.id"), nullable=False),
        sa.Column("subject_ref", sa.String(length=128), nullable=False),
        sa.Column("preference", sa.String(length=128), nullable=False),
        sa.Column("fallback", _json_type(), nullable=False, server_default="[]"),
        sa.Column("policy_version", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("active_from", sa.DateTime(), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
    )
    op.create_index(
        "ix_model_routes_project_subject", "model_routes", ["project_id", "subject_ref"]
    )


def _create_sim_events() -> None:
    op.create_table(
        "sim_events",
        sa.Column("id", sa.String(length=36), primary_key=True),
        sa.Column("project_id", sa.String(length=36), nullable=False),
        sa.Column("kind", sa.String(length=64), nullable=False),
        sa.Column("op", sa.String(length=16), nullable=False),
        sa.Column("source_system", sa.String(length=64), nullable=False),
        sa.Column("record_id", sa.String(length=128), nullable=False),
        sa.Column("event_id", sa.String(length=128), nullable=False),
        sa.Column("revision", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("previous_event_id", sa.String(length=128), nullable=True),
        sa.Column("reason", sa.Text(), nullable=False),
        sa.Column("measurement", _json_type(), nullable=True),
        sa.Column("status", sa.String(length=32), nullable=False, server_default="pending"),
        sa.Column("received_at", sa.DateTime(), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.UniqueConstraint("source_system", "event_id", name="uq_sim_events_source_event"),
    )
    op.create_index(
        "ix_sim_events_project_record_revision",
        "sim_events",
        ["project_id", "record_id", "revision"],
    )


def _create_sim_heads() -> None:
    op.create_table(
        "sim_heads",
        sa.Column("id", sa.String(length=36), primary_key=True),
        sa.Column("project_id", sa.String(length=36), nullable=False),
        sa.Column("source_system", sa.String(length=64), nullable=False),
        sa.Column("record_id", sa.String(length=128), nullable=False),
        sa.Column("current_event_id", sa.String(length=128), nullable=False),
        sa.Column("current_revision", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("status", sa.String(length=32), nullable=False, server_default="pending"),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.UniqueConstraint(
            "project_id",
            "source_system",
            "record_id",
            name="uq_sim_heads_project_source_record",
        ),
    )


def _create_sim_impacts() -> None:
    op.create_table(
        "sim_impacts",
        sa.Column("id", sa.String(length=36), primary_key=True),
        sa.Column("project_id", sa.String(length=36), nullable=False),
        sa.Column("campaign_id", sa.String(length=36), sa.ForeignKey("campaigns.id"), nullable=True),
        sa.Column(
            "sim_event_id",
            sa.String(length=36),
            sa.ForeignKey("sim_events.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("impact_type", sa.String(length=64), nullable=False),
        sa.Column("affected_ref", sa.String(length=255), nullable=False),
        sa.Column("detail", _json_type(), nullable=False, server_default="{}"),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
    )
    op.create_index(
        "ix_sim_impacts_project_campaign", "sim_impacts", ["project_id", "campaign_id"]
    )


_CREATE_FUNCTIONS = {
    "analysis_specs": _create_analysis_specs,
    "analysis_attempts": _create_analysis_attempts,
    "method_versions": _create_method_versions,
    "release_manifests": _create_release_manifests,
    "project_memories": _create_project_memories,
    "memory_edges": _create_memory_edges,
    "model_deployments": _create_model_deployments,
    "model_routes": _create_model_routes,
    "sim_events": _create_sim_events,
    "sim_heads": _create_sim_heads,
    "sim_impacts": _create_sim_impacts,
}


def _insert_missing_ownership_rows(
    bind: sa.engine.Connection,
    records: list[tuple[str, str, str]],
) -> None:
    existing = _read_ownership_rows(bind)
    _validate_ledger_values(existing)
    now = utcnow()
    rows = []
    for object_type, object_name, ownership in records:
        if (object_type, object_name) in existing:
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


def _baseline_owned(
    baseline_rows: dict[tuple[str, str], str],
    object_type: str,
    object_name: str,
) -> bool:
    value = baseline_rows.get((object_type, object_name))
    return value is not None and _normalize_ownership(value) == OWNERSHIP_BASELINE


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
    _validate_existing_structure(
        inspector,
        existing_tables,
        dialect,
        action="执行",
    )

    ownership_table_exists = OWNERSHIP_TABLE in existing_tables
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

    unowned_targets = [
        table_name
        for table_name in TABLE_NAMES
        if table_name in existing_tables
        and (OWNERSHIP_OBJECT_TABLE, table_name) not in existing_ledger
        and not _baseline_owned(baseline_rows, OWNERSHIP_OBJECT_TABLE, table_name)
    ]
    if unowned_targets:
        raise RuntimeError(
            "迁移 20261220_03 拒绝执行：已存在目标表但无 baseline 或本 revision "
            f"归属凭据（视为外部预建）：{unowned_targets}。未执行任何 DDL。"
        )

    ownership_table_ownership: str
    ownership_key = (OWNERSHIP_OBJECT_TABLE, OWNERSHIP_TABLE)
    if ownership_table_exists:
        if ownership_key in existing_ledger:
            ownership_table_ownership = existing_ledger[ownership_key]
        elif _baseline_owned(
            baseline_rows, OWNERSHIP_OBJECT_TABLE, OWNERSHIP_TABLE
        ):
            ownership_table_ownership = OWNERSHIP_BASELINE
        else:
            prior = _prior_ownership(
                bind, OWNERSHIP_OBJECT_TABLE, OWNERSHIP_TABLE
            )
            if prior is None:
                raise RuntimeError(
                    "迁移 20261220_03 拒绝执行：归属账本表已存在但无 baseline 或前序/"
                    "本 revision 归属凭据（视为外部预建）。未执行任何 DDL。"
                )
            ownership_table_ownership = prior
    else:
        ownership_table_ownership = OWNERSHIP_MIGRATION

    proposed: list[tuple[str, str, str]] = []
    for table_name in TABLE_NAMES:
        key = (OWNERSHIP_OBJECT_TABLE, table_name)
        if key in existing_ledger:
            continue
        if table_name in existing_tables:
            proposed.append((OWNERSHIP_OBJECT_TABLE, table_name, OWNERSHIP_BASELINE))
        else:
            proposed.append((OWNERSHIP_OBJECT_TABLE, table_name, OWNERSHIP_MIGRATION))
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
    _insert_missing_ownership_rows(bind, proposed)


def downgrade() -> None:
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
    existing_targets = [
        table_name for table_name in TABLE_NAMES if table_name in existing_tables
    ]
    missing_records = [
        f"{OWNERSHIP_OBJECT_TABLE}:{table_name}"
        for table_name in existing_targets
        if (OWNERSHIP_OBJECT_TABLE, table_name) not in ledger
    ]
    if missing_records:
        raise RuntimeError(
            "迁移 20261220_03 拒绝回滚：缺少归属账本记录，无法证明对象归属："
            + "；".join(missing_records)
            + "。未删除任何表。"
        )

    baseline_rows = (
        _read_ownership_rows(bind, BASELINE_REVISION)
        if ownership_table_exists
        else {}
    )
    ownership_key = (OWNERSHIP_OBJECT_TABLE, OWNERSHIP_TABLE)
    ownership_table_ownership = ledger.get(ownership_key)
    if ownership_table_ownership is None and ownership_table_exists:
        if _baseline_owned(baseline_rows, OWNERSHIP_OBJECT_TABLE, OWNERSHIP_TABLE):
            ownership_table_ownership = OWNERSHIP_BASELINE
        else:
            ownership_table_ownership = _prior_ownership(
                bind, OWNERSHIP_OBJECT_TABLE, OWNERSHIP_TABLE
            )
        if ownership_table_ownership is None:
            raise RuntimeError(
                "迁移 20261220_03 拒绝回滚：归属账本表缺少归属凭据，无法证明归属。"
                "未删除任何表。"
            )

    for table_name in DOWNGRADE_TABLE_ORDER:
        if table_name in existing_tables:
            op.drop_table(table_name)

    if ownership_table_exists:
        _delete_baseline_table_ownership_rows(bind, existing_targets)
        _delete_ownership_rows(bind)
        if ownership_table_ownership == OWNERSHIP_MIGRATION:
            remaining = bind.execute(
                sa.text(f"SELECT COUNT(*) FROM {OWNERSHIP_TABLE}")
            ).scalar_one()
            if int(remaining) == 0:
                op.drop_table(OWNERSHIP_TABLE)
