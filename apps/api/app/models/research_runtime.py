"""研究运行时持久化模型（DEV05 / 设计 v2.0 §6.2/§6.3/§6.4/§7.1）。

新增 4 张表，沿用平台约定：String(36) 主键、UTC 时间戳、跨方言 ``PortableJSON``。

* ``campaign_events``：按 Campaign 单调递增序号的事件流（心跳不占序号）。
* ``execution_intents``：可恢复执行意图；``business_key`` 唯一，是业务恢复键，
  非空 ``workflow_run_id`` 唯一（不建到既有 workflow 表的外键，避免循环依赖）。
* ``budget_accounts``：按授权与资源隔离的预算账户（``limit/reserved/spent`` 非负）。
* ``budget_entries``：预算流水（reserve/release/settle/adjust），
  ``（intent_id, resource, kind）`` 唯一，防止重复预留与重复结算。
"""

from __future__ import annotations

from sqlalchemy import (
    CheckConstraint,
    Column,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    UniqueConstraint,
)

from app.database.base import Base, TimestampMixin, UUIDMixin
from app.database.types import PortableJSON


class CampaignEvent(Base, UUIDMixin, TimestampMixin):
    """Campaign 持久事件；同一 Campaign 内 ``seq`` 唯一且单调递增。"""

    __tablename__ = "campaign_events"

    campaign_id = Column(
        String(36), ForeignKey("campaigns.id", ondelete="CASCADE"), nullable=False
    )
    seq = Column(Integer, nullable=False)
    revision = Column(Integer, nullable=False)
    type = Column(String(64), nullable=False)
    at = Column(DateTime, nullable=False)
    correlation_id = Column(String(64), nullable=False, default="")
    data = Column(PortableJSON(), nullable=False, default=dict, server_default="{}")

    __table_args__ = (
        UniqueConstraint(
            "campaign_id", "seq", name="uq_campaign_events_campaign_seq"
        ),
        Index("ix_campaign_events_campaign_seq", "campaign_id", "seq"),
    )


class ExecutionIntent(Base, UUIDMixin, TimestampMixin):
    """执行意图：业务尝试唯一（``business_key``），恢复按业务键找回同一意图。"""

    __tablename__ = "execution_intents"

    campaign_id = Column(
        String(36), ForeignKey("campaigns.id", ondelete="CASCADE"), nullable=False
    )
    grant_id = Column(
        String(36), ForeignKey("campaign_grants.id"), nullable=False
    )
    branch_id = Column(String(64), nullable=True)
    plan_digest = Column(String(128), nullable=False)
    step_key = Column(String(128), nullable=False)
    attempt = Column(Integer, nullable=False, default=1, server_default="1")
    business_key = Column(String(191), nullable=False)
    state = Column(
        String(32), nullable=False, default="reserved", server_default="reserved"
    )
    cancel_state = Column(String(32), nullable=True)
    workflow_run_id = Column(String(36), nullable=True)
    backend_ref = Column(String(255), nullable=True)
    resource = Column(
        String(64), nullable=False, default="compute_units", server_default="compute_units"
    )
    reserved_units = Column(Integer, nullable=False, default=0, server_default="0")

    __table_args__ = (
        UniqueConstraint(
            "business_key", name="uq_execution_intents_business_key"
        ),
        UniqueConstraint(
            "workflow_run_id", name="uq_execution_intents_workflow_run_id"
        ),
        Index("ix_execution_intents_campaign_state", "campaign_id", "state"),
    )


class BudgetAccount(Base, UUIDMixin, TimestampMixin):
    """预算账户：按授权与资源独立维护 limit / reserved / spent，三者均非负。"""

    __tablename__ = "budget_accounts"

    grant_id = Column(
        String(36),
        ForeignKey("campaign_grants.id", ondelete="CASCADE"),
        nullable=False,
    )
    resource = Column(
        String(64), nullable=False, default="compute_units", server_default="compute_units"
    )
    unit = Column(String(32), nullable=True)
    limit = Column(Integer, nullable=False, default=0, server_default="0")
    reserved = Column(Integer, nullable=False, default=0, server_default="0")
    spent = Column(Integer, nullable=False, default=0, server_default="0")

    __table_args__ = (
        CheckConstraint('"limit" >= 0', name="ck_budget_accounts_limit_non_negative"),
        CheckConstraint(
            "reserved >= 0", name="ck_budget_accounts_reserved_non_negative"
        ),
        CheckConstraint("spent >= 0", name="ck_budget_accounts_spent_non_negative"),
        UniqueConstraint(
            "grant_id", "resource", name="uq_budget_accounts_grant_resource"
        ),
    )


class BudgetEntry(Base, UUIDMixin, TimestampMixin):
    """预算流水：意图 + 资源 + 类型唯一，保证同一意图只预留/结算一次。"""

    __tablename__ = "budget_entries"

    account_id = Column(
        String(36),
        ForeignKey("budget_accounts.id", ondelete="CASCADE"),
        nullable=False,
    )
    intent_id = Column(
        String(36), ForeignKey("execution_intents.id"), nullable=True
    )
    resource = Column(String(64), nullable=False)
    kind = Column(String(32), nullable=False)
    units = Column(Integer, nullable=False)
    source_event = Column(String(128), nullable=True)

    __table_args__ = (
        CheckConstraint(
            "kind IN ('reserve', 'release', 'settle', 'adjust')",
            name="ck_budget_entries_kind_valid",
        ),
        CheckConstraint("units >= 0", name="ck_budget_entries_units_non_negative"),
        UniqueConstraint(
            "intent_id",
            "resource",
            "kind",
            name="uq_budget_entries_intent_resource_kind",
        ),
        Index("ix_budget_entries_account_resource", "account_id", "resource"),
    )


__all__ = [
    "BudgetAccount",
    "BudgetEntry",
    "CampaignEvent",
    "ExecutionIntent",
]
