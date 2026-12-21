"""Research Campaign v2.0 核心持久化模型（Wave 0 骨架）。

对齐《AIDD 总体与三阶段详细设计 v2.0》§7.1：campaigns / campaign_revisions /
campaign_grants / research_branches。仅建立骨架所需的最小列与约束，后续按 DD01
逐波扩展；其他表（线程/turn/run、预算账、事件、证据快照、建议版本等）留待后续波次。
"""

from __future__ import annotations

from sqlalchemy import (
    Boolean,
    Column,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    false,
)

from app.database.base import Base, TimestampMixin, UUIDMixin
from app.database.types import PortableJSON


class Campaign(Base, UUIDMixin, TimestampMixin):
    __tablename__ = "campaigns"

    project_id = Column(String(36), ForeignKey("projects.id"), nullable=False)
    owner_id = Column(String(36), ForeignKey("users.id"), nullable=False)
    status = Column(String(32), nullable=False, default="draft", server_default="draft")
    current_revision = Column(Integer, nullable=False, default=1, server_default="1")
    event_seq = Column(Integer, nullable=False, default=0, server_default="0")
    current_rec_id = Column(String(36), nullable=True)

    __table_args__ = (Index("ix_campaigns_project_updated", "project_id", "updated_at", "id"),)


class CampaignRevision(Base, UUIDMixin, TimestampMixin):
    __tablename__ = "campaign_revisions"

    campaign_id = Column(
        String(36), ForeignKey("campaigns.id", ondelete="CASCADE"), nullable=False
    )
    revision = Column(Integer, nullable=False)
    parent_rev = Column(Integer, nullable=True)
    goal = Column(Text, nullable=False, default="", server_default="")
    snapshot_ref = Column(String(255), nullable=True)
    hard = Column(PortableJSON(), nullable=False, default=dict)
    preferences = Column(PortableJSON(), nullable=False, default=dict)
    plan_ref = Column(String(255), nullable=True)
    digest = Column(String(128), nullable=False, default="", server_default="")
    actor_id = Column(String(36), ForeignKey("users.id"), nullable=False)

    __table_args__ = (
        UniqueConstraint(
            "campaign_id", "revision", name="uq_campaign_revisions_campaign_revision"
        ),
    )


class CampaignGrant(Base, UUIDMixin, TimestampMixin):
    __tablename__ = "campaign_grants"

    campaign_id = Column(
        String(36), ForeignKey("campaigns.id", ondelete="CASCADE"), nullable=False
    )
    base_revision = Column(Integer, nullable=False)
    actor_id = Column(String(36), ForeignKey("users.id"), nullable=False)
    scope = Column(PortableJSON(), nullable=False, default=dict)
    digest = Column(String(128), nullable=False, default="", server_default="")
    expires_at = Column(DateTime, nullable=True)
    revoked_at = Column(DateTime, nullable=True)

    __table_args__ = (Index("ix_campaign_grants_campaign", "campaign_id"),)


class ResearchBranch(Base, UUIDMixin, TimestampMixin):
    __tablename__ = "research_branches"

    campaign_id = Column(
        String(36), ForeignKey("campaigns.id", ondelete="CASCADE"), nullable=False
    )
    revision = Column(Integer, nullable=False)
    cycle = Column(Integer, nullable=False, default=1, server_default="1")
    route = Column(String(64), nullable=False)
    instance = Column(Integer, nullable=False, default=0, server_default="0")
    status = Column(String(32), nullable=False, default="pending", server_default="pending")
    control_epoch = Column(Integer, nullable=False, default=0, server_default="0")
    controller = Column(String(64), nullable=True)
    paused = Column(Boolean, nullable=False, default=False, server_default=false())
    required = Column(Boolean, nullable=False, default=False, server_default=false())
    input_digest = Column(String(128), nullable=True)
    route_state = Column(PortableJSON(), nullable=False, default=dict)
    reason = Column(Text, nullable=True)
    depends_on = Column(PortableJSON(), nullable=False, default=list)

    __table_args__ = (
        UniqueConstraint(
            "campaign_id", "revision", "cycle", "route", "instance",
            name="uq_research_branches_route_instance",
        ),
    )


__all__ = ["Campaign", "CampaignRevision", "CampaignGrant", "ResearchBranch"]
