"""专利 / 既有分子排除清单（MOL-02-7 / G2）

Revision ID: 20261207_02
Revises: 20261207_01
Create Date: 2026-12-07

新增两张对齐《04A-达梦8-DDL/01_create_tables.sql》的表：

* ``exclusion_list``：项目级专利 / 内部 / 文献既有分子排除清单（来源、默认
  Tanimoto 阈值、指纹类型、状态、软删除、乐观锁）；
* ``exclusion_item``：清单中的既有分子条目（化合物引用或结构文本、InChIKey、
  条目级阈值覆盖）。

跨方言口径：只使用 ``String`` / ``Text`` / ``DateTime`` / ``Integer`` /
``Numeric`` 通用类型与 ``CURRENT_TIMESTAMP`` 默认值，PostgreSQL、SQLite、达梦 8
均可直接执行；不引入 JSONB / UUID / ARRAY 等 PG 专有类型。
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import context, op


revision = "20261207_02"
down_revision = "20261207_01"
branch_labels = None
depends_on = None


#: 索引清单单独维护，便于「表已存在但部分索引缺失」的重试路径补齐。
_EXCLUSION_LIST_INDEXES = (
    ("ix_exclusion_list_project_created", ["project_id", "created_at"], False),
)
_EXCLUSION_ITEM_INDEXES = (
    ("ix_exclusion_item_list_created", ["exclusion_list_id", "created_at"], False),
    ("ix_exclusion_item_inchikey", ["inchikey"], False),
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


def _create_exclusion_list(bind) -> None:
    if "exclusion_list" in _existing_tables(bind):
        existing_indexes = _existing_indexes(bind, "exclusion_list")
    else:
        existing_indexes = set()
        op.create_table(
            "exclusion_list",
            sa.Column("exclusion_list_id", sa.String(length=40), nullable=False),
            sa.Column("project_id", sa.String(length=40), nullable=False),
            sa.Column("list_name", sa.String(length=200), nullable=False),
            sa.Column("description", sa.Text(), nullable=True),
            sa.Column("source_type", sa.String(length=32), nullable=True),
            sa.Column(
                "similarity_threshold",
                sa.Numeric(precision=5, scale=4),
                nullable=False,
                server_default=sa.text("0.7000"),
            ),
            sa.Column(
                "fingerprint_type",
                sa.String(length=32),
                nullable=False,
                server_default="ECFP4",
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
            sa.Column("created_by", sa.String(length=64), nullable=True),
            sa.Column("deleted_at", sa.DateTime(), nullable=True),
            sa.Column("version", sa.Integer(), nullable=False, server_default="1"),
            sa.ForeignKeyConstraint(
                ["project_id"],
                ["projects.id"],
                name="fk_exclusion_list_project_id",
            ),
            sa.PrimaryKeyConstraint("exclusion_list_id", name="pk_exclusion_list"),
        )
    for name, columns, unique in _EXCLUSION_LIST_INDEXES:
        if name not in existing_indexes:
            op.create_index(name, "exclusion_list", columns, unique=unique)


def _create_exclusion_item(bind) -> None:
    if "exclusion_item" in _existing_tables(bind):
        existing_indexes = _existing_indexes(bind, "exclusion_item")
    else:
        existing_indexes = set()
        op.create_table(
            "exclusion_item",
            sa.Column("exclusion_item_id", sa.String(length=40), nullable=False),
            sa.Column("exclusion_list_id", sa.String(length=40), nullable=False),
            sa.Column("compound_id", sa.String(length=40), nullable=True),
            sa.Column("structure_text", sa.Text(), nullable=True),
            sa.Column("inchikey", sa.String(length=27), nullable=True),
            sa.Column(
                "similarity_threshold",
                sa.Numeric(precision=5, scale=4),
                nullable=True,
            ),
            sa.Column("note", sa.String(length=500), nullable=True),
            sa.Column(
                "created_at",
                sa.DateTime(),
                nullable=False,
                server_default=sa.text("CURRENT_TIMESTAMP"),
            ),
            sa.ForeignKeyConstraint(
                ["exclusion_list_id"],
                ["exclusion_list.exclusion_list_id"],
                name="fk_exclusion_item_exclusion_list_id",
                ondelete="CASCADE",
            ),
            sa.ForeignKeyConstraint(
                ["compound_id"],
                ["compounds.id"],
                name="fk_exclusion_item_compound_id",
            ),
            sa.PrimaryKeyConstraint(
                "exclusion_item_id", name="pk_exclusion_item"
            ),
        )
    for name, columns, unique in _EXCLUSION_ITEM_INDEXES:
        if name not in existing_indexes:
            op.create_index(name, "exclusion_item", columns, unique=unique)


def upgrade() -> None:
    bind = op.get_bind()
    _create_exclusion_list(bind)
    _create_exclusion_item(bind)


def downgrade() -> None:
    if context.is_offline_mode():
        # 离线脚本无法 inspect 现有表；按「两张表都由本迁移创建」的假设
        # 输出 DROP，保证 ``downgrade --sql`` 也能生成完整脚本。
        op.drop_table("exclusion_item")
        op.drop_table("exclusion_list")
        return

    tables = _existing_tables(op.get_bind())
    if "exclusion_item" in tables:
        op.drop_table("exclusion_item")
    if "exclusion_list" in tables:
        op.drop_table("exclusion_list")
