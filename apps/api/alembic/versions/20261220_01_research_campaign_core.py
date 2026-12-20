"""Research Campaign v2.0 核心表（Wave 0 骨架）。

新增 campaigns / campaign_revisions / campaign_grants / research_branches 四张表，
对应《AIDD 总体与三阶段详细设计 v2.0》§7.1 的核心持久化对象。不修改任何既有表。

安全约束：``upgrade`` 在创建任何表之前先统一检查四张目标表；若其中任意一张已存在
（可能来自手工建表或其他分支），直接抛出 ``RuntimeError`` 要求人工确认来源，**不做
静默跳过，也不做部分创建**，避免留下半套结构并在 ``downgrade`` 时误删既有数据。
``downgrade`` 仅在表存在时按创建逆序删除，保证可安全回退。

JSONB：§7.1 指定规则/清单类字段使用 PostgreSQL ``JSONB``。迁移以
``sa.JSON().with_variant(JSONB, "postgresql")`` 声明，PostgreSQL 上生成 ``JSONB``，
SQLite 与达梦 8 仍分别编译为通用 JSON / CLOB。

Revision ID: 20261220_01
Revises: 20261210_01
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "20261220_01"
down_revision = "20261210_01"
branch_labels = None
depends_on = None

TABLE_NAMES: tuple[str, ...] = (
    "campaigns",
    "campaign_revisions",
    "campaign_grants",
    "research_branches",
)


def _json_type() -> sa.types.TypeEngine:
    """PostgreSQL 用 ``JSONB``（设计 §7.1），SQLite / 达梦沿用通用 ``JSON``。"""
    return sa.JSON().with_variant(JSONB, "postgresql")


def _existing_tables() -> set[str]:
    bind = op.get_bind()
    return set(sa.inspect(bind).get_table_names())


def upgrade() -> None:
    existing = _existing_tables()
    conflicts = sorted(name for name in TABLE_NAMES if name in existing)
    if conflicts:
        raise RuntimeError(
            "迁移 20261220_01 拒绝执行：目标表已存在 "
            f"{', '.join(conflicts)}。请人工确认这些表的来源并清理后重试；"
            "本迁移不会静默跳过或部分创建。"
        )

    op.create_table(
        "campaigns",
        sa.Column("id", sa.String(length=36), primary_key=True),
        sa.Column("project_id", sa.String(length=36), sa.ForeignKey("projects.id"), nullable=False),
        sa.Column("owner_id", sa.String(length=36), sa.ForeignKey("users.id"), nullable=False),
        sa.Column("status", sa.String(length=32), nullable=False, server_default="draft"),
        sa.Column("current_revision", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("event_seq", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("current_rec_id", sa.String(length=36), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
    )
    op.create_index("ix_campaigns_project_updated", "campaigns", ["project_id", "updated_at", "id"])

    op.create_table(
        "campaign_revisions",
        sa.Column("id", sa.String(length=36), primary_key=True),
        sa.Column(
            "campaign_id",
            sa.String(length=36),
            sa.ForeignKey("campaigns.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("parent_rev", sa.Integer(), nullable=True),
        sa.Column("goal", sa.Text(), nullable=False, server_default=""),
        sa.Column("snapshot_ref", sa.String(length=255), nullable=True),
        sa.Column("hard", _json_type(), nullable=False, server_default="{}"),
        sa.Column("preferences", _json_type(), nullable=False, server_default="{}"),
        sa.Column("plan_ref", sa.String(length=255), nullable=True),
        sa.Column("digest", sa.String(length=128), nullable=False, server_default=""),
        sa.Column("actor_id", sa.String(length=36), sa.ForeignKey("users.id"), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.UniqueConstraint("campaign_id", "revision", name="uq_campaign_revisions_campaign_revision"),
    )

    op.create_table(
        "campaign_grants",
        sa.Column("id", sa.String(length=36), primary_key=True),
        sa.Column(
            "campaign_id",
            sa.String(length=36),
            sa.ForeignKey("campaigns.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("base_revision", sa.Integer(), nullable=False),
        sa.Column("actor_id", sa.String(length=36), sa.ForeignKey("users.id"), nullable=False),
        sa.Column("scope", _json_type(), nullable=False, server_default="{}"),
        sa.Column("digest", sa.String(length=128), nullable=False, server_default=""),
        sa.Column("expires_at", sa.DateTime(), nullable=True),
        sa.Column("revoked_at", sa.DateTime(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
    )
    op.create_index("ix_campaign_grants_campaign", "campaign_grants", ["campaign_id"])

    op.create_table(
        "research_branches",
        sa.Column("id", sa.String(length=36), primary_key=True),
        sa.Column(
            "campaign_id",
            sa.String(length=36),
            sa.ForeignKey("campaigns.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("cycle", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("route", sa.String(length=64), nullable=False),
        sa.Column("instance", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("status", sa.String(length=32), nullable=False, server_default="pending"),
        sa.Column("control_epoch", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("reason", sa.Text(), nullable=True),
        sa.Column("depends_on", _json_type(), nullable=False, server_default="[]"),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.UniqueConstraint(
            "campaign_id", "revision", "cycle", "route", "instance",
            name="uq_research_branches_route_instance",
        ),
    )


def downgrade() -> None:
    """仅删除确实存在的表，按建的逆序执行，避免误删既有同名表。"""
    existing = _existing_tables()
    if "research_branches" in existing:
        op.drop_table("research_branches")
    if "campaign_grants" in existing:
        op.drop_table("campaign_grants")
    if "campaign_revisions" in existing:
        op.drop_table("campaign_revisions")
    if "campaigns" in existing:
        op.drop_table("campaigns")
