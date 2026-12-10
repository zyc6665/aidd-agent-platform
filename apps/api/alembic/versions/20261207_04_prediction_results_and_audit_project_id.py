"""预测结果表与审计日志项目归属（ADMET-05 / G3 / D-05 / D-08）

Revision ID: 20261207_04
Revises: 20261207_03
Create Date: 2026-12-07

新增 / 变更：

* ``prediction_result``：任务运行的预测指标（亲和力 / ADMET / 理化性质），
  对齐《04A-达梦8-DDL/01_create_tables.sql》的字段口径；
* ``audit_logs.project_id``：审计事件的项目归属（可空、建索引），支撑
  ``GET /api/v1/admin/audit-logs?project_id=...`` 的精确过滤。

跨方言口径：只使用 ``String`` / ``Numeric`` / ``DateTime`` 通用类型与
``CURRENT_TIMESTAMP`` 默认值，PostgreSQL、SQLite、达梦 8 均可直接执行；
不引入 JSONB / UUID / ARRAY 等 PG 专有类型。索引全部是复合索引，没有
单列索引作为更长索引的前缀（见 ``test/test_index_governance.py``）。
离线 ``--sql`` 模式下无法 ``inspect``，按「预测结果表由本迁移创建、审计列
与索引尚不存在」输出完整 DDL / DROP。
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import context, op


revision = "20261207_04"
down_revision = "20261207_03"
branch_labels = None
depends_on = None


#: 索引清单单独维护，便于「表已存在但部分索引缺失」的重试路径补齐。
_PREDICTION_RESULT_INDEXES = (
    ("ix_prediction_result_project_created", ["project_id", "created_at"], False),
    ("ix_prediction_result_task_created", ["task_id", "created_at"], False),
    (
        "ix_prediction_result_project_metric",
        ["project_id", "metric_group", "metric_code"],
        False,
    ),
    ("ix_prediction_result_candidate_created", ["candidate_id", "created_at"], False),
)

_AUDIT_PROJECT_ID_INDEX = "ix_audit_logs_project_created"


def _existing_tables(bind) -> set[str]:
    """在线模式下读取现有表；离线 ``--sql`` 模式无法 inspect，一律视为空。"""
    if context.is_offline_mode():
        return set()
    return set(sa.inspect(bind).get_table_names())


def _existing_indexes(bind, table: str) -> set[str]:
    if context.is_offline_mode():
        return set()
    return {index["name"] for index in sa.inspect(bind).get_indexes(table)}


def _existing_columns(bind, table: str) -> set[str]:
    if context.is_offline_mode():
        return set()
    return {column["name"] for column in sa.inspect(bind).get_columns(table)}


def _create_prediction_result(bind) -> None:
    if "prediction_result" in _existing_tables(bind):
        existing_indexes = _existing_indexes(bind, "prediction_result")
    else:
        existing_indexes = set()
        op.create_table(
            "prediction_result",
            sa.Column("result_id", sa.String(length=40), nullable=False),
            sa.Column("project_id", sa.String(length=40), nullable=False),
            sa.Column("task_id", sa.String(length=40), nullable=False),
            sa.Column("candidate_id", sa.String(length=40), nullable=True),
            sa.Column("target_id", sa.String(length=40), nullable=True),
            sa.Column("metric_group", sa.String(length=32), nullable=False),
            sa.Column("metric_code", sa.String(length=64), nullable=False),
            sa.Column("metric_name", sa.String(length=128), nullable=True),
            sa.Column("metric_value", sa.Numeric(precision=18, scale=6), nullable=True),
            sa.Column("value_text", sa.String(length=500), nullable=True),
            sa.Column("unit", sa.String(length=32), nullable=True),
            sa.Column("verdict", sa.String(length=16), nullable=True),
            sa.Column("confidence", sa.Numeric(precision=6, scale=4), nullable=True),
            sa.Column("model_id", sa.String(length=40), nullable=True),
            sa.Column("model_name", sa.String(length=128), nullable=True),
            sa.Column("model_version", sa.String(length=64), nullable=True),
            sa.Column(
                "created_at",
                sa.DateTime(),
                nullable=False,
                server_default=sa.text("CURRENT_TIMESTAMP"),
            ),
            sa.CheckConstraint(
                "metric_group IN ('AFFINITY', 'ADMET', 'PHYSICOCHEMICAL')",
                name="ck_prediction_result_metric_group",
            ),
            sa.CheckConstraint(
                "verdict IS NULL OR verdict IN "
                "('GOOD', 'MODERATE', 'POOR', 'UNKNOWN')",
                name="ck_prediction_result_verdict",
            ),
            sa.ForeignKeyConstraint(
                ["task_id"],
                ["tasks.id"],
                name="fk_prediction_result_task_id",
            ),
            sa.ForeignKeyConstraint(
                ["project_id"],
                ["projects.id"],
                name="fk_prediction_result_project_id",
            ),
            sa.ForeignKeyConstraint(
                ["candidate_id"],
                ["candidates.id"],
                name="fk_prediction_result_candidate_id",
            ),
            sa.ForeignKeyConstraint(
                ["target_id"],
                ["targets.id"],
                name="fk_prediction_result_target_id",
            ),
            sa.PrimaryKeyConstraint("result_id", name="pk_prediction_result"),
        )
    for name, columns, unique in _PREDICTION_RESULT_INDEXES:
        if name not in existing_indexes:
            op.create_index(name, "prediction_result", columns, unique=unique)


def _add_audit_project_id(bind) -> None:
    if context.is_offline_mode():
        op.add_column(
            "audit_logs",
            sa.Column("project_id", sa.String(length=40), nullable=True),
        )
        op.create_index(
            _AUDIT_PROJECT_ID_INDEX,
            "audit_logs",
            ["project_id", "created_at"],
            unique=False,
        )
        return

    if "audit_logs" not in _existing_tables(bind):
        # 最小历史 schema（如残缺旧库迁移测试）可能尚无 audit_logs 表：
        # 此时只落地 prediction_result，跳过审计表加列。
        return

    if "project_id" not in _existing_columns(bind, "audit_logs"):
        op.add_column(
            "audit_logs",
            sa.Column("project_id", sa.String(length=40), nullable=True),
        )
    if _AUDIT_PROJECT_ID_INDEX not in _existing_indexes(bind, "audit_logs"):
        op.create_index(
            _AUDIT_PROJECT_ID_INDEX,
            "audit_logs",
            ["project_id", "created_at"],
            unique=False,
        )


def upgrade() -> None:
    bind = op.get_bind()
    _create_prediction_result(bind)
    _add_audit_project_id(bind)


def downgrade() -> None:
    if context.is_offline_mode():
        # 离线脚本无法 inspect 现有结构；按「本迁移新增」的假设输出 DROP，
        # 保证 ``downgrade --sql`` 也能生成完整脚本。
        op.drop_index(_AUDIT_PROJECT_ID_INDEX, table_name="audit_logs")
        op.drop_column("audit_logs", "project_id")
        op.drop_table("prediction_result")
        return

    bind = op.get_bind()
    if "prediction_result" in _existing_tables(bind):
        op.drop_table("prediction_result")

    if "audit_logs" in _existing_tables(bind):
        if _AUDIT_PROJECT_ID_INDEX in _existing_indexes(bind, "audit_logs"):
            op.drop_index(_AUDIT_PROJECT_ID_INDEX, table_name="audit_logs")
        if "project_id" in _existing_columns(bind, "audit_logs"):
            op.drop_column("audit_logs", "project_id")
