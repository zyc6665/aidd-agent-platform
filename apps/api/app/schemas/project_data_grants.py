"""Request schemas for project data grants and compound project refs (DATA-01-5).

字段长度与《04A-达梦8-DDL/01_create_tables.sql》的 ``project_data_grant`` /
``compound_project_ref`` 对齐：

* ``resource_type`` 32、``resource_id`` 40、``permission_type`` 16、
  ``status`` 32、``remark`` 1000；
* ``visibility`` 16、``source_type`` 32、``tags`` 500、``note`` 1000。
"""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator


ResourceType = Literal[
    "COMPOUND",
    "CANDIDATE",
    "CANDIDATE_SET",
    "TARGET",
    "DATASET",
    "ARTIFACT",
]

PermissionType = Literal["READ", "REFERENCE", "COPY"]

GrantStatus = Literal["ACTIVE", "REVOKED", "EXPIRED"]

CompoundRefVisibility = Literal["PRIVATE", "PROJECT", "PLATFORM"]


class ProjectDataGrantCreate(BaseModel):
    """新建一条项目间数据授权。

    源项目由路径参数确定；``target_project_id`` 必须存在且不能等于源项目。
    ``expires_at`` 为 ``None`` 表示长期有效。
    """

    target_project_id: str = Field(min_length=1, max_length=40)
    resource_type: ResourceType
    resource_id: str = Field(min_length=1, max_length=40)
    permission_type: PermissionType = "READ"
    expires_at: datetime | None = None
    remark: str | None = Field(default=None, max_length=1000)

    model_config = ConfigDict(extra="forbid")


class ProjectDataGrantRevoke(BaseModel):
    """撤销授权时可选携带说明。"""

    remark: str | None = Field(default=None, max_length=1000)

    model_config = ConfigDict(extra="forbid")


#: PATCH 时库内 NOT NULL、不可被显式 ``null`` 覆盖的字段。
REF_PATCH_NON_NULLABLE_FIELDS = ("visibility",)


class CompoundProjectRefUpdate(BaseModel):
    """部分更新化合物项目引用。

    ``tags`` / ``note`` 允许显式 ``null`` 清空；``visibility`` 显式 ``null``
    返回 422（库内 NOT NULL）。至少改动一个字段。
    """

    visibility: CompoundRefVisibility | None = None
    tags: str | None = Field(default=None, max_length=500)
    note: str | None = Field(default=None, max_length=1000)

    model_config = ConfigDict(extra="forbid")

    @model_validator(mode="after")
    def require_change(self):
        changed = self.model_fields_set
        if not changed:
            raise ValueError("at least one compound project ref field is required")
        for name in changed.intersection(REF_PATCH_NON_NULLABLE_FIELDS):
            if getattr(self, name) is None:
                raise ValueError(f"{name} must not be null")
        return self


__all__ = [
    "ResourceType",
    "PermissionType",
    "GrantStatus",
    "CompoundRefVisibility",
    "ProjectDataGrantCreate",
    "ProjectDataGrantRevoke",
    "CompoundProjectRefUpdate",
]
