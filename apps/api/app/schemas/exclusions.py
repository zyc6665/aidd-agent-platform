"""Request schemas for patent / existing-molecule exclusion lists (MOL-02-7).

字段长度与《04A-达梦8-DDL/01_create_tables.sql》的 ``exclusion_list`` /
``exclusion_item`` 对齐：

* ``list_name`` 200、``description`` 20 000（CLOB 口径）；
* ``source_type`` 32、``fingerprint_type`` 32、``status`` 32；
* ``structure_text`` 20 000（CLOB 口径）、``inchikey`` 27、``note`` 500；
* ``similarity_threshold`` 取值范围 ``0.0`` ~ ``1.0``（库内 ``Numeric(5, 4)``）。
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator


SourceType = Literal["PATENT", "INTERNAL", "LITERATURE", "MANUAL"]

ExclusionStatus = Literal["ACTIVE", "INACTIVE", "ARCHIVED"]

FingerprintType = Literal["ECFP4", "MACCS"]

#: PATCH 时库内 NOT NULL、不可被显式 ``null`` 覆盖的字段：必须 422，不能把
#: ``None`` 透传到 UPDATE 语句变成非空约束错误。
PATCH_NON_NULLABLE_FIELDS = (
    "list_name",
    "similarity_threshold",
    "fingerprint_type",
    "status",
)

#: 单次批量导入条目的上限：防止一次请求把 CLOB/指纹计算拖垮进程。
MAX_BATCH_ITEMS = 2000


class ExclusionItemCreate(BaseModel):
    """单个排除条目。

    三种结构来源的优先级：``smiles`` > ``compound_id`` > ``structure_text``。

    - ``smiles``：严格按 SMILES 解析，非法即 422（批量导入时带行号明细）；
    - ``compound_id``：引用平台化合物主数据，直接复用其 canonical SMILES 与
      InChIKey；
    - ``structure_text``：原样保存的结构文本；可被 RDKit 解析时补全
      canonical SMILES 与 InChIKey，解析失败则按原始文本保存（不报错）。
    """

    smiles: str | None = Field(default=None, max_length=2048)
    compound_id: str | None = Field(default=None, max_length=40)
    structure_text: str | None = Field(default=None, max_length=20_000)
    similarity_threshold: float | None = Field(default=None, ge=0.0, le=1.0)
    note: str | None = Field(default=None, max_length=500)

    model_config = ConfigDict(extra="forbid")

    @model_validator(mode="after")
    def require_structure(self):
        if not any(
            value and str(value).strip()
            for value in (self.smiles, self.compound_id, self.structure_text)
        ):
            raise ValueError(
                "one of smiles, compound_id or structure_text is required"
            )
        return self


class ExclusionListCreate(BaseModel):
    """新建排除清单，可同时导入初始条目。"""

    list_name: str = Field(min_length=1, max_length=200)
    description: str | None = Field(default=None, max_length=20_000)
    source_type: SourceType | None = None
    similarity_threshold: float = Field(default=0.7, ge=0.0, le=1.0)
    fingerprint_type: FingerprintType = "ECFP4"
    status: ExclusionStatus = "ACTIVE"
    items: list[ExclusionItemCreate] = Field(
        default_factory=list, max_length=MAX_BATCH_ITEMS
    )

    model_config = ConfigDict(extra="forbid")


class ExclusionListUpdate(BaseModel):
    """部分更新排除清单（乐观锁）。

    ``version`` 是客户端读到的当前版本号，必须与库内一致，否则 409；其余字段
    至少改动一个。``description`` / ``source_type`` 允许显式 ``null`` 清空，
    其余 NOT NULL 字段显式 ``null`` 返回 422。
    """

    version: int = Field(ge=1)
    list_name: str | None = Field(default=None, min_length=1, max_length=200)
    description: str | None = Field(default=None, max_length=20_000)
    source_type: SourceType | None = None
    similarity_threshold: float | None = Field(default=None, ge=0.0, le=1.0)
    fingerprint_type: FingerprintType | None = None
    status: ExclusionStatus | None = None

    model_config = ConfigDict(extra="forbid")

    @model_validator(mode="after")
    def require_change(self):
        changed = self.model_fields_set - {"version"}
        if not changed:
            raise ValueError("at least one exclusion list field is required")
        for name in changed.intersection(PATCH_NON_NULLABLE_FIELDS):
            if getattr(self, name) is None:
                raise ValueError(f"{name} must not be null")
        return self


class ExclusionItemBatchCreate(BaseModel):
    """批量追加排除条目。"""

    items: list[ExclusionItemCreate] = Field(
        min_length=1, max_length=MAX_BATCH_ITEMS
    )

    model_config = ConfigDict(extra="forbid")


class ExclusionFilterRequest(BaseModel):
    """按排除清单过滤候选 SMILES。"""

    smiles_list: list[str] = Field(min_length=1, max_length=MAX_BATCH_ITEMS)

    model_config = ConfigDict(extra="forbid")


__all__ = [
    "SourceType",
    "ExclusionStatus",
    "FingerprintType",
    "ExclusionItemCreate",
    "ExclusionListCreate",
    "ExclusionListUpdate",
    "ExclusionItemBatchCreate",
    "ExclusionFilterRequest",
    "MAX_BATCH_ITEMS",
]
