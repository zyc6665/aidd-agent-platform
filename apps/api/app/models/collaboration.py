"""AI 协作运行时持久化模型（Phase B / 设计 v2.0 §6.1）。

新增 7 张表，均沿用平台约定：String(36) 主键、UTC 时间戳、跨方言 ``PortableJSON``。

* ``branch_dependencies``：研究分支依赖边（拒绝跨项目与环由服务层校验）。
* ``agent_delegations``：专家委派与一次尝试（``delegation_key + attempt`` 唯一）。
* ``agent_deliveries``：交付快照与可用性判定（内容只追加）。
* ``agent_waitpoints`` / ``wait_members``：等待点与成员（``turn + generation`` 唯一）。
* ``review_issues``：待复核争议与阻断范围。
* ``plan_deltas``：计划变更单（失效/复用清单、费用上界与决策）。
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
    true,
)

from app.database.base import Base, TimestampMixin, UUIDMixin
from app.database.types import PortableJSON


class BranchDependency(Base, UUIDMixin, TimestampMixin):
    """研究分支依赖：child 依赖 parent 在 required_ref 条件下满足。"""

    __tablename__ = "branch_dependencies"

    campaign_id = Column(
        String(36), ForeignKey("campaigns.id", ondelete="CASCADE"), nullable=False
    )
    parent_branch_id = Column(
        String(36), ForeignKey("research_branches.id", ondelete="CASCADE"), nullable=False
    )
    child_branch_id = Column(
        String(36), ForeignKey("research_branches.id", ondelete="CASCADE"), nullable=False
    )
    required_ref = Column(String(255), nullable=False)
    condition = Column(PortableJSON(), nullable=False, default=dict, server_default="{}")
    satisfied_by = Column(PortableJSON(), nullable=False, default=dict, server_default="{}")

    __table_args__ = (
        UniqueConstraint(
            "campaign_id",
            "parent_branch_id",
            "child_branch_id",
            "required_ref",
            name="uq_branch_dependencies_parent_child_required",
        ),
        Index(
            "ix_branch_dependencies_campaign_child",
            "campaign_id",
            "child_branch_id",
        ),
    )


class AgentDelegation(Base, UUIDMixin, TimestampMixin):
    """专家委派：同一 delegation_key 的每次尝试占一行。"""

    __tablename__ = "agent_delegations"

    campaign_id = Column(
        String(36), ForeignKey("campaigns.id", ondelete="CASCADE"), nullable=False
    )
    delegation_key = Column(String(128), nullable=False)
    attempt = Column(Integer, nullable=False, default=1, server_default="1")
    question_digest = Column(String(128), nullable=False)
    input_digest = Column(String(128), nullable=False)
    revision = Column(Integer, nullable=False)
    cycle = Column(Integer, nullable=False, default=1, server_default="1")
    branch_id = Column(String(64), nullable=False)
    control_epoch = Column(Integer, nullable=False, default=0, server_default="0")
    source_turn = Column(String(64), nullable=False)
    target_thread = Column(String(64), nullable=True)
    role = Column(String(64), nullable=False)
    role_version = Column(String(64), nullable=False)
    scope_ref = Column(String(255), nullable=False)
    deliverable = Column(String(255), nullable=False)
    deadline = Column(DateTime, nullable=True)
    question = Column(Text, nullable=False)
    input_refs = Column(PortableJSON(), nullable=False, default=list, server_default="[]")
    allowed_actions = Column(PortableJSON(), nullable=False, default=list, server_default="[]")
    grant_ref = Column(String(36), nullable=True)
    state = Column(String(32), nullable=False, default="pending", server_default="pending")

    __table_args__ = (
        UniqueConstraint(
            "delegation_key",
            "attempt",
            name="uq_agent_delegations_key_attempt",
        ),
        Index(
            "ix_agent_delegations_campaign_state",
            "campaign_id",
            "state",
        ),
    )


class AgentDelivery(Base, UUIDMixin, TimestampMixin):
    """专家交付快照：记录 digest、来源代次与是否可用于后续合并。"""

    __tablename__ = "agent_deliveries"

    campaign_id = Column(
        String(36), ForeignKey("campaigns.id", ondelete="CASCADE"), nullable=False
    )
    task = Column(String(64), nullable=False)
    digest = Column(String(128), nullable=False)
    source_epoch = Column(Integer, nullable=False, default=0, server_default="0")
    snapshot_ref = Column(String(255), nullable=True)
    usable = Column(Boolean, nullable=False, default=True, server_default=true())
    reason = Column(Text, nullable=True)
    payload = Column(PortableJSON(), nullable=True)

    __table_args__ = (
        UniqueConstraint(
            "campaign_id",
            "task",
            "digest",
            name="uq_agent_deliveries_campaign_task_digest",
        ),
        Index("ix_agent_deliveries_digest", "digest"),
    )


class AgentWaitpoint(Base, UUIDMixin, TimestampMixin):
    """持久等待点：``thread_id + turn + generation`` 唯一。"""

    __tablename__ = "agent_waitpoints"

    campaign_id = Column(
        String(36), ForeignKey("campaigns.id", ondelete="CASCADE"), nullable=False
    )
    thread_id = Column(String(64), nullable=False)
    turn = Column(String(64), nullable=False)
    generation = Column(Integer, nullable=False, default=0, server_default="0")
    policy = Column(String(64), nullable=False)
    quorum = Column(Integer, nullable=True)
    state = Column(String(32), nullable=False, default="waiting", server_default="waiting")
    deadline = Column(DateTime, nullable=True)

    __table_args__ = (
        UniqueConstraint(
            "thread_id",
            "turn",
            "generation",
            name="uq_agent_waitpoints_thread_turn_generation",
        ),
        Index(
            "ix_agent_waitpoints_campaign_state",
            "campaign_id",
            "state",
        ),
    )


class WaitMember(Base, UUIDMixin, TimestampMixin):
    """等待点成员：记录必需的子任务/交付及其状态。"""

    __tablename__ = "wait_members"

    waitpoint_id = Column(
        String(36),
        ForeignKey("agent_waitpoints.id", ondelete="CASCADE"),
        nullable=False,
    )
    task = Column(String(64), nullable=False)
    required = Column(Boolean, nullable=False, default=False, server_default=false())
    state = Column(String(32), nullable=False, default="pending", server_default="pending")

    __table_args__ = (
        UniqueConstraint(
            "waitpoint_id",
            "task",
            name="uq_wait_members_waitpoint_task",
        ),
    )


class ReviewIssue(Base, UUIDMixin, TimestampMixin):
    """待复核争议：绑定建议版本、候选引用与阻断范围。"""

    __tablename__ = "review_issues"

    campaign_id = Column(
        String(36), ForeignKey("campaigns.id", ondelete="CASCADE"), nullable=False
    )
    recommendation_id = Column(String(64), nullable=False)
    recommendation_version = Column(Integer, nullable=False)
    evidence_snapshot_id = Column(String(128), nullable=False)
    candidate_ref = Column(String(128), nullable=False)
    kind = Column(String(64), nullable=False)
    blocking_scope = Column(String(64), nullable=False)
    reason = Column(Text, nullable=True)
    filed_by = Column(String(64), nullable=True)
    refs = Column(PortableJSON(), nullable=False, default=list, server_default="[]")
    resolution_ref = Column(String(255), nullable=True)
    status = Column(String(32), nullable=False, default="open", server_default="open")

    __table_args__ = (
        Index(
            "ix_review_issues_campaign_recommendation",
            "campaign_id",
            "recommendation_id",
        ),
    )


class PlanDelta(Base, UUIDMixin, TimestampMixin):
    """计划变更单：记录受影响项、复用/失效引用、费用上界与决策。"""

    __tablename__ = "plan_deltas"

    campaign_id = Column(
        String(36), ForeignKey("campaigns.id", ondelete="CASCADE"), nullable=False
    )
    base_revision = Column(Integer, nullable=False)
    cycle = Column(Integer, nullable=False, default=1, server_default="1")
    affected = Column(PortableJSON(), nullable=False, default=list, server_default="[]")
    reuse_refs = Column(PortableJSON(), nullable=False, default=list, server_default="[]")
    invalidated_refs = Column(PortableJSON(), nullable=False, default=list, server_default="[]")
    cost_bound = Column(Integer, nullable=False, default=0, server_default="0")
    decision = Column(String(64), nullable=False, default="proposed", server_default="proposed")
    plan_digest = Column(String(128), nullable=False, default="", server_default="")
    gaps = Column(PortableJSON(), nullable=False, default=list, server_default="[]")
    decision_impact = Column(Text, nullable=True)
    stop_conditions = Column(PortableJSON(), nullable=False, default=list, server_default="[]")
    alternative_method_refs = Column(PortableJSON(), nullable=False, default=list, server_default="[]")
    authorization_ref = Column(String(255), nullable=True)

    __table_args__ = (
        Index(
            "ix_plan_deltas_campaign_base_revision",
            "campaign_id",
            "base_revision",
        ),
    )


class ArchV2TableOwnership(Base, UUIDMixin, TimestampMixin):
    """架构迁移对象归属账本：记录对象由迁移创建还是升级前已存在。"""

    __tablename__ = "arch_v2_table_ownership"

    revision = Column(String(32), nullable=False)
    object_type = Column(String(16), nullable=False)
    object_name = Column(String(255), nullable=False)
    ownership = Column(String(16), nullable=False)

    __table_args__ = (
        UniqueConstraint(
            "revision",
            "object_type",
            "object_name",
            name="uq_arch_v2_table_ownership_revision_object",
        ),
    )


__all__ = [
    "AgentDelegation",
    "AgentDelivery",
    "AgentWaitpoint",
    "ArchV2TableOwnership",
    "BranchDependency",
    "PlanDelta",
    "ReviewIssue",
    "WaitMember",
]
