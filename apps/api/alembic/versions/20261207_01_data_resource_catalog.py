"""专业数据资源目录（DATA-04 / H-02 / D-06）

Revision ID: 20261207_01
Revises: 20261202_01
Create Date: 2026-12-07

新增两张对齐《附件2-数据库设计方案》的表：

* ``data_resource``：平台级专业研发数据资源统一编目（来源、版本、更新状态、
  使用范围与限制、可见性、软删除、乐观锁）；
* ``data_resource_ref``：资源与项目/靶点/候选物/化合物/数据集的关联。

跨方言口径：只使用 ``String`` / ``Text`` / ``DateTime`` / ``Integer`` 通用类型与
``CURRENT_TIMESTAMP`` 默认值，PostgreSQL、SQLite、达梦 8 均可直接执行；不引入
JSONB / UUID / ARRAY 等 PG 专有类型。
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import context, op


revision = "20261207_01"
down_revision = "20261202_01"
branch_labels = None
depends_on = None


#: 索引清单单独维护，便于「表已存在但部分索引缺失」的重试路径补齐。
_DATA_RESOURCE_INDEXES = (
    ("idx_data_resource_resource_code", ["resource_code"], True),
    ("idx_data_resource_resource_type_status", ["resource_type", "status"], False),
    ("idx_data_resource_resource_name", ["resource_name"], False),
)
_DATA_RESOURCE_REF_INDEXES = (
    ("ix_data_resource_ref_project_id", ["project_id"], False),
    ("ix_data_resource_ref_ref_type_ref_id", ["ref_type", "ref_id"], False),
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


def _create_data_resource(bind) -> None:
    if "data_resource" in _existing_tables(bind):
        existing_indexes = _existing_indexes(bind, "data_resource")
    else:
        existing_indexes = set()
        op.create_table(
            "data_resource",
            sa.Column("resource_id", sa.String(length=40), nullable=False),
            sa.Column("resource_code", sa.String(length=64), nullable=False),
            sa.Column("resource_name", sa.String(length=200), nullable=False),
            sa.Column("resource_type", sa.String(length=32), nullable=False),
            sa.Column("source_org", sa.String(length=200), nullable=True),
            sa.Column("source_url", sa.String(length=1000), nullable=True),
            sa.Column("description", sa.Text(), nullable=True),
            sa.Column("resource_version", sa.String(length=64), nullable=True),
            sa.Column(
                "update_status",
                sa.String(length=16),
                nullable=False,
                server_default="CURRENT",
            ),
            sa.Column("update_frequency", sa.String(length=64), nullable=True),
            sa.Column("scope_description", sa.Text(), nullable=True),
            sa.Column("usage_restriction", sa.Text(), nullable=True),
            sa.Column("license_note", sa.String(length=1000), nullable=True),
            sa.Column(
                "visibility",
                sa.String(length=16),
                nullable=False,
                server_default="PLATFORM",
            ),
            sa.Column(
                "status",
                sa.String(length=32),
                nullable=False,
                server_default="ACTIVE",
            ),
            sa.Column(
                "created_at",
                sa.DateTime(),
                nullable=False,
                server_default=sa.text("CURRENT_TIMESTAMP"),
            ),
            sa.Column("updated_at", sa.DateTime(), nullable=True),
            sa.Column("created_by", sa.String(length=64), nullable=True),
            sa.Column("deleted_at", sa.DateTime(), nullable=True),
            sa.Column("version", sa.Integer(), nullable=False, server_default="1"),
            sa.PrimaryKeyConstraint("resource_id", name="pk_data_resource"),
        )
    # 表已存在（例如非事务 DDL 部分重试）时，仅补齐缺失索引，尤其是
    # ``resource_code`` 的唯一索引——缺了它唯一性会静默失效。
    for name, columns, unique in _DATA_RESOURCE_INDEXES:
        if name not in existing_indexes:
            op.create_index(name, "data_resource", columns, unique=unique)


def _create_data_resource_ref(bind) -> None:
    if "data_resource_ref" in _existing_tables(bind):
        existing_indexes = _existing_indexes(bind, "data_resource_ref")
    else:
        existing_indexes = set()
        op.create_table(
            "data_resource_ref",
            sa.Column("resource_ref_id", sa.String(length=40), nullable=False),
            sa.Column("resource_id", sa.String(length=40), nullable=False),
            sa.Column("ref_type", sa.String(length=16), nullable=False),
            sa.Column("ref_id", sa.String(length=40), nullable=False),
            sa.Column("project_id", sa.String(length=40), nullable=True),
            sa.Column("usage_note", sa.String(length=1000), nullable=True),
            sa.Column("created_by", sa.String(length=64), nullable=True),
            sa.Column(
                "created_at",
                sa.DateTime(),
                nullable=False,
                server_default=sa.text("CURRENT_TIMESTAMP"),
            ),
            sa.ForeignKeyConstraint(
                ["resource_id"],
                ["data_resource.resource_id"],
                name="fk_data_resource_ref_resource_id",
            ),
            sa.ForeignKeyConstraint(
                ["project_id"],
                ["projects.id"],
                name="fk_data_resource_ref_project_id",
            ),
            sa.PrimaryKeyConstraint("resource_ref_id", name="pk_data_resource_ref"),
            sa.UniqueConstraint(
                "resource_id",
                "ref_type",
                "ref_id",
                name="uq_data_resource_ref_resource_type_ref",
            ),
        )
    # ``resource_id`` 的查询走唯一约束 ``(resource_id, ref_type, ref_id)`` 的
    # 前导列即可，不再建单列索引，避免冗余索引被索引治理守护测试拦截。
    for name, columns, unique in _DATA_RESOURCE_REF_INDEXES:
        if name not in existing_indexes:
            op.create_index(name, "data_resource_ref", columns, unique=unique)


def upgrade() -> None:
    bind = op.get_bind()
    _create_data_resource(bind)
    _create_data_resource_ref(bind)


def downgrade() -> None:
    if context.is_offline_mode():
        # 离线脚本无法 inspect 现有表；按「两张表都由本迁移创建」的假设
        # 输出 DROP，保证 ``downgrade --sql`` 也能生成完整脚本。
        op.drop_table("data_resource_ref")
        op.drop_table("data_resource")
        return

    tables = _existing_tables(op.get_bind())
    if "data_resource_ref" in tables:
        op.drop_table("data_resource_ref")
    if "data_resource" in tables:
        op.drop_table("data_resource")
