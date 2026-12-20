"""Phase C 平台集成持久化模型（设计 v2.0 §3.1/§4.1/§5.1/§6.1/§7）。

新增 11 张表，沿用平台约定：String(36) 主键、UTC 时间戳、跨方言 ``PortableJSON``。

* ``analysis_specs`` / ``analysis_attempts``：隔离分析的不可变规格与受控尝试。
* ``method_versions`` / ``release_manifests``：方法版本与发布配置清单（不可变版本）。
* ``project_memories`` / ``memory_edges``：项目记忆与来源反向索引。
* ``model_deployments`` / ``model_routes``：模型部署登记与项目路由偏好。
* ``sim_events`` / ``sim_heads`` / ``sim_impacts``：隔离回流模拟事件、当前头与影响清单。
"""

from __future__ import annotations

from sqlalchemy import (
    Column,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
)

from app.database.base import Base, TimestampMixin, UUIDMixin
from app.database.types import PortableJSON


class AnalysisSpec(Base, UUIDMixin, TimestampMixin):
    """AnalysisSpec@1：固定代码、镜像、输入、限额与输出要求的分析规格。"""

    __tablename__ = "analysis_specs"

    campaign_id = Column(
        String(36), ForeignKey("campaigns.id", ondelete="CASCADE"), nullable=False
    )
    revision = Column(Integer, nullable=False, default=1, server_default="1")
    branch_id = Column(String(64), nullable=False)
    grant_ref = Column(String(64), nullable=True)
    input_refs = Column(PortableJSON(), nullable=False, default=list, server_default="[]")
    code_ref = Column(String(255), nullable=False)
    code_digest = Column(String(128), nullable=False)
    image_digest = Column(String(128), nullable=False)
    entrypoint_id = Column(String(128), nullable=False)
    cpu_seconds = Column(Integer, nullable=False, default=0, server_default="0")
    memory_mib = Column(Integer, nullable=False, default=0, server_default="0")
    wall_seconds = Column(Integer, nullable=False, default=0, server_default="0")
    output_mib = Column(Integer, nullable=False, default=0, server_default="0")
    pids = Column(Integer, nullable=False, default=0, server_default="0")
    network = Column(String(32), nullable=False, default="disabled", server_default="disabled")
    input_mode = Column(
        String(32), nullable=False, default="read_only", server_default="read_only"
    )
    output_slot = Column(String(128), nullable=False)
    output_schema_ref = Column(String(255), nullable=False)
    checks = Column(PortableJSON(), nullable=False, default=list, server_default="[]")
    purpose = Column(Text, nullable=False)
    parent_analysis_ref = Column(String(255), nullable=True)

    __table_args__ = (
        Index("ix_analysis_specs_campaign_revision", "campaign_id", "revision"),
    )


class AnalysisAttempt(Base, UUIDMixin, TimestampMixin):
    """一次隔离分析尝试；spec + attempt 唯一，关联唯一执行意图。"""

    __tablename__ = "analysis_attempts"

    campaign_id = Column(
        String(36), ForeignKey("campaigns.id", ondelete="CASCADE"), nullable=False
    )
    spec_id = Column(
        String(36), ForeignKey("analysis_specs.id", ondelete="CASCADE"), nullable=False
    )
    attempt = Column(Integer, nullable=False, default=1, server_default="1")
    state = Column(String(32), nullable=False, default="proposed", server_default="proposed")
    execution_intent_id = Column(String(36), nullable=True)
    preview_ref = Column(String(255), nullable=True)
    digest = Column(String(128), nullable=False, default="", server_default="")
    cost_units = Column(Integer, nullable=False, default=0, server_default="0")
    output_status = Column(
        String(32), nullable=False, default="pending", server_default="pending"
    )
    verified_artifact_ref = Column(String(255), nullable=True)
    failure_reason = Column(Text, nullable=True)

    __table_args__ = (
        UniqueConstraint(
            "spec_id", "attempt", name="uq_analysis_attempts_spec_attempt"
        ),
        UniqueConstraint(
            "execution_intent_id",
            name="uq_analysis_attempts_execution_intent",
        ),
        Index("ix_analysis_attempts_campaign_state", "campaign_id", "state"),
    )


class MethodVersion(Base, UUIDMixin, TimestampMixin):
    """方法版本：draft / checked / published / deprecated / revoked，按名称与版本唯一。"""

    __tablename__ = "method_versions"

    project_id = Column(String(36), ForeignKey("projects.id"), nullable=True)
    name = Column(String(128), nullable=False)
    version = Column(String(64), nullable=False)
    status = Column(String(32), nullable=False, default="draft", server_default="draft")
    content_digest = Column(String(128), nullable=False)
    manifest_ref = Column(String(255), nullable=True)
    dependencies = Column(PortableJSON(), nullable=False, default=list, server_default="[]")
    owner = Column(String(64), nullable=True)

    __table_args__ = (
        UniqueConstraint("name", "version", name="uq_method_versions_name_version"),
        Index("ix_method_versions_project_status", "project_id", "status"),
    )


class ReleaseManifest(Base, UUIDMixin, TimestampMixin):
    """固定发布配置清单：模型/模板/角色版本、工具签名、方法版本与策略范围。"""

    __tablename__ = "release_manifests"

    project_id = Column(String(36), ForeignKey("projects.id"), nullable=False)
    manifest_ref = Column(String(128), nullable=False)
    version = Column(Integer, nullable=False, default=1, server_default="1")
    digest = Column(String(128), nullable=False)
    status = Column(String(32), nullable=False, default="draft", server_default="draft")
    model_version = Column(String(64), nullable=True)
    template_version = Column(String(64), nullable=True)
    role_version = Column(String(64), nullable=True)
    tool_signatures = Column(
        PortableJSON(), nullable=False, default=list, server_default="[]"
    )
    method_versions = Column(
        PortableJSON(), nullable=False, default=list, server_default="[]"
    )
    policy_version = Column(Integer, nullable=False, default=1, server_default="1")
    data_residency = Column(String(64), nullable=True)
    runtime_config_digest = Column(String(128), nullable=True)
    previous_id = Column(String(36), nullable=True)
    created_by = Column(String(64), nullable=True)

    __table_args__ = (
        UniqueConstraint(
            "project_id",
            "manifest_ref",
            "version",
            name="uq_release_manifests_project_ref_version",
        ),
        Index("ix_release_manifests_project_status", "project_id", "status"),
    )


class ProjectMemory(Base, UUIDMixin, TimestampMixin):
    """项目记忆：只看追加版本与有效期，不覆盖既有事实。"""

    __tablename__ = "project_memories"

    project_id = Column(String(36), ForeignKey("projects.id"), nullable=False)
    kind = Column(String(32), nullable=False)
    subject_ref = Column(String(255), nullable=False)
    claim = Column(Text, nullable=False)
    source_ref = Column(String(255), nullable=False)
    source_version = Column(String(128), nullable=False)
    visibility = Column(
        String(32), nullable=False, default="project", server_default="project"
    )
    valid_from = Column(DateTime, nullable=False)
    valid_to = Column(DateTime, nullable=True)
    recorded_at = Column(DateTime, nullable=False)
    supersedes = Column(String(36), nullable=True)
    status = Column(String(32), nullable=False, default="proposed", server_default="proposed")
    confirmed_by = Column(String(64), nullable=True)

    __table_args__ = (
        Index("ix_project_memories_project_subject", "project_id", "subject_ref"),
        Index("ix_project_memories_project_kind", "project_id", "kind"),
        Index(
            "ix_project_memories_project_validity",
            "project_id",
            "valid_from",
            "valid_to",
        ),
    )


class MemoryEdge(Base, UUIDMixin, TimestampMixin):
    """记忆与来源版本的反向索引边。"""

    __tablename__ = "memory_edges"

    project_id = Column(String(36), ForeignKey("projects.id"), nullable=False)
    memory_id = Column(
        String(36),
        ForeignKey("project_memories.id", ondelete="CASCADE"),
        nullable=False,
    )
    source_ref = Column(String(255), nullable=False)
    source_version = Column(String(128), nullable=False)
    edge_kind = Column(String(32), nullable=False)

    __table_args__ = (
        UniqueConstraint(
            "memory_id",
            "source_ref",
            "source_version",
            "edge_kind",
            name="uq_memory_edges_memory_source_version_kind",
        ),
        Index("ix_memory_edges_project_memory", "project_id", "memory_id"),
    )


class ModelDeployment(Base, UUIDMixin, TimestampMixin):
    """模型部署清单；credentials_ref 仅逻辑引用服务端机密，不存密钥。"""

    __tablename__ = "model_deployments"

    project_id = Column(String(36), ForeignKey("projects.id"), nullable=True)
    deployment_id = Column(String(128), nullable=False)
    provider_ref = Column(String(128), nullable=False)
    model_id = Column(String(128), nullable=False)
    model_version = Column(String(64), nullable=False)
    quantization = Column(String(32), nullable=True)
    endpoint_ref = Column(String(255), nullable=False)
    residency = Column(String(64), nullable=False)
    interfaces = Column(
        PortableJSON(), nullable=False, default=list, server_default="[]"
    )
    concurrency = Column(Integer, nullable=False, default=1, server_default="1")
    queue_limit = Column(Integer, nullable=False, default=0, server_default="0")
    status = Column(String(32), nullable=False, default="active", server_default="active")
    credentials_ref = Column(String(255), nullable=True)
    policy_version = Column(Integer, nullable=False, default=1, server_default="1")

    __table_args__ = (
        UniqueConstraint(
            "deployment_id", name="uq_model_deployments_deployment_id"
        ),
        Index("ix_model_deployments_project_status", "project_id", "status"),
    )


class ModelRoute(Base, UUIDMixin, TimestampMixin):
    """项目模型路由偏好与回退序列。"""

    __tablename__ = "model_routes"

    project_id = Column(String(36), ForeignKey("projects.id"), nullable=False)
    subject_ref = Column(String(128), nullable=False)
    preference = Column(String(128), nullable=False)
    fallback = Column(PortableJSON(), nullable=False, default=list, server_default="[]")
    policy_version = Column(Integer, nullable=False, default=1, server_default="1")
    active_from = Column(DateTime, nullable=False)

    __table_args__ = (
        Index("ix_model_routes_project_subject", "project_id", "subject_ref"),
    )


class SimEvent(Base, UUIDMixin, TimestampMixin):
    """隔离回流模拟事件：仅来自 SIMULATOR 的独立命名空间，历史只追加。"""

    __tablename__ = "sim_events"

    project_id = Column(String(36), nullable=False)
    kind = Column(String(64), nullable=False)
    op = Column(String(16), nullable=False)
    source_system = Column(String(64), nullable=False)
    record_id = Column(String(128), nullable=False)
    event_id = Column(String(128), nullable=False)
    revision = Column(Integer, nullable=False, default=1, server_default="1")
    previous_event_id = Column(String(128), nullable=True)
    reason = Column(Text, nullable=False)
    measurement = Column(PortableJSON(), nullable=True)
    status = Column(String(32), nullable=False, default="pending", server_default="pending")
    received_at = Column(DateTime, nullable=False)

    __table_args__ = (
        UniqueConstraint(
            "source_system", "event_id", name="uq_sim_events_source_event"
        ),
        Index(
            "ix_sim_events_project_record_revision",
            "project_id",
            "record_id",
            "revision",
        ),
    )


class SimHead(Base, UUIDMixin, TimestampMixin):
    """模拟记录当前头：按项目/来源系统/记录唯一。"""

    __tablename__ = "sim_heads"

    project_id = Column(String(36), nullable=False)
    source_system = Column(String(64), nullable=False)
    record_id = Column(String(128), nullable=False)
    current_event_id = Column(String(128), nullable=False)
    current_revision = Column(Integer, nullable=False, default=0, server_default="0")
    status = Column(String(32), nullable=False, default="pending", server_default="pending")

    __table_args__ = (
        UniqueConstraint(
            "project_id",
            "source_system",
            "record_id",
            name="uq_sim_heads_project_source_record",
        ),
    )


class SimImpact(Base, UUIDMixin, TimestampMixin):
    """模拟修订影响清单：仅产生模拟回执、有效记录与影响引用。"""

    __tablename__ = "sim_impacts"

    project_id = Column(String(36), nullable=False)
    campaign_id = Column(String(36), ForeignKey("campaigns.id"), nullable=True)
    sim_event_id = Column(
        String(36), ForeignKey("sim_events.id", ondelete="CASCADE"), nullable=False
    )
    impact_type = Column(String(64), nullable=False)
    affected_ref = Column(String(255), nullable=False)
    detail = Column(PortableJSON(), nullable=False, default=dict, server_default="{}")

    __table_args__ = (
        Index("ix_sim_impacts_project_campaign", "project_id", "campaign_id"),
    )


__all__ = [
    "AnalysisAttempt",
    "AnalysisSpec",
    "MemoryEdge",
    "MethodVersion",
    "ModelDeployment",
    "ModelRoute",
    "ProjectMemory",
    "ReleaseManifest",
    "SimEvent",
    "SimHead",
    "SimImpact",
]
