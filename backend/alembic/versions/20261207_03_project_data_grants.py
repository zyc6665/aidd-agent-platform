"""项目间数据授权与化合物项目引用（DATA-01-5 / G7）

Revision ID: 20261207_03
Revises: 20261207_02
Create Date: 2026-12-07

新增两张对齐《04A-达梦8-DDL/01_create_tables.sql》的表：

* ``project_data_grant``：项目间数据授权（源项目 -> 目标项目，资源类型 /
  权限类型 / 状态 / 有效期 / 撤销）；
* ``compound_project_ref``：化合物在项目空间内的引用（可见范围、来源、
  软删除），并对 ``(project_id, compound_id)`` 建唯一约束。

跨方言口径：只使用 ``String`` / ``DateTime`` 通用类型与 ``CURRENT_TIMESTAMP``
默认值，PostgreSQL、SQLite、达梦 8 均可直接执行；不引入 JSONB / UUID / ARRAY
等 PG 专有类型。离线 ``--sql`` 模式下无法 ``inspect``，按「两张表都由本迁移
创建」输出完整 DDL / DROP。
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import context, op


revision = "20261207_03"
down_revision = "20261207_02"
branch_labels = None
depends_on = None


#: 索引清单单独维护，便于「表已存在但部分索引缺失」的重试路径补齐。
_PROJECT_DATA_GRANT_INDEXES = (
    (
        "ix_project_data_grant_source_created",
        ["source_project_id", "granted_at"],
        False,
    ),
    (
        "ix_project_data_grant_target_created",
        ["target_project_id", "granted_at"],
        False,
    ),
    (
        "ix_project_data_grant_target_resource",
        ["target_project_id", "resource_type", "resource_id"],
        False,
    ),
)
_COMPOUND_PROJECT_REF_INDEXES = (
    ("ix_compound_project_ref_project_created", ["project_id", "created_at"], False),
    ("ix_compound_project_ref_compound", ["compound_id"], False),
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


def _create_project_data_grant(bind) -> None:
    if "project_data_grant" in _existing_tables(bind):
        existing_indexes = _existing_indexes(bind, "project_data_grant")
    else:
        existing_indexes = set()
        op.create_table(
            "project_data_grant",
            sa.Column("grant_id", sa.String(length=40), nullable=False),
            sa.Column("source_project_id", sa.String(length=40), nullable=False),
            sa.Column("target_project_id", sa.String(length=40), nullable=False),
            sa.Column("resource_type", sa.String(length=32), nullable=False),
            sa.Column("resource_id", sa.String(length=40), nullable=False),
            sa.Column(
                "permission_type",
                sa.String(length=16),
                nullable=False,
                server_default="READ",
            ),
            sa.Column(
                "status",
                sa.String(length=32),
                nullable=False,
                server_default="ACTIVE",
            ),
            sa.Column("granted_by", sa.String(length=64), nullable=False),
            sa.Column(
                "granted_at",
                sa.DateTime(),
                nullable=False,
                server_default=sa.text("CURRENT_TIMESTAMP"),
            ),
            sa.Column("expires_at", sa.DateTime(), nullable=True),
            sa.Column("revoked_at", sa.DateTime(), nullable=True),
            sa.Column("remark", sa.String(length=1000), nullable=True),
            sa.CheckConstraint(
                "permission_type IN ('READ', 'REFERENCE', 'COPY')",
                name="ck_project_data_grant_permission_type",
            ),
            sa.CheckConstraint(
                "status IN ('ACTIVE', 'REVOKED', 'EXPIRED')",
                name="ck_project_data_grant_status",
            ),
            sa.CheckConstraint(
                "source_project_id <> target_project_id",
                name="ck_project_data_grant_distinct_projects",
            ),
            sa.ForeignKeyConstraint(
                ["source_project_id"],
                ["projects.id"],
                name="fk_project_data_grant_source_project_id",
            ),
            sa.ForeignKeyConstraint(
                ["target_project_id"],
                ["projects.id"],
                name="fk_project_data_grant_target_project_id",
            ),
            sa.PrimaryKeyConstraint("grant_id", name="pk_project_data_grant"),
        )
    for name, columns, unique in _PROJECT_DATA_GRANT_INDEXES:
        if name not in existing_indexes:
            op.create_index(name, "project_data_grant", columns, unique=unique)


def _create_compound_project_ref(bind) -> None:
    if "compound_project_ref" in _existing_tables(bind):
        existing_indexes = _existing_indexes(bind, "compound_project_ref")
    else:
        existing_indexes = set()
        op.create_table(
            "compound_project_ref",
            sa.Column("ref_id", sa.String(length=40), nullable=False),
            sa.Column("project_id", sa.String(length=40), nullable=False),
            sa.Column("compound_id", sa.String(length=40), nullable=False),
            sa.Column("owner_user_id", sa.String(length=40), nullable=False),
            sa.Column(
                "visibility",
                sa.String(length=16),
                nullable=False,
                server_default="PROJECT",
            ),
            sa.Column("source_type", sa.String(length=32), nullable=True),
            sa.Column("source_id", sa.String(length=64), nullable=True),
            sa.Column("tags", sa.String(length=500), nullable=True),
            sa.Column("note", sa.String(length=1000), nullable=True),
            sa.Column(
                "created_at",
                sa.DateTime(),
                nullable=False,
                server_default=sa.text("CURRENT_TIMESTAMP"),
            ),
            sa.Column("created_by", sa.String(length=64), nullable=True),
            sa.Column("deleted_at", sa.DateTime(), nullable=True),
            sa.CheckConstraint(
                "visibility IN ('PRIVATE', 'PROJECT', 'PLATFORM')",
                name="ck_compound_project_ref_visibility",
            ),
            sa.ForeignKeyConstraint(
                ["project_id"],
                ["projects.id"],
                name="fk_compound_project_ref_project_id",
            ),
            sa.ForeignKeyConstraint(
                ["compound_id"],
                ["compounds.id"],
                name="fk_compound_project_ref_compound_id",
            ),
            sa.ForeignKeyConstraint(
                ["owner_user_id"],
                ["users.id"],
                name="fk_compound_project_ref_owner_user_id",
            ),
            sa.PrimaryKeyConstraint("ref_id", name="pk_compound_project_ref"),
            sa.UniqueConstraint(
                "project_id",
                "compound_id",
                name="uq_compound_project_ref_project_compound",
            ),
        )
    for name, columns, unique in _COMPOUND_PROJECT_REF_INDEXES:
        if name not in existing_indexes:
            op.create_index(name, "compound_project_ref", columns, unique=unique)


def upgrade() -> None:
    bind = op.get_bind()
    _create_project_data_grant(bind)
    _create_compound_project_ref(bind)


def downgrade() -> None:
    if context.is_offline_mode():
        # 离线脚本无法 inspect 现有表；按「两张表都由本迁移创建」的假设
        # 输出 DROP，保证 ``downgrade --sql`` 也能生成完整脚本。
        op.drop_table("compound_project_ref")
        op.drop_table("project_data_grant")
        return

    tables = _existing_tables(op.get_bind())
    if "compound_project_ref" in tables:
        op.drop_table("compound_project_ref")
    if "project_data_grant" in tables:
        op.drop_table("project_data_grant")
