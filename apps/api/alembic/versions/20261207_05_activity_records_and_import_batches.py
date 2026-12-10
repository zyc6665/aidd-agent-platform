"""活性数据与导入批次表（DATA-02-3 / DATA-03-4）

Revision ID: 20261207_05
Revises: 20261207_04
Create Date: 2026-12-07

新增三张权威表，字段口径对齐《04A-达梦8-DDL/01_create_tables.sql》：

* ``import_batch``：一次导入的批次头（来源、行数统计、状态、起止时间）；
* ``activity_record``：实测活性值，可挂化合物 / 候选物 / 靶点 / 数据集 /
  导入批次，支持软删除；
* ``import_error``：批次内逐行错误，``import_batch_id`` 违反外键时级联删除。

创建顺序按外键依赖：``import_batch`` → ``activity_record`` → ``import_error``；
回滚顺序相反。跨方言口径：只用 ``String`` / ``Numeric`` / ``DateTime`` /
``Text`` / ``Integer`` 通用类型与 ``CURRENT_TIMESTAMP`` 默认值。索引均为
复合索引或不与更长索引构成真前缀的单列索引（见
``test/test_index_governance.py``）。离线 ``--sql`` 模式无法 ``inspect``，
按「三张表由本迁移创建」输出完整 DDL / DROP。
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import context, op


revision = "20261207_05"
down_revision = "20261207_04"
branch_labels = None
depends_on = None


#: 索引清单单独维护，便于「表已存在但部分索引缺失」的重试路径补齐。
_IMPORT_BATCH_INDEXES = (
    ("ix_import_batch_project_created", ["project_id", "created_at"]),
    (
        "ix_import_batch_project_business_status",
        ["project_id", "business_type", "status"],
    ),
)

_ACTIVITY_RECORD_INDEXES = (
    ("ix_activity_record_project_created", ["project_id", "created_at"]),
    (
        "ix_activity_record_candidate_metric",
        ["candidate_id", "metric_code"],
    ),
    ("ix_activity_record_target_id", ["target_id"]),
    ("ix_activity_record_dataset_id", ["dataset_id"]),
)

_IMPORT_ERROR_INDEXES = (
    ("ix_import_error_batch_row", ["import_batch_id", "row_no"]),
)


def _existing_tables(bind) -> set[str]:
    """在线模式下读取现有表；离线 ``--sql`` 模式无法 inspect，一律视为空。"""
    if context.is_offline_mode():
        return set()
    return set(sa.inspect(bind).get_table_names())


def _existing_indexes(bind, table: str) -> set[str]:
    if context.is_offline_mode():
        return set()
    return {index["name"] for index in sa.inspect(bind).get_indexes(table)}


def _create_import_batch(bind) -> None:
    if "import_batch" in _existing_tables(bind):
        existing_indexes = _existing_indexes(bind, "import_batch")
    else:
        existing_indexes = set()
        op.create_table(
            "import_batch",
            sa.Column("import_batch_id", sa.String(length=40), nullable=False),
            sa.Column("project_id", sa.String(length=40), nullable=False),
            sa.Column("dataset_id", sa.String(length=40), nullable=True),
            sa.Column("batch_no", sa.String(length=64), nullable=False),
            sa.Column("business_type", sa.String(length=32), nullable=False),
            sa.Column("source_type", sa.String(length=32), nullable=True),
            sa.Column("source_system", sa.String(length=128), nullable=True),
            sa.Column("source_uri", sa.String(length=1000), nullable=True),
            sa.Column("file_id", sa.String(length=40), nullable=True),
            sa.Column(
                "total_rows",
                sa.Integer(),
                nullable=False,
                server_default=sa.text("0"),
            ),
            sa.Column(
                "success_rows",
                sa.Integer(),
                nullable=False,
                server_default=sa.text("0"),
            ),
            sa.Column(
                "failed_rows",
                sa.Integer(),
                nullable=False,
                server_default=sa.text("0"),
            ),
            sa.Column("status", sa.String(length=16), nullable=False),
            sa.Column("started_at", sa.DateTime(), nullable=True),
            sa.Column("finished_at", sa.DateTime(), nullable=True),
            sa.Column("operator_id", sa.String(length=40), nullable=True),
            sa.Column("operator_name", sa.String(length=64), nullable=True),
            sa.Column("error_summary", sa.String(length=2000), nullable=True),
            sa.Column(
                "created_at",
                sa.DateTime(),
                nullable=False,
                server_default=sa.text("CURRENT_TIMESTAMP"),
            ),
            sa.CheckConstraint(
                "business_type IN "
                "('COMPOUND', 'ACTIVITY', 'PROTEIN', 'DATASET', 'EXCLUSION')",
                name="ck_import_batch_business_type",
            ),
            sa.CheckConstraint(
                "source_type IS NULL OR source_type IN "
                "('UPLOAD', 'API', 'EXTERNAL')",
                name="ck_import_batch_source_type",
            ),
            sa.CheckConstraint(
                "status IN "
                "('PENDING', 'RUNNING', 'SUCCEEDED', 'PARTIAL_SUCCESS', 'FAILED')",
                name="ck_import_batch_status",
            ),
            sa.ForeignKeyConstraint(
                ["project_id"],
                ["projects.id"],
                name="fk_import_batch_project_id",
            ),
            sa.ForeignKeyConstraint(
                ["dataset_id"],
                ["datasets.id"],
                name="fk_import_batch_dataset_id",
            ),
            sa.ForeignKeyConstraint(
                ["file_id"],
                ["files.id"],
                name="fk_import_batch_file_id",
            ),
            sa.PrimaryKeyConstraint("import_batch_id", name="pk_import_batch"),
        )
    for name, columns in _IMPORT_BATCH_INDEXES:
        if name not in existing_indexes:
            op.create_index(name, "import_batch", columns, unique=False)


def _create_activity_record(bind) -> None:
    if "activity_record" in _existing_tables(bind):
        existing_indexes = _existing_indexes(bind, "activity_record")
    else:
        existing_indexes = set()
        op.create_table(
            "activity_record",
            sa.Column("activity_id", sa.String(length=40), nullable=False),
            sa.Column("project_id", sa.String(length=40), nullable=False),
            sa.Column("compound_id", sa.String(length=40), nullable=True),
            sa.Column("candidate_id", sa.String(length=40), nullable=True),
            sa.Column("target_id", sa.String(length=40), nullable=True),
            sa.Column("assay_name", sa.String(length=300), nullable=False),
            sa.Column("assay_type", sa.String(length=64), nullable=True),
            sa.Column("metric_code", sa.String(length=32), nullable=False),
            sa.Column("metric_name", sa.String(length=64), nullable=True),
            sa.Column("metric_value", sa.Numeric(precision=18, scale=6), nullable=False),
            sa.Column("unit", sa.String(length=32), nullable=True),
            sa.Column("relation_type", sa.String(length=8), nullable=True),
            sa.Column("result_status", sa.String(length=16), nullable=True),
            sa.Column("source_type", sa.String(length=16), nullable=False),
            sa.Column("dataset_id", sa.String(length=40), nullable=True),
            sa.Column("import_batch_id", sa.String(length=40), nullable=True),
            sa.Column("literature_id", sa.String(length=40), nullable=True),
            sa.Column("experiment_id", sa.String(length=40), nullable=True),
            sa.Column("measured_at", sa.DateTime(), nullable=True),
            sa.Column("created_by", sa.String(length=64), nullable=True),
            sa.Column(
                "created_at",
                sa.DateTime(),
                nullable=False,
                server_default=sa.text("CURRENT_TIMESTAMP"),
            ),
            sa.Column("deleted_at", sa.DateTime(), nullable=True),
            sa.CheckConstraint(
                "source_type IN ('IMPORT', 'MANUAL', 'LITERATURE', 'EXPERIMENT')",
                name="ck_activity_record_source_type",
            ),
            sa.CheckConstraint(
                "relation_type IS NULL OR relation_type IN "
                "('=', '<', '<=', '>', '>=', '~')",
                name="ck_activity_record_relation_type",
            ),
            sa.CheckConstraint(
                "result_status IS NULL OR result_status IN "
                "('VALID', 'QUALIFIED', 'INVALID')",
                name="ck_activity_record_result_status",
            ),
            sa.ForeignKeyConstraint(
                ["project_id"],
                ["projects.id"],
                name="fk_activity_record_project_id",
            ),
            sa.ForeignKeyConstraint(
                ["compound_id"],
                ["compounds.id"],
                name="fk_activity_record_compound_id",
            ),
            sa.ForeignKeyConstraint(
                ["candidate_id"],
                ["candidates.id"],
                name="fk_activity_record_candidate_id",
            ),
            sa.ForeignKeyConstraint(
                ["target_id"],
                ["targets.id"],
                name="fk_activity_record_target_id",
            ),
            sa.ForeignKeyConstraint(
                ["dataset_id"],
                ["datasets.id"],
                name="fk_activity_record_dataset_id",
            ),
            sa.ForeignKeyConstraint(
                ["import_batch_id"],
                ["import_batch.import_batch_id"],
                name="fk_activity_record_import_batch_id",
            ),
            sa.PrimaryKeyConstraint("activity_id", name="pk_activity_record"),
        )
    for name, columns in _ACTIVITY_RECORD_INDEXES:
        if name not in existing_indexes:
            op.create_index(name, "activity_record", columns, unique=False)


def _create_import_error(bind) -> None:
    if "import_error" in _existing_tables(bind):
        existing_indexes = _existing_indexes(bind, "import_error")
    else:
        existing_indexes = set()
        op.create_table(
            "import_error",
            sa.Column("import_error_id", sa.String(length=40), nullable=False),
            sa.Column("import_batch_id", sa.String(length=40), nullable=False),
            sa.Column("row_no", sa.Integer(), nullable=False),
            sa.Column("column_name", sa.String(length=128), nullable=True),
            sa.Column("error_code", sa.String(length=64), nullable=True),
            sa.Column("error_message", sa.String(length=2000), nullable=False),
            sa.Column("raw_data", sa.Text(), nullable=True),
            sa.Column(
                "created_at",
                sa.DateTime(),
                nullable=False,
                server_default=sa.text("CURRENT_TIMESTAMP"),
            ),
            sa.ForeignKeyConstraint(
                ["import_batch_id"],
                ["import_batch.import_batch_id"],
                name="fk_import_error_import_batch_id",
                ondelete="CASCADE",
            ),
            sa.PrimaryKeyConstraint("import_error_id", name="pk_import_error"),
        )
    for name, columns in _IMPORT_ERROR_INDEXES:
        if name not in existing_indexes:
            op.create_index(name, "import_error", columns, unique=False)


def upgrade() -> None:
    bind = op.get_bind()
    _create_import_batch(bind)
    _create_activity_record(bind)
    _create_import_error(bind)


def downgrade() -> None:
    if context.is_offline_mode():
        # 离线脚本无法 inspect 现有结构；按「三张表由本迁移创建」的假设输出
        # DROP，保证 ``downgrade --sql`` 也能生成完整脚本。
        op.drop_table("import_error")
        op.drop_table("activity_record")
        op.drop_table("import_batch")
        return

    bind = op.get_bind()
    existing_tables = _existing_tables(bind)
    # 外键依赖顺序：先删引用方，再删被引用方。
    if "import_error" in existing_tables:
        op.drop_table("import_error")
    if "activity_record" in existing_tables:
        op.drop_table("activity_record")
    if "import_batch" in existing_tables:
        op.drop_table("import_batch")
