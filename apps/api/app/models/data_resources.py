"""Professional data resource catalog models (DATA-04 / H-02 / D-06).

本模块对齐《附件2-数据库设计方案》的 ``data_resource`` / ``data_resource_ref``
两张表，承载平台级专业研发数据资源（化合物库、蛋白库、活性库、文献库等）的
统一编目、可见性控制与项目/靶点/候选物/数据集关联。

设计口径：

- 主键沿用附件2 的 ``VARCHAR(40)``，使用前缀 + UUID hex 生成（``res_`` /
  ``ref_``），既满足 40 字符上限，也避免与平台既有 36 位 UUID 主键混淆；
- ``created_by`` 按附件2 保留为 ``VARCHAR(64)`` 且不建外键：资源目录可能由
  运维或离线导入脚本写入，不保证对应用户行存在；
- ``data_resource_ref.project_id`` 建 ``projects.id`` 外键，项目级关联的权限
  判断全部复用 ``app.services.project_access``；
- 软删除通过 ``deleted_at`` 表示；``resource_code`` 的唯一约束跨软删除行生效
  （与附件2 的唯一索引一致），软删除后不可复用同一编码；
- 表名保持附件2 的单数形式 ``data_resource`` / ``data_resource_ref``。
"""

from __future__ import annotations

import uuid

from sqlalchemy import (
    Column,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.orm import relationship

from app.common.time import utcnow
from app.database.base import Base

#: 资源类型。前 5 个来自本批需求（DATA-04）的资源口径，后 5 个来自附件2
#: 字段注释，二者合并保留以兼容既有离线数据。
RESOURCE_TYPE_COMPOUND_LIB = "COMPOUND_LIB"
RESOURCE_TYPE_PROTEIN_DB = "PROTEIN_DB"
RESOURCE_TYPE_ACTIVITY_DB = "ACTIVITY_DB"
RESOURCE_TYPE_LITERATURE_DB = "LITERATURE_DB"
RESOURCE_TYPE_OTHER = "OTHER"
RESOURCE_TYPE_DATABASE = "DATABASE"
RESOURCE_TYPE_SOFTWARE = "SOFTWARE"
RESOURCE_TYPE_DATASET = "DATASET"
RESOURCE_TYPE_KNOWLEDGE_BASE = "KNOWLEDGE_BASE"
RESOURCE_TYPE_API = "API"
RESOURCE_TYPES = (
    RESOURCE_TYPE_COMPOUND_LIB,
    RESOURCE_TYPE_PROTEIN_DB,
    RESOURCE_TYPE_ACTIVITY_DB,
    RESOURCE_TYPE_LITERATURE_DB,
    RESOURCE_TYPE_OTHER,
    RESOURCE_TYPE_DATABASE,
    RESOURCE_TYPE_SOFTWARE,
    RESOURCE_TYPE_DATASET,
    RESOURCE_TYPE_KNOWLEDGE_BASE,
    RESOURCE_TYPE_API,
)

#: 更新状态（DATA-04-2）。
RESOURCE_UPDATE_CURRENT = "CURRENT"
RESOURCE_UPDATE_UPDATING = "UPDATING"
RESOURCE_UPDATE_DEPRECATED = "DEPRECATED"
RESOURCE_UPDATE_ARCHIVED = "ARCHIVED"
RESOURCE_UPDATE_OUTDATED = "OUTDATED"
RESOURCE_UPDATE_UNKNOWN = "UNKNOWN"
RESOURCE_UPDATE_STATUSES = (
    RESOURCE_UPDATE_CURRENT,
    RESOURCE_UPDATE_UPDATING,
    RESOURCE_UPDATE_DEPRECATED,
    RESOURCE_UPDATE_ARCHIVED,
    RESOURCE_UPDATE_OUTDATED,
    RESOURCE_UPDATE_UNKNOWN,
)

#: 可见性：平台级 / 项目级 / 私有。
RESOURCE_VISIBILITY_PLATFORM = "PLATFORM"
RESOURCE_VISIBILITY_PROJECT = "PROJECT"
RESOURCE_VISIBILITY_PRIVATE = "PRIVATE"
RESOURCE_VISIBILITIES = (
    RESOURCE_VISIBILITY_PLATFORM,
    RESOURCE_VISIBILITY_PROJECT,
    RESOURCE_VISIBILITY_PRIVATE,
)

#: 资源生命周期状态。
RESOURCE_STATUS_ACTIVE = "ACTIVE"
RESOURCE_STATUS_INACTIVE = "INACTIVE"
RESOURCE_STATUS_ARCHIVED = "ARCHIVED"
RESOURCE_STATUSES = (
    RESOURCE_STATUS_ACTIVE,
    RESOURCE_STATUS_INACTIVE,
    RESOURCE_STATUS_ARCHIVED,
)

#: 关联对象类型（DATA-04-3）。
REF_TYPE_PROJECT = "PROJECT"
REF_TYPE_TARGET = "TARGET"
REF_TYPE_CANDIDATE = "CANDIDATE"
REF_TYPE_COMPOUND = "COMPOUND"
REF_TYPE_DATASET = "DATASET"
REF_TYPES = (
    REF_TYPE_PROJECT,
    REF_TYPE_TARGET,
    REF_TYPE_CANDIDATE,
    REF_TYPE_COMPOUND,
    REF_TYPE_DATASET,
)

RESOURCE_ID_PREFIX = "res_"
RESOURCE_REF_ID_PREFIX = "ref_"


def generate_resource_id() -> str:
    """生成 40 字符以内的资源主键：``res_`` + 32 位 UUID hex。"""
    return f"{RESOURCE_ID_PREFIX}{uuid.uuid4().hex}"


def generate_resource_ref_id() -> str:
    """生成 40 字符以内的资源关联主键：``ref_`` + 32 位 UUID hex。"""
    return f"{RESOURCE_REF_ID_PREFIX}{uuid.uuid4().hex}"


class DataResource(Base):
    """专业数据资源目录（DATA-04-1 / DATA-04-2）。"""

    __tablename__ = "data_resource"
    __table_args__ = (
        # 唯一约束放在 ``__table_args__``，避免 ``unique=True`` 与 Alembic
        # 显式索引产生两套同名索引来源；索引名对齐附件2 ``03_indexes.sql``。
        Index("idx_data_resource_resource_code", "resource_code", unique=True),
        Index("idx_data_resource_resource_type_status", "resource_type", "status"),
        Index("idx_data_resource_resource_name", "resource_name"),
    )

    resource_id = Column(
        String(40), primary_key=True, default=generate_resource_id
    )
    resource_code = Column(String(64), nullable=False)
    resource_name = Column(String(200), nullable=False)
    resource_type = Column(String(32), nullable=False)
    source_org = Column(String(200), nullable=True)
    source_url = Column(String(1000), nullable=True)
    description = Column(Text, nullable=True)
    resource_version = Column(String(64), nullable=True)
    update_status = Column(
        String(16),
        nullable=False,
        default=RESOURCE_UPDATE_CURRENT,
        server_default=RESOURCE_UPDATE_CURRENT,
    )
    update_frequency = Column(String(64), nullable=True)
    scope_description = Column(Text, nullable=True)
    usage_restriction = Column(Text, nullable=True)
    license_note = Column(String(1000), nullable=True)
    visibility = Column(
        String(16),
        nullable=False,
        default=RESOURCE_VISIBILITY_PLATFORM,
        server_default=RESOURCE_VISIBILITY_PLATFORM,
    )
    status = Column(
        String(32),
        nullable=False,
        default=RESOURCE_STATUS_ACTIVE,
        server_default=RESOURCE_STATUS_ACTIVE,
    )
    created_at = Column(
        DateTime,
        nullable=False,
        default=utcnow,
        server_default=text("CURRENT_TIMESTAMP"),
    )
    updated_at = Column(DateTime, nullable=True)
    created_by = Column(String(64), nullable=True)
    deleted_at = Column(DateTime, nullable=True)
    version = Column(Integer, nullable=False, default=1, server_default="1")

    refs = relationship(
        "DataResourceRef",
        back_populates="resource",
        cascade="all, delete-orphan",
    )

    def __repr__(self) -> str:  # pragma: no cover - 调试辅助
        return (
            f"<DataResource {self.resource_id} {self.resource_code!r} "
            f"{self.visibility}>"
        )


class DataResourceRef(Base):
    """数据资源与项目/靶点/候选物/化合物/数据集的关联（DATA-04-3）。"""

    __tablename__ = "data_resource_ref"
    __table_args__ = (
        UniqueConstraint(
            "resource_id",
            "ref_type",
            "ref_id",
            name="uq_data_resource_ref_resource_type_ref",
        ),
        Index("ix_data_resource_ref_project_id", "project_id"),
        Index("ix_data_resource_ref_ref_type_ref_id", "ref_type", "ref_id"),
    )

    resource_ref_id = Column(
        String(40), primary_key=True, default=generate_resource_ref_id
    )
    resource_id = Column(
        String(40),
        ForeignKey("data_resource.resource_id"),
        nullable=False,
    )
    ref_type = Column(String(16), nullable=False)
    ref_id = Column(String(40), nullable=False)
    project_id = Column(String(40), ForeignKey("projects.id"), nullable=True)
    usage_note = Column(String(1000), nullable=True)
    created_by = Column(String(64), nullable=True)
    created_at = Column(
        DateTime,
        nullable=False,
        default=utcnow,
        server_default=text("CURRENT_TIMESTAMP"),
    )

    resource = relationship("DataResource", back_populates="refs")

    def __repr__(self) -> str:  # pragma: no cover - 调试辅助
        return (
            f"<DataResourceRef {self.resource_ref_id} "
            f"{self.ref_type}:{self.ref_id}>"
        )


__all__ = [
    "DataResource",
    "DataResourceRef",
    "RESOURCE_TYPES",
    "RESOURCE_UPDATE_STATUSES",
    "RESOURCE_VISIBILITIES",
    "RESOURCE_STATUSES",
    "REF_TYPES",
    "RESOURCE_VISIBILITY_PLATFORM",
    "RESOURCE_VISIBILITY_PROJECT",
    "RESOURCE_VISIBILITY_PRIVATE",
    "REF_TYPE_PROJECT",
    "REF_TYPE_TARGET",
    "REF_TYPE_CANDIDATE",
    "REF_TYPE_COMPOUND",
    "REF_TYPE_DATASET",
    "generate_resource_id",
    "generate_resource_ref_id",
]
