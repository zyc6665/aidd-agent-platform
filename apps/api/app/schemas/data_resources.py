"""Request schemas for the professional data resource catalog (DATA-04).

字段长度与附件2 `data_resource` / `data_resource_ref` 的 DDL 对齐：

* ``resource_code`` 64、``resource_name`` 200、``resource_type`` 32；
* ``source_org`` 200、``source_url`` 1000、``resource_version`` 64；
* ``update_status`` 16、``update_frequency`` 64、``visibility`` 16、``status`` 32；
* ``license_note`` / ``usage_note`` 1000；
* ``description`` / ``scope_description`` / ``usage_restriction`` 是 CLOB，
  这里按平台既有口径限制到 20000 字符，避免超大请求体。

枚举同时接受本批需求与附件2 字段注释里的取值，保证离线导入数据可直接落库。
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator


ResourceType = Literal[
    "COMPOUND_LIB",
    "PROTEIN_DB",
    "ACTIVITY_DB",
    "LITERATURE_DB",
    "OTHER",
    # 附件2 字段注释里的通用类型，兼容既有离线编目数据。
    "DATABASE",
    "SOFTWARE",
    "DATASET",
    "KNOWLEDGE_BASE",
    "API",
]

UpdateStatus = Literal[
    "CURRENT",
    "UPDATING",
    "DEPRECATED",
    "ARCHIVED",
    # 附件2 字段注释里的取值。
    "OUTDATED",
    "UNKNOWN",
]

Visibility = Literal["PLATFORM", "PROJECT", "PRIVATE"]

ResourceStatus = Literal["ACTIVE", "INACTIVE", "ARCHIVED"]

RefType = Literal["PROJECT", "TARGET", "CANDIDATE", "COMPOUND", "DATASET"]

#: ``data_resource`` 库内 NOT NULL 的字段：PATCH 显式传 ``null`` 必须拒绝（422），
#: 不能把 ``None`` 透传到 UPDATE 语句里变成非空约束错误。
PATCH_NON_NULLABLE_FIELDS = (
    "resource_name",
    "resource_type",
    "update_status",
    "visibility",
    "status",
)


class DataResourceCreate(BaseModel):
    """新建专业数据资源。"""

    resource_code: str = Field(min_length=1, max_length=64)
    resource_name: str = Field(min_length=1, max_length=200)
    resource_type: ResourceType
    source_org: str | None = Field(default=None, max_length=200)
    source_url: str | None = Field(default=None, max_length=1000)
    description: str | None = Field(default=None, max_length=20_000)
    resource_version: str | None = Field(default=None, max_length=64)
    update_status: UpdateStatus = "CURRENT"
    update_frequency: str | None = Field(default=None, max_length=64)
    scope_description: str | None = Field(default=None, max_length=20_000)
    usage_restriction: str | None = Field(default=None, max_length=20_000)
    license_note: str | None = Field(default=None, max_length=1000)
    visibility: Visibility = "PLATFORM"
    status: ResourceStatus = "ACTIVE"

    model_config = ConfigDict(extra="forbid")


class DataResourceUpdate(BaseModel):
    """部分更新专业数据资源。

    ``version`` 是客户端读到的当前乐观锁版本号，必须与库内一致，否则返回 409。
    其余字段均可选，但至少要改一个字段。
    """

    version: int = Field(ge=1)
    resource_name: str | None = Field(default=None, min_length=1, max_length=200)
    resource_type: ResourceType | None = None
    source_org: str | None = Field(default=None, max_length=200)
    source_url: str | None = Field(default=None, max_length=1000)
    description: str | None = Field(default=None, max_length=20_000)
    resource_version: str | None = Field(default=None, max_length=64)
    update_status: UpdateStatus | None = None
    update_frequency: str | None = Field(default=None, max_length=64)
    scope_description: str | None = Field(default=None, max_length=20_000)
    usage_restriction: str | None = Field(default=None, max_length=20_000)
    license_note: str | None = Field(default=None, max_length=1000)
    visibility: Visibility | None = None
    status: ResourceStatus | None = None

    model_config = ConfigDict(extra="forbid")

    @model_validator(mode="after")
    def require_change(self):
        changed = self.model_fields_set - {"version"}
        if not changed:
            raise ValueError("at least one resource field is required")
        for name in changed.intersection(PATCH_NON_NULLABLE_FIELDS):
            if getattr(self, name) is None:
                raise ValueError(f"{name} must not be null")
        return self


class DataResourceRefCreate(BaseModel):
    """把数据资源绑定到项目/靶点/候选物/化合物/数据集。"""

    ref_type: RefType
    ref_id: str = Field(min_length=1, max_length=40)
    project_id: str | None = Field(default=None, max_length=40)
    usage_note: str | None = Field(default=None, max_length=1000)

    model_config = ConfigDict(extra="forbid")

    @model_validator(mode="after")
    def require_project_scope(self):
        if self.ref_type == "PROJECT":
            # 项目级关联的 ref_id 就是项目 ID；显式给 project_id 时必须一致。
            if self.project_id is not None and self.project_id != self.ref_id:
                raise ValueError("project_id must match ref_id for PROJECT refs")
        elif not self.project_id:
            raise ValueError("project_id is required for non-PROJECT refs")
        return self


__all__ = [
    "DataResourceCreate",
    "DataResourceUpdate",
    "DataResourceRefCreate",
    "ResourceType",
    "UpdateStatus",
    "Visibility",
    "ResourceStatus",
    "RefType",
]
