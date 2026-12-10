"""预测结果「取最新」复合索引（Issue #385 / PR #373 #374 终审 P2）

Revision ID: 20261209_01
Revises: 20261207_05
Create Date: 2026-12-09

``screen_prediction_results`` 改为在库内用窗口函数取每个候选物各指标的最新值::

    ROW_NUMBER() OVER (
        PARTITION BY candidate_id, metric_code
        ORDER BY created_at DESC, result_id DESC
    )

本迁移为其补一条复合索引 ``ix_prediction_result_proj_cand_metric_created``：
``(project_id, candidate_id, metric_code, created_at)``——项目等值列在前，窗口
分区键与排序键紧随其后，库内可按索引顺序完成分区与排序。

幂等：在线模式用 ``_existing_tables`` / ``_existing_indexes`` 判断，表不存在或
索引已存在时跳过（回滚同理）；离线 ``--sql`` 模式无法 inspect，按「索引由本
迁移创建」输出完整 CREATE / DROP。只用通用 ``CREATE INDEX`` / ``DROP INDEX``，
PostgreSQL、SQLite、达梦 8 均可执行。
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import context, op


revision = "20261209_01"
down_revision = "20261207_05"
branch_labels = None
depends_on = None


TABLE_NAME = "prediction_result"
INDEX_NAME = "ix_prediction_result_proj_cand_metric_created"
INDEX_COLUMNS = ["project_id", "candidate_id", "metric_code", "created_at"]


def _existing_tables(bind) -> set[str]:
    """在线模式下读取现有表；离线 ``--sql`` 模式无法 inspect，一律视为空。"""
    if context.is_offline_mode():
        return set()
    return set(sa.inspect(bind).get_table_names())


def _existing_indexes(bind, table: str) -> set[str]:
    if context.is_offline_mode():
        return set()
    return {index["name"] for index in sa.inspect(bind).get_indexes(table)}


def upgrade() -> None:
    if context.is_offline_mode():
        op.create_index(INDEX_NAME, TABLE_NAME, INDEX_COLUMNS, unique=False)
        return

    bind = op.get_bind()
    if TABLE_NAME not in _existing_tables(bind):
        # 表由 20261207_04 创建；缺表说明是被裁剪过的历史库，不在这里兜底建表。
        return
    if INDEX_NAME in _existing_indexes(bind, TABLE_NAME):
        return
    op.create_index(INDEX_NAME, TABLE_NAME, INDEX_COLUMNS, unique=False)


def downgrade() -> None:
    if context.is_offline_mode():
        op.drop_index(INDEX_NAME, table_name=TABLE_NAME)
        return

    bind = op.get_bind()
    if TABLE_NAME not in _existing_tables(bind):
        return
    if INDEX_NAME not in _existing_indexes(bind, TABLE_NAME):
        return
    op.drop_index(INDEX_NAME, table_name=TABLE_NAME)
