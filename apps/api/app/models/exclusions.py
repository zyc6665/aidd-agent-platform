"""专利 / 既有分子排除清单模型（MOL-02-7 / G2）。

对齐《04A-达梦8-DDL/01_create_tables.sql》的 ``exclusion_list`` /
``exclusion_item`` 两张表：项目内维护「不得再次出现」的既有分子集合，用于在
分子设计与筛选结果中按结构相似度剔除专利或内部已有化合物。

设计口径：

- 主键沿用附件 DDL 的 ``VARCHAR(40)``，使用前缀 + UUID hex 生成（``exl_`` /
  ``exi_``），既满足 40 字符上限，也避免与平台 36 位 UUID 主键混淆；
- ``exclusion_list.project_id`` 建 ``projects.id`` 外键，权限判断全部复用
  :mod:`app.services.project_access`；
- ``exclusion_item.exclusion_list_id`` 的数据库外键带 ``ON DELETE CASCADE``，
  同时领域删除路径仍显式先删子行再删主行（SQLite 默认不强制外键，显式清理
  与仓库其它模块口径一致）；
- 软删除通过 ``exclusion_list.deleted_at`` 表示，软删除后对客户端表现为 404；
- ``exclusion_list.version`` 是乐观锁版本号，PATCH 以 ``WHERE version = ?``
  做条件更新；
- ``similarity_threshold`` 用 ``Numeric(5, 4)``（范围 0.0 ~ 1.0，4 位小数），
  在 PostgreSQL / SQLite / DM8 上语义一致，不使用 PG 专有类型。
"""

from __future__ import annotations

import uuid
from decimal import Decimal

from sqlalchemy import (
    Column,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    String,
    Text,
    text,
)
from sqlalchemy.orm import relationship

from app.common.time import utcnow
from app.database.base import Base

#: 排除清单来源类型。
SOURCE_TYPE_PATENT = "PATENT"
SOURCE_TYPE_INTERNAL = "INTERNAL"
SOURCE_TYPE_LITERATURE = "LITERATURE"
SOURCE_TYPE_MANUAL = "MANUAL"
EXCLUSION_SOURCE_TYPES = (
    SOURCE_TYPE_PATENT,
    SOURCE_TYPE_INTERNAL,
    SOURCE_TYPE_LITERATURE,
    SOURCE_TYPE_MANUAL,
)

#: 排除清单生命周期状态。
EXCLUSION_STATUS_ACTIVE = "ACTIVE"
EXCLUSION_STATUS_INACTIVE = "INACTIVE"
EXCLUSION_STATUS_ARCHIVED = "ARCHIVED"
EXCLUSION_STATUSES = (
    EXCLUSION_STATUS_ACTIVE,
    EXCLUSION_STATUS_INACTIVE,
    EXCLUSION_STATUS_ARCHIVED,
)

#: 结构指纹类型，与 :mod:`app.chemistry.molecule_properties` 的实现一致。
FINGERPRINT_TYPE_ECFP4 = "ECFP4"
FINGERPRINT_TYPE_MACCS = "MACCS"
EXCLUSION_FINGERPRINT_TYPES = (
    FINGERPRINT_TYPE_ECFP4,
    FINGERPRINT_TYPE_MACCS,
)

#: 默认 Tanimoto 相似度阈值（DDL ``DEFAULT 0.7000``）。
DEFAULT_SIMILARITY_THRESHOLD = Decimal("0.7000")

EXCLUSION_LIST_ID_PREFIX = "exl_"
EXCLUSION_ITEM_ID_PREFIX = "exi_"


def generate_exclusion_list_id() -> str:
    """生成 40 字符以内的清单主键：``exl_`` + 32 位 UUID hex。"""
    return f"{EXCLUSION_LIST_ID_PREFIX}{uuid.uuid4().hex}"


def generate_exclusion_item_id() -> str:
    """生成 40 字符以内的条目主键：``exi_`` + 32 位 UUID hex。"""
    return f"{EXCLUSION_ITEM_ID_PREFIX}{uuid.uuid4().hex}"


class ExclusionList(Base):
    """项目级专利 / 既有分子排除清单（MOL-02-7）。"""

    __tablename__ = "exclusion_list"
    __table_args__ = (
        # 项目列表按 ``project_id`` 等值 + ``created_at`` 排序翻页，单列
        # ``project_id`` 会被本复合索引真前缀覆盖（索引治理守护测试会拦截），
        # 因此只声明复合索引。
        Index("ix_exclusion_list_project_created", "project_id", "created_at"),
    )

    exclusion_list_id = Column(
        String(40), primary_key=True, default=generate_exclusion_list_id
    )
    project_id = Column(
        String(40), ForeignKey("projects.id"), nullable=False
    )
    list_name = Column(String(200), nullable=False)
    description = Column(Text, nullable=True)
    source_type = Column(String(32), nullable=True)
    similarity_threshold = Column(
        Numeric(5, 4),
        nullable=False,
        default=DEFAULT_SIMILARITY_THRESHOLD,
        server_default=text("0.7000"),
    )
    fingerprint_type = Column(
        String(32),
        nullable=False,
        default=FINGERPRINT_TYPE_ECFP4,
        server_default=FINGERPRINT_TYPE_ECFP4,
    )
    status = Column(
        String(32),
        nullable=False,
        default=EXCLUSION_STATUS_ACTIVE,
        server_default=EXCLUSION_STATUS_ACTIVE,
    )
    created_at = Column(
        DateTime,
        nullable=False,
        default=utcnow,
        server_default=text("CURRENT_TIMESTAMP"),
    )
    created_by = Column(String(64), nullable=True)
    deleted_at = Column(DateTime, nullable=True)
    version = Column(Integer, nullable=False, default=1, server_default="1")

    items = relationship(
        "ExclusionItem",
        back_populates="exclusion_list",
        cascade="all, delete-orphan",
    )

    def __repr__(self) -> str:  # pragma: no cover - 调试辅助
        return (
            f"<ExclusionList {self.exclusion_list_id} "
            f"{self.list_name!r} project={self.project_id}>"
        )


class ExclusionItem(Base):
    """排除清单中的单个既有分子条目。"""

    __tablename__ = "exclusion_item"
    __table_args__ = (
        # 条目列表按清单等值 + ``created_at`` 排序翻页；同列表的单列索引会被
        # 复合索引真前缀覆盖，因此只保留复合索引。
        Index("ix_exclusion_item_list_created", "exclusion_list_id", "created_at"),
        # RDKit 解析成功时用于按 InChIKey 快速匹配 / 去重查询。
        Index("ix_exclusion_item_inchikey", "inchikey"),
    )

    exclusion_item_id = Column(
        String(40), primary_key=True, default=generate_exclusion_item_id
    )
    exclusion_list_id = Column(
        String(40),
        ForeignKey("exclusion_list.exclusion_list_id", ondelete="CASCADE"),
        nullable=False,
    )
    compound_id = Column(String(40), ForeignKey("compounds.id"), nullable=True)
    structure_text = Column(Text, nullable=True)
    inchikey = Column(String(27), nullable=True)
    similarity_threshold = Column(Numeric(5, 4), nullable=True)
    note = Column(String(500), nullable=True)
    created_at = Column(
        DateTime,
        nullable=False,
        default=utcnow,
        server_default=text("CURRENT_TIMESTAMP"),
    )

    exclusion_list = relationship("ExclusionList", back_populates="items")

    def __repr__(self) -> str:  # pragma: no cover - 调试辅助
        return (
            f"<ExclusionItem {self.exclusion_item_id} "
            f"list={self.exclusion_list_id} inchikey={self.inchikey}>"
        )


__all__ = [
    "ExclusionList",
    "ExclusionItem",
    "EXCLUSION_SOURCE_TYPES",
    "EXCLUSION_STATUSES",
    "EXCLUSION_FINGERPRINT_TYPES",
    "EXCLUSION_STATUS_ACTIVE",
    "EXCLUSION_STATUS_INACTIVE",
    "EXCLUSION_STATUS_ARCHIVED",
    "FINGERPRINT_TYPE_ECFP4",
    "FINGERPRINT_TYPE_MACCS",
    "DEFAULT_SIMILARITY_THRESHOLD",
    "generate_exclusion_list_id",
    "generate_exclusion_item_id",
]
