"""Research Campaign v2.0 核心表（Wave 0 骨架）。

新增 campaigns / campaign_revisions / campaign_grants / research_branches 四张表，
对应《AIDD 总体与三阶段详细设计 v2.0》§7.1 的核心持久化对象。不修改任何既有表；
``downgrade`` 逆序删表即可完全回退。

Revision ID: 20261220_01
Revises: 20261210_01
"""

import sqlalchemy as sa
from alembic import op

revision = "20261220_01"
down_revision = "20261210_01"
branch_labels = None
depends_on = None


def _existing_tables() -> set[str]:
    bind = op.get_bind()
    return set(sa.inspect(bind).get_table_names())


def upgrade() -> None:
    existing = _existing_tables()

    if "campaigns" not in existing:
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

    if "campaign_revisions" not in existing:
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
            sa.Column("hard", sa.JSON(), nullable=False, server_default="{}"),
            sa.Column("preferences", sa.JSON(), nullable=False, server_default="{}"),
            sa.Column("plan_ref", sa.String(length=255), nullable=True),
            sa.Column("digest", sa.String(length=128), nullable=False, server_default=""),
            sa.Column("actor_id", sa.String(length=36), sa.ForeignKey("users.id"), nullable=False),
            sa.Column("created_at", sa.DateTime(), nullable=False),
            sa.Column("updated_at", sa.DateTime(), nullable=False),
            sa.UniqueConstraint("campaign_id", "revision", name="uq_campaign_revisions_campaign_revision"),
        )

    if "campaign_grants" not in existing:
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
            sa.Column("scope", sa.JSON(), nullable=False, server_default="{}"),
            sa.Column("digest", sa.String(length=128), nullable=False, server_default=""),
            sa.Column("expires_at", sa.DateTime(), nullable=True),
            sa.Column("revoked_at", sa.DateTime(), nullable=True),
            sa.Column("created_at", sa.DateTime(), nullable=False),
            sa.Column("updated_at", sa.DateTime(), nullable=False),
        )
        op.create_index("ix_campaign_grants_campaign", "campaign_grants", ["campaign_id"])

    if "research_branches" not in existing:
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
            sa.Column("depends_on", sa.JSON(), nullable=False, server_default="[]"),
            sa.Column("created_at", sa.DateTime(), nullable=False),
            sa.Column("updated_at", sa.DateTime(), nullable=False),
            sa.UniqueConstraint(
                "campaign_id", "revision", "cycle", "route", "instance",
                name="uq_research_branches_route_instance",
            ),
        )


def downgrade() -> None:
    existing = _existing_tables()
    if "research_branches" in existing:
        op.drop_table("research_branches")
    if "campaign_grants" in existing:
        op.drop_table("campaign_grants")
    if "campaign_revisions" in existing:
        op.drop_table("campaign_revisions")
    if "campaigns" in existing:
        op.drop_table("campaigns")
