"""baseline ownership correction（归属账本修正迁移）。

背景：main 历史迁移 ``20260624_01_workflow_contract_baseline.py`` 通过
``Base.metadata.create_all(checkfirst=True)`` 预建当前 metadata 中注册的全部表
（含 Phase B 协作表与后续已设计的 Phase C 平台表），但已合入的 baseline 与
``20261220_01_research_campaign_core.py`` 不得再修改。Phase B 迁移
``20261220_02_phase_b_collaboration.py`` 依赖账本中的 baseline 归属行来区分
「baseline 预建」与「外部预建」。

本修正迁移在 A（20261220_01）之后、B（20261220_02）之前执行：
- 若归属账本表 ``arch_v2_table_ownership`` 不存在则按固定结构创建；
- 对 ``MANAGED_TABLES`` 中当前库**实际存在**的表，登记
  ``revision="20260624_01", ownership="baseline"`` 的表行与逐列行
  （``object_type="column"``，``object_name="<table>.<column>"``）；
- 不存在的表跳过，由后续迁移创建；重复执行按
  ``(revision, object_type, object_name)`` 幂等跳过。

固定受管表清单覆盖 Phase B 与后续已设计的 Phase C 表以及 ``research_branches``
与账本表本身，避免以后再修改已合入迁移。downgrade 只清理本迁移维护范围内该
revision 的 baseline 表/列行，不删除账本表本身。

Revision ID: 20261220_01a
Revises: 20261220_01
"""

from __future__ import annotations

import uuid

import sqlalchemy as sa
from alembic import op

from app.common.time import utcnow

revision = "20261220_01a"
down_revision = "20261220_01"
branch_labels = None
depends_on = None

BASELINE_REVISION = "20260624_01"
OWNERSHIP_TABLE = "arch_v2_table_ownership"
OWNERSHIP_BASELINE = "baseline"
OWNERSHIP_OBJECT_TABLE = "table"
OWNERSHIP_OBJECT_COLUMN = "column"

#: 固定受管表清单（Phase B + 已设计 Phase C + research_branches + 账本表自身）。
MANAGED_TABLES: tuple[str, ...] = (
    "branch_dependencies",
    "agent_delegations",
    "agent_deliveries",
    "agent_waitpoints",
    "wait_members",
    "review_issues",
    "plan_deltas",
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
    "research_branches",
    "arch_v2_table_ownership",
)


def _ownership_table_definition() -> sa.Table:
    """归属账本表的固定参考定义（与 20261220_02 参考结构完全一致）。"""
    metadata = sa.MetaData()
    return sa.Table(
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


def _delete_managed_baseline_rows(bind: sa.engine.Connection) -> None:
    table = _ownership_table_definition()
    rows = bind.execute(
        sa.select(table.c.object_type, table.c.object_name).where(
            table.c.revision == BASELINE_REVISION,
            table.c.ownership == OWNERSHIP_BASELINE,
        )
    ).fetchall()
    managed_set = set(MANAGED_TABLES)
    deletions: list[tuple[str, str]] = []
    for object_type, object_name in rows:
        if object_type == OWNERSHIP_OBJECT_TABLE and object_name in managed_set:
            deletions.append((object_type, object_name))
        elif object_type == OWNERSHIP_OBJECT_COLUMN and any(
            object_name.startswith(f"{table_name}.") for table_name in managed_set
        ):
            deletions.append((object_type, object_name))
    if not deletions:
        return
    bind.execute(
        sa.text(
            f"DELETE FROM {OWNERSHIP_TABLE} "
            "WHERE revision = :revision AND ownership = :ownership "
            "AND object_type = :object_type AND object_name = :object_name"
        ),
        [
            {
                "revision": BASELINE_REVISION,
                "ownership": OWNERSHIP_BASELINE,
                "object_type": object_type,
                "object_name": object_name,
            }
            for object_type, object_name in deletions
        ],
    )


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    existing_tables = set(inspector.get_table_names())
    if OWNERSHIP_TABLE not in existing_tables:
        _create_ownership_table()
        inspector = sa.inspect(bind)
        existing_tables = set(inspector.get_table_names())

    ownership_table = _ownership_table_definition()
    existing_keys = {
        (row[0], row[1])
        for row in bind.execute(
            sa.select(
                ownership_table.c.object_type,
                ownership_table.c.object_name,
            ).where(ownership_table.c.revision == BASELINE_REVISION)
        )
    }
    now = utcnow()
    rows: list[dict[str, object]] = []

    def _append_row(object_type: str, object_name: str) -> None:
        key = (object_type, object_name)
        if key in existing_keys:
            return
        existing_keys.add(key)
        rows.append(
            {
                "id": str(uuid.uuid4()),
                "revision": BASELINE_REVISION,
                "object_type": object_type,
                "object_name": object_name,
                "ownership": OWNERSHIP_BASELINE,
                "created_at": now,
                "updated_at": now,
            }
        )

    for table_name in MANAGED_TABLES:
        if table_name not in existing_tables:
            continue
        _append_row(OWNERSHIP_OBJECT_TABLE, table_name)
        for column in inspector.get_columns(table_name):
            _append_row(
                OWNERSHIP_OBJECT_COLUMN,
                f"{table_name}.{column['name']}",
            )

    if rows:
        bind.execute(ownership_table.insert(), rows)


def downgrade() -> None:
    """删除本迁移维护范围内 revision=20260624_01 的 baseline 表/列行，保留账本表。"""
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if OWNERSHIP_TABLE not in set(inspector.get_table_names()):
        return
    _delete_managed_baseline_rows(bind)
