"""活性数据与导入批次的请求 schema（DATA-02-3 / DATA-03-4）。

字段长度与《04A-达梦8-DDL/01_create_tables.sql》对齐：``assay_name`` 300、
``assay_type`` 64、``metric_code`` 32、``metric_name`` 64、``unit`` 32、
``relation_type`` 8、``result_status`` 16、``source_type`` 16；``metric_value``
库内 ``Numeric(18, 6)``，整数部分最多 12 位，因此绝对值必须严格小于 ``1e12``，
NaN / Inf 一律拒绝。

``rows`` 刻意保持为原始 ``dict`` 列表：逐行的字段错误不能把整个请求打成 422，
而应转换成该批次的 ``import_error`` 行（见 :mod:`app.services.activities`）。
"""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal, InvalidOperation
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.models.activities import MAX_IMPORT_ROWS

#: ``Numeric(18, 6)`` 的精确取值上限：整数 12 位 + 小数 6 位。
#: 范围校验必须用 ``Decimal`` 比较——先转 ``float`` 会因二进制精度在边界处
#: 把 ``999999999999.999999`` 舍入成 ``1e12``，从而误拒合法值。
METRIC_VALUE_MAX = Decimal("999999999999.999999")
#: 兼容既有引用（展示 / 粗略比较用）；真正的边界校验以 ``METRIC_VALUE_MAX`` 为准。
METRIC_VALUE_BOUND = 1e12

#: ``metric_code`` 列宽；上限在 ``.strip().upper()`` 之后检查（某些字符大写后
#: 会变长，例如 ``ß`` → ``SS``）。
METRIC_CODE_MAX_LENGTH = 32

RelationType = Literal["=", "<", "<=", ">", ">=", "~"]
ResultStatus = Literal["VALID", "QUALIFIED", "INVALID"]
ActivitySourceType = Literal["IMPORT", "MANUAL", "LITERATURE", "EXPERIMENT"]
BusinessType = Literal["COMPOUND", "ACTIVITY", "PROTEIN", "DATASET", "EXCLUSION"]
BatchSourceType = Literal["UPLOAD", "API", "EXTERNAL"]


def _blank_to_none(value):
    """把空串 / 纯空白串归一成 ``None``（可选字段统一口径）。"""
    if isinstance(value, str):
        stripped = value.strip()
        return stripped or None
    return value


def _strip_or_none(value):
    if isinstance(value, str):
        stripped = value.strip()
        return stripped or None
    return value


class ActivityRowCreate(BaseModel):
    """单行活性记录。

    ``compound_id`` / ``candidate_id`` / ``target_id`` 都可空，但服务层会校验
    它们属于当前项目（化合物还需在本项目有活动引用）。
    """

    compound_id: str | None = Field(default=None, max_length=40)
    candidate_id: str | None = Field(default=None, max_length=40)
    target_id: str | None = Field(default=None, max_length=40)
    assay_name: str = Field(min_length=1, max_length=300)
    assay_type: str | None = Field(default=None, max_length=64)
    metric_code: str = Field(min_length=1, max_length=32)
    metric_name: str | None = Field(default=None, max_length=64)
    metric_value: Decimal
    unit: str | None = Field(default=None, max_length=32)
    relation_type: RelationType | None = None
    result_status: ResultStatus | None = None
    source_type: ActivitySourceType = "IMPORT"
    literature_id: str | None = Field(default=None, max_length=40)
    experiment_id: str | None = Field(default=None, max_length=40)
    measured_at: datetime | None = None

    model_config = ConfigDict(extra="forbid")

    @field_validator(
        "compound_id", "candidate_id", "target_id", "literature_id", "experiment_id",
        mode="before",
    )
    @classmethod
    def normalize_ids(cls, value):
        return _blank_to_none(value)

    @field_validator("assay_name", "metric_code", mode="before")
    @classmethod
    def require_nonblank(cls, value):
        if isinstance(value, str):
            stripped = value.strip()
            if not stripped:
                raise ValueError("must not be blank")
            return stripped
        return value

    @field_validator("metric_code", mode="after")
    @classmethod
    def normalize_metric_code(cls, value: str) -> str:
        normalized = value.strip().upper()
        if len(normalized) > METRIC_CODE_MAX_LENGTH:
            raise ValueError(
                f"metric_code must be at most {METRIC_CODE_MAX_LENGTH} characters"
            )
        return normalized

    @field_validator("metric_value", mode="before")
    @classmethod
    def normalize_metric_value(cls, value) -> Decimal:
        """按 ``DECIMAL(18, 6)`` 精度校验，全程使用 ``Decimal``。"""
        if isinstance(value, bool):
            raise ValueError("metric_value must be a number")
        try:
            parsed = Decimal(str(value))
        except (InvalidOperation, TypeError, ValueError):
            raise ValueError("metric_value must be a number") from None
        if not parsed.is_finite():
            raise ValueError("metric_value must be finite")
        # 不能调用 ``abs(parsed)``：它按当前 decimal context 舍入，遇到
        # ``Decimal("1e9999999999")`` 这类指数超过 Emax 的值会抛
        # ``decimal.Overflow``，逃出 Pydantic 变成 500。``copy_abs()`` 不做
        # context 运算，比较本身是精确的，越界统一转成普通校验错误。
        if parsed.copy_abs() > METRIC_VALUE_MAX:
            raise ValueError(f"metric_value must be within ±{METRIC_VALUE_MAX}")
        return parsed

    @field_validator("assay_type", "metric_name", "unit", mode="before")
    @classmethod
    def normalize_optional_text(cls, value):
        return _strip_or_none(value)

    @field_validator("relation_type", mode="before")
    @classmethod
    def normalize_relation_type(cls, value):
        return _strip_or_none(value)

    @field_validator("result_status", mode="before")
    @classmethod
    def normalize_result_status(cls, value):
        if value is None:
            return None
        if not isinstance(value, str):
            raise ValueError("must be a string")
        stripped = value.strip()
        return stripped.upper() if stripped else None

    @field_validator("source_type", mode="before")
    @classmethod
    def normalize_source_type(cls, value):
        if value is None:
            return "IMPORT"
        if not isinstance(value, str):
            raise ValueError("must be a string")
        stripped = value.strip()
        return stripped.upper() if stripped else "IMPORT"


class ActivityImportRequest(BaseModel):
    """一次活性数据导入。

    ``rows``（结构化行）与 ``csv_text``（CSV 文本）二选一：CSV 第一行为表头，
    字段名与 :class:`ActivityRowCreate` 一致；未识别的列忽略，但仍会进入错误行
    的原始数据快照。
    """

    batch_no: str | None = Field(default=None, max_length=64)
    business_type: BusinessType = "ACTIVITY"
    source_type: BatchSourceType = "UPLOAD"
    source_system: str | None = Field(default=None, max_length=128)
    source_uri: str | None = Field(default=None, max_length=1000)
    dataset_id: str | None = Field(default=None, max_length=40)
    file_id: str | None = Field(default=None, max_length=40)
    rows: list[dict[str, Any]] | None = None
    csv_text: str | None = None

    model_config = ConfigDict(extra="forbid")

    @field_validator("batch_no", "source_system", "source_uri", mode="before")
    @classmethod
    def normalize_optional_text(cls, value):
        return _strip_or_none(value)

    @field_validator("dataset_id", "file_id", mode="before")
    @classmethod
    def normalize_ids(cls, value):
        return _blank_to_none(value)

    @field_validator("business_type", mode="before")
    @classmethod
    def normalize_business_type(cls, value):
        if value is None:
            return "ACTIVITY"
        if not isinstance(value, str):
            raise ValueError("must be a string")
        stripped = value.strip()
        return stripped.upper() if stripped else "ACTIVITY"

    @field_validator("source_type", mode="before")
    @classmethod
    def normalize_batch_source_type(cls, value):
        if value is None:
            return "UPLOAD"
        if not isinstance(value, str):
            raise ValueError("must be a string")
        stripped = value.strip()
        return stripped.upper() if stripped else "UPLOAD"

    @model_validator(mode="after")
    def require_single_source(self):
        has_rows = self.rows is not None
        has_csv = bool(self.csv_text and self.csv_text.strip())
        if has_rows and has_csv:
            raise ValueError("rows and csv_text are mutually exclusive")
        if not has_rows and not has_csv:
            raise ValueError("rows or csv_text is required")
        if has_rows and len(self.rows or []) > MAX_IMPORT_ROWS:
            raise ValueError(f"rows exceeds the {MAX_IMPORT_ROWS} row limit")
        return self


__all__ = [
    "ActivityImportRequest",
    "ActivityRowCreate",
    "METRIC_CODE_MAX_LENGTH",
    "METRIC_VALUE_BOUND",
    "METRIC_VALUE_MAX",
]
