"""项目间数据授权与化合物项目引用模型（DATA-01-5 / G7）。

对齐《04A-达梦8-DDL/01_create_tables.sql》的两张表：

``project_data_grant``
    项目间数据授权：源项目把自己的资源（化合物 / 候选物 / 候选集 / 靶点 /
    数据集 / 产物）以 ``READ`` / ``REFERENCE`` / ``COPY`` 权限授予目标项目，
    支持有效期与撤销。
``compound_project_ref``
    化合物在项目空间内的引用：``compounds`` 是全局去重主数据，没有
    ``project_id``；"某个分子属于某个项目"由本表表达。``visibility`` 控制
    项目内可见范围（``PRIVATE`` 仅所有者、``PROJECT`` 项目成员可见、
    ``PLATFORM`` 平台可见），软删除通过 ``deleted_at`` 表示。

跨方言口径：只使用 ``String`` / ``DateTime`` / ``Text`` 通用类型与
``CURRENT_TIMESTAMP`` 默认值，PostgreSQL、SQLite、达梦 8 均可执行；主键沿用
附件 DDL 的 ``VARCHAR(40)``，用前缀 + UUID hex 生成（``pdg_`` / ``cpr_``），
与 ``exclusion_list`` 的取号方式一致。
"""

from __future__ import annotations

import uuid

from sqlalchemy import (
    CheckConstraint,
    Column,
    DateTime,
    ForeignKey,
    Index,
    String,
    UniqueConstraint,
    text,
)
from sqlalchemy.orm import relationship

from app.common.time import utcnow
from app.database.base import Base

#: 可授权的资源类型（对应 DDL 的 ``resource_type``）。
RESOURCE_TYPE_COMPOUND = "COMPOUND"
RESOURCE_TYPE_CANDIDATE = "CANDIDATE"
RESOURCE_TYPE_CANDIDATE_SET = "CANDIDATE_SET"
RESOURCE_TYPE_TARGET = "TARGET"
RESOURCE_TYPE_DATASET = "DATASET"
RESOURCE_TYPE_ARTIFACT = "ARTIFACT"
RESOURCE_TYPES = (
    RESOURCE_TYPE_COMPOUND,
    RESOURCE_TYPE_CANDIDATE,
    RESOURCE_TYPE_CANDIDATE_SET,
    RESOURCE_TYPE_TARGET,
    RESOURCE_TYPE_DATASET,
    RESOURCE_TYPE_ARTIFACT,
)

#: 授权权限类型。
PERMISSION_TYPE_READ = "READ"
PERMISSION_TYPE_REFERENCE = "REFERENCE"
PERMISSION_TYPE_COPY = "COPY"
PERMISSION_TYPES = (
    PERMISSION_TYPE_READ,
    PERMISSION_TYPE_REFERENCE,
    PERMISSION_TYPE_COPY,
)

#: 授权生命周期状态。
GRANT_STATUS_ACTIVE = "ACTIVE"
GRANT_STATUS_REVOKED = "REVOKED"
GRANT_STATUS_EXPIRED = "EXPIRED"
GRANT_STATUSES = (
    GRANT_STATUS_ACTIVE,
    GRANT_STATUS_REVOKED,
    GRANT_STATUS_EXPIRED,
)

#: 化合物项目引用的可见范围。
VISIBILITY_PRIVATE = "PRIVATE"
VISIBILITY_PROJECT = "PROJECT"
VISIBILITY_PLATFORM = "PLATFORM"
COMPOUND_REF_VISIBILITIES = (
    VISIBILITY_PRIVATE,
    VISIBILITY_PROJECT,
    VISIBILITY_PLATFORM,
)

#: 化合物进入项目空间的来源类型。
COMPOUND_REF_SOURCE_IMPORT = "IMPORT"
COMPOUND_REF_SOURCE_DESIGN = "DESIGN"
COMPOUND_REF_SOURCE_MANUAL = "MANUAL"
COMPOUND_REF_SOURCE_GRANT = "GRANT"
COMPOUND_REF_SOURCE_EXTERNAL = "EXTERNAL"
COMPOUND_REF_SOURCE_TYPES = (
    COMPOUND_REF_SOURCE_IMPORT,
    COMPOUND_REF_SOURCE_DESIGN,
    COMPOUND_REF_SOURCE_MANUAL,
    COMPOUND_REF_SOURCE_GRANT,
    COMPOUND_REF_SOURCE_EXTERNAL,
)

GRANT_ID_PREFIX = "pdg_"
COMPOUND_PROJECT_REF_ID_PREFIX = "cpr_"


def generate_grant_id() -> str:
    """生成 40 字符以内的授权主键：``pdg_`` + 32 位 UUID hex。"""
    return f"{GRANT_ID_PREFIX}{uuid.uuid4().hex}"


def generate_compound_project_ref_id() -> str:
    """生成 40 字符以内的引用主键：``cpr_`` + 32 位 UUID hex。"""
    return f"{COMPOUND_PROJECT_REF_ID_PREFIX}{uuid.uuid4().hex}"


class ProjectDataGrant(Base):
    """项目间数据授权（DATA-01-5）。"""

    __tablename__ = "project_data_grant"
    __table_args__ = (
        CheckConstraint(
            "permission_type IN ('READ', 'REFERENCE', 'COPY')",
            name="ck_project_data_grant_permission_type",
        ),
        CheckConstraint(
            "status IN ('ACTIVE', 'REVOKED', 'EXPIRED')",
            name="ck_project_data_grant_status",
        ),
        CheckConstraint(
            "source_project_id <> target_project_id",
            name="ck_project_data_grant_distinct_projects",
        ),
        # 出站 / 入站列表都按项目过滤且按授权时间倒序翻页；两条复合索引分别覆盖
        # 两种方向，避免维护会被真前缀覆盖的单列索引。
        Index(
            "ix_project_data_grant_source_created",
            "source_project_id",
            "granted_at",
        ),
        Index(
            "ix_project_data_grant_target_created",
            "target_project_id",
            "granted_at",
        ),
        # 跨项目可见性判断：目标项目 + 资源类型 + 资源 ID 的存在性查询。
        Index(
            "ix_project_data_grant_target_resource",
            "target_project_id",
            "resource_type",
            "resource_id",
        ),
    )

    grant_id = Column(String(40), primary_key=True, default=generate_grant_id)
    source_project_id = Column(
        String(40), ForeignKey("projects.id"), nullable=False
    )
    target_project_id = Column(
        String(40), ForeignKey("projects.id"), nullable=False
    )
    resource_type = Column(String(32), nullable=False)
    resource_id = Column(String(40), nullable=False)
    permission_type = Column(
        String(16), nullable=False, default=PERMISSION_TYPE_READ, server_default="READ"
    )
    status = Column(
        String(32), nullable=False, default=GRANT_STATUS_ACTIVE, server_default="ACTIVE"
    )
    granted_by = Column(String(64), nullable=False)
    granted_at = Column(
        DateTime,
        nullable=False,
        default=utcnow,
        server_default=text("CURRENT_TIMESTAMP"),
    )
    expires_at = Column(DateTime, nullable=True)
    revoked_at = Column(DateTime, nullable=True)
    remark = Column(String(1000), nullable=True)

    source_project = relationship("Project", foreign_keys=[source_project_id])
    target_project = relationship("Project", foreign_keys=[target_project_id])

    def __repr__(self) -> str:  # pragma: no cover - 调试辅助
        return (
            f"<ProjectDataGrant {self.grant_id} "
            f"{self.source_project_id}->{self.target_project_id} "
            f"{self.resource_type}:{self.resource_id} {self.status}>"
        )


class CompoundProjectRef(Base):
    """化合物在项目空间内的引用（DATA-01-5 / G7）。"""

    __tablename__ = "compound_project_ref"
    __table_args__ = (
        UniqueConstraint(
            "project_id",
            "compound_id",
            name="uq_compound_project_ref_project_compound",
        ),
        CheckConstraint(
            "visibility IN ('PRIVATE', 'PROJECT', 'PLATFORM')",
            name="ck_compound_project_ref_visibility",
        ),
        # 项目化合物列表按创建时间倒序翻页。唯一约束 (project_id, compound_id)
        # 覆盖 ``project_id`` 单列，故不再声明单列索引（会被索引治理测试判为冗余）。
        Index(
            "ix_compound_project_ref_project_created",
            "project_id",
            "created_at",
        ),
        # 反向查询：某个化合物被哪些项目引用（可见性 / 授权校验）。
        Index("ix_compound_project_ref_compound", "compound_id"),
    )

    ref_id = Column(
        String(40), primary_key=True, default=generate_compound_project_ref_id
    )
    project_id = Column(String(40), ForeignKey("projects.id"), nullable=False)
    compound_id = Column(String(40), ForeignKey("compounds.id"), nullable=False)
    owner_user_id = Column(String(40), ForeignKey("users.id"), nullable=False)
    visibility = Column(
        String(16),
        nullable=False,
        default=VISIBILITY_PROJECT,
        server_default="PROJECT",
    )
    source_type = Column(String(32), nullable=True)
    source_id = Column(String(64), nullable=True)
    tags = Column(String(500), nullable=True)
    note = Column(String(1000), nullable=True)
    created_at = Column(
        DateTime,
        nullable=False,
        default=utcnow,
        server_default=text("CURRENT_TIMESTAMP"),
    )
    created_by = Column(String(64), nullable=True)
    deleted_at = Column(DateTime, nullable=True)

    project = relationship("Project")
    compound = relationship("Compound")
    owner = relationship("User")

    def __repr__(self) -> str:  # pragma: no cover - 调试辅助
        return (
            f"<CompoundProjectRef {self.ref_id} "
            f"project={self.project_id} compound={self.compound_id} "
            f"{self.visibility}>"
        )


__all__ = [
    "ProjectDataGrant",
    "CompoundProjectRef",
    "RESOURCE_TYPE_COMPOUND",
    "RESOURCE_TYPE_CANDIDATE",
    "RESOURCE_TYPE_CANDIDATE_SET",
    "RESOURCE_TYPE_TARGET",
    "RESOURCE_TYPE_DATASET",
    "RESOURCE_TYPE_ARTIFACT",
    "RESOURCE_TYPES",
    "PERMISSION_TYPE_READ",
    "PERMISSION_TYPE_REFERENCE",
    "PERMISSION_TYPE_COPY",
    "PERMISSION_TYPES",
    "GRANT_STATUS_ACTIVE",
    "GRANT_STATUS_REVOKED",
    "GRANT_STATUS_EXPIRED",
    "GRANT_STATUSES",
    "VISIBILITY_PRIVATE",
    "VISIBILITY_PROJECT",
    "VISIBILITY_PLATFORM",
    "COMPOUND_REF_VISIBILITIES",
    "COMPOUND_REF_SOURCE_IMPORT",
    "COMPOUND_REF_SOURCE_DESIGN",
    "COMPOUND_REF_SOURCE_MANUAL",
    "COMPOUND_REF_SOURCE_GRANT",
    "COMPOUND_REF_SOURCE_EXTERNAL",
    "COMPOUND_REF_SOURCE_TYPES",
    "generate_grant_id",
    "generate_compound_project_ref_id",
]
