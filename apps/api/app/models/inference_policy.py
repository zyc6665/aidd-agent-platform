"""项目推理策略与推理尝试账模型（DEV12 / 设计 v2.0 推理专篇）。

新增 3 张表，沿用平台约定：String(36) 主键、UTC 时间戳、跨方言 ``PortableJSON``。

* ``model_policy_versions``：项目模型策略的不可变版本（``project_id + version``
  唯一）；仅允许 ``internal_only`` / ``external=False`` / 空外发类别。旧版本保留
  只读，新版本追加写入并记录规范化内容摘要 ``digest``。
* ``inference_attempts``：推理尝试（``project_id + request_key + attempt_no`` 唯一）；
  记录策略版本、部署、角色/上下文引用、预估与真实费用及尝试状态。
* ``inference_usage_entries``：推理费用流水（reserve/settle/release/adjust）；
  ``(attempt_id, kind)`` 唯一防重复预留/结算/释放，非空
  ``(project_id, receipt_ref, kind)`` 唯一防重复回单（逻辑层同样去重）。
"""

from __future__ import annotations

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    Column,
    ForeignKey,
    Index,
    Integer,
    String,
    UniqueConstraint,
    false,
)

from app.database.base import Base, TimestampMixin, UUIDMixin
from app.database.types import PortableJSON


class ModelPolicyVersion(Base, UUIDMixin, TimestampMixin):
    """项目推理策略版本：只接受内网处理，按项目版本不可变追加。"""

    __tablename__ = "model_policy_versions"

    project_id = Column(String(36), ForeignKey("projects.id"), nullable=False)
    version = Column(Integer, nullable=False)
    mode = Column(
        String(32),
        nullable=False,
        default="internal_only",
        server_default="internal_only",
    )
    external = Column(Boolean, nullable=False, default=False, server_default=false())
    allowed = Column(PortableJSON(), nullable=False, default=list, server_default="[]")
    preferred = Column(String(64), nullable=False)
    outbound_classes = Column(
        PortableJSON(), nullable=False, default=list, server_default="[]"
    )
    currency = Column(String(8), nullable=False)
    limit_minor = Column(Integer, nullable=False)
    grant_ref = Column(String(255), nullable=False)
    state = Column(
        String(32),
        nullable=False,
        default="published",
        server_default="published",
    )
    actor_id = Column(String(36), ForeignKey("users.id"), nullable=False)
    digest = Column(String(128), nullable=False)

    __table_args__ = (
        CheckConstraint(
            "limit_minor >= 0",
            name="ck_model_policy_versions_limit_non_negative",
        ),
        UniqueConstraint(
            "project_id",
            "version",
            name="uq_model_policy_versions_project_version",
        ),
        Index(
            "ix_model_policy_versions_project_version",
            "project_id",
            "version",
        ),
    )


class InferenceAttempt(Base, UUIDMixin, TimestampMixin):
    """一次推理尝试：业务键 + 尝试序号唯一，费用由流水账结算。"""

    __tablename__ = "inference_attempts"

    project_id = Column(String(36), ForeignKey("projects.id"), nullable=False)
    campaign_id = Column(
        String(36), ForeignKey("campaigns.id"), nullable=True
    )
    request_key = Column(String(128), nullable=False)
    attempt_no = Column(Integer, nullable=False, default=1, server_default="1")
    role_ref = Column(String(64), nullable=False)
    context_ref = Column(String(128), nullable=False)
    policy_version = Column(Integer, nullable=False)
    deployment_id = Column(String(128), nullable=False)
    model_ref = Column(String(128), nullable=True)
    data_manifest_digest = Column(String(128), nullable=True)
    status = Column(
        String(32), nullable=False, default="reserved", server_default="reserved"
    )
    external_request_id = Column(String(128), nullable=True)
    estimated_minor = Column(Integer, nullable=False)
    actual_minor = Column(Integer, nullable=True)
    currency = Column(String(8), nullable=False)

    __table_args__ = (
        CheckConstraint(
            "estimated_minor >= 0",
            name="ck_inference_attempts_estimated_non_negative",
        ),
        CheckConstraint(
            "actual_minor IS NULL OR actual_minor >= 0",
            name="ck_inference_attempts_actual_non_negative",
        ),
        UniqueConstraint(
            "project_id",
            "request_key",
            "attempt_no",
            name="uq_inference_attempts_project_request_attempt",
        ),
        Index(
            "ix_inference_attempts_project_status",
            "project_id",
            "status",
        ),
    )


class InferenceUsageEntry(Base, UUIDMixin, TimestampMixin):
    """推理费用流水：按尝试类型唯一，回单号由逻辑层与唯一约束双重去重。"""

    __tablename__ = "inference_usage_entries"

    project_id = Column(String(36), ForeignKey("projects.id"), nullable=False)
    attempt_id = Column(
        String(36),
        ForeignKey("inference_attempts.id", ondelete="CASCADE"),
        nullable=False,
    )
    currency = Column(String(8), nullable=False)
    kind = Column(String(32), nullable=False)
    units_minor = Column(Integer, nullable=False)
    receipt_ref = Column(String(128), nullable=True)
    source_event = Column(String(128), nullable=True)

    __table_args__ = (
        CheckConstraint(
            "kind IN ('reserve', 'settle', 'release', 'adjust')",
            name="ck_inference_usage_entries_kind_valid",
        ),
        CheckConstraint(
            "units_minor >= 0",
            name="ck_inference_usage_entries_units_non_negative",
        ),
        UniqueConstraint(
            "attempt_id",
            "kind",
            name="uq_inference_usage_entries_attempt_kind",
        ),
        UniqueConstraint(
            "project_id",
            "receipt_ref",
            "kind",
            name="uq_inference_usage_entries_project_receipt_kind",
        ),
        Index(
            "ix_inference_usage_entries_project_currency",
            "project_id",
            "currency",
        ),
    )


__all__ = [
    "InferenceAttempt",
    "InferenceUsageEntry",
    "ModelPolicyVersion",
]
