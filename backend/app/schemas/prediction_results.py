"""Request schemas for prediction results (ADMET-05 / G3 / D-05 / D-08).

字段长度与《04A-达梦8-DDL/01_create_tables.sql》的 ``prediction_result`` 对齐：
``metric_group`` 32、``metric_code`` 64、``metric_name`` 128、``value_text``
500、``unit`` 32、``verdict`` 16、``model_id`` 40、``model_name`` 128、
``model_version`` 64；``metric_value`` 库内 ``Numeric(18, 6)``，
``confidence`` 库内 ``Numeric(6, 4)``（取值 0 ~ 1）。
"""

from __future__ import annotations

from decimal import Decimal, InvalidOperation
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.models.prediction_results import MAX_BATCH_METRICS

MetricGroup = Literal["AFFINITY", "ADMET", "PHYSICOCHEMICAL"]
Verdict = Literal["GOOD", "MODERATE", "POOR", "UNKNOWN"]
SortDirection = Literal["asc", "desc"]

# ``metric_value`` 落库为 ``Numeric(18, 6)``，整数部分最多 12 位。
# 边界校验用 ``Decimal``：先转 ``float`` 会在 ``999999999999.999999`` 处
# 舍入成 ``1e12``，把合法值误判为越界。
METRIC_VALUE_MAX = Decimal("999999999999.999999")
# 兼容既有引用；真正的范围校验以 ``METRIC_VALUE_MAX`` 为准。
METRIC_VALUE_BOUND = 1e12

#: ``metric_code`` 列宽；在 ``.strip().upper()`` 之后检查（大写可能变长）。
METRIC_CODE_MAX_LENGTH = 64


def _blank_to_none(value):
    """把空串 / 纯空白串归一成 ``None``（可选 ID 字段统一口径）。"""
    if isinstance(value, str):
        stripped = value.strip()
        return stripped or None
    return value


class PredictionMetricCreate(BaseModel):
    """单个指标值。

    ``metric_value`` 与 ``value_text`` 至少给一个：数值指标（logP / TPSA /
    结合亲和力…）用前者，分级 / 文本指标用后者。``verdict`` 由产出方按阈值
    规则给出，服务端不重算。
    """

    metric_group: MetricGroup
    metric_code: str = Field(min_length=1, max_length=64)
    metric_name: str | None = Field(default=None, max_length=128)
    metric_value: Decimal | None = None
    value_text: str | None = Field(default=None, max_length=500)
    unit: str | None = Field(default=None, max_length=32)
    verdict: Verdict | None = None
    confidence: float | None = Field(
        default=None, ge=0.0, le=1.0, allow_inf_nan=False
    )
    model_id: str | None = Field(default=None, max_length=40)
    model_name: str | None = Field(default=None, max_length=128)
    model_version: str | None = Field(default=None, max_length=64)

    model_config = ConfigDict(extra="forbid")

    @field_validator("metric_code", mode="before")
    @classmethod
    def normalize_metric_code(cls, value):
        if not isinstance(value, str):
            raise ValueError("metric_code must be a string")
        stripped = value.strip()
        if not stripped:
            raise ValueError("metric_code must not be blank")
        normalized = stripped.upper()
        if len(normalized) > METRIC_CODE_MAX_LENGTH:
            raise ValueError(
                f"metric_code must be at most {METRIC_CODE_MAX_LENGTH} characters"
            )
        return normalized

    @field_validator("metric_value", mode="before")
    @classmethod
    def normalize_metric_value(cls, value):
        """按 ``DECIMAL(18, 6)`` 精度校验，全程使用 ``Decimal``。"""
        if value is None:
            return None
        if isinstance(value, bool):
            raise ValueError("metric_value must be a number")
        try:
            parsed = Decimal(str(value))
        except (InvalidOperation, TypeError, ValueError):
            raise ValueError("metric_value must be a number") from None
        if not parsed.is_finite():
            raise ValueError("metric_value must be finite")
        # ``abs(parsed)`` 会走 decimal context：``Decimal("1e9999999999")``
        # 的指数超过 Emax 时抛 ``decimal.Overflow``，会从校验器里逃逸成 500。
        # ``copy_abs()`` 不参与 context 运算，配合精确比较得到干净的
        # ``ValidationError``（HTTP 422 / 逐行 ImportError）。
        if parsed.copy_abs() > METRIC_VALUE_MAX:
            raise ValueError(f"metric_value must be within ±{METRIC_VALUE_MAX}")
        return parsed

    @field_validator("model_id", mode="before")
    @classmethod
    def normalize_model_id(cls, value):
        return _blank_to_none(value)

    @model_validator(mode="after")
    def require_value(self):
        if self.metric_value is None and not (
            self.value_text and self.value_text.strip()
        ):
            raise ValueError("metric_value or value_text is required")
        return self


class PredictionResultBatchCreate(BaseModel):
    """一次任务运行产出的指标集（同一任务 / 候选物 / 靶点）。"""

    task_id: str = Field(min_length=1, max_length=40)
    candidate_id: str | None = Field(default=None, max_length=40)
    target_id: str | None = Field(default=None, max_length=40)
    metrics: list[PredictionMetricCreate] = Field(
        min_length=1, max_length=MAX_BATCH_METRICS
    )

    model_config = ConfigDict(extra="forbid")

    @field_validator("candidate_id", "target_id", mode="before")
    @classmethod
    def normalize_optional_ids(cls, value):
        return _blank_to_none(value)

    @model_validator(mode="after")
    def reject_duplicate_metrics(self):
        seen: set[str] = set()
        for metric in self.metrics:
            code = metric.metric_code.strip().upper()
            if code in seen:
                raise ValueError(f"duplicate metric_code in batch: {code}")
            seen.add(code)
        return self


class MetricRangeFilter(BaseModel):
    """单个指标的数值区间 / 结论过滤。

    ``min`` / ``max`` 用 ``Decimal`` 而不是 ``float``：``Numeric(18, 6)`` 的
    上限附近（如 ``999999999999.999998`` 与 ``...999999``）在 float64 下是
    同一个数，会把不同阈值当成相等。Pydantic 对 Decimal 字段仍接受 JSON
    number 与数字字符串。
    """

    metric_code: str = Field(min_length=1, max_length=64)
    min: Decimal | None = Field(default=None, allow_inf_nan=False)
    max: Decimal | None = Field(default=None, allow_inf_nan=False)
    verdicts: list[Verdict] | None = Field(default=None, max_length=4)

    model_config = ConfigDict(extra="forbid")

    @model_validator(mode="after")
    def validate_range(self):
        if self.min is not None and self.max is not None and self.min > self.max:
            raise ValueError("min must not be greater than max")
        if self.min is None and self.max is None and not self.verdicts:
            raise ValueError("min, max or verdicts is required")
        return self


class PredictionSortKey(BaseModel):
    """多键排序：``metric_code`` 的数值，方向 ``asc`` / ``desc``。"""

    metric_code: str = Field(min_length=1, max_length=64)
    direction: SortDirection = "desc"

    model_config = ConfigDict(extra="forbid")


class PredictionScreenRequest(BaseModel):
    """候选物多指标筛查与排序。

    ``bbb_min`` / ``bbb_max`` / ``bbb_verdicts`` 是血脑屏障的常用快捷过滤，
    等价于 ``metric_filters`` 里 ``metric_code = "BBB"`` 的一项；其余指标
    （``LOGP`` / ``LOGD`` / ``TPSA`` / ``QED`` / ``BINDING_AFFINITY`` …）走
    ``metric_filters``。每个候选物只取**最新**的指标值参与过滤与排序。
    """

    task_id: str | None = Field(default=None, max_length=40)
    metric_group: MetricGroup | None = None
    bbb_min: Decimal | None = Field(default=None, allow_inf_nan=False)
    bbb_max: Decimal | None = Field(default=None, allow_inf_nan=False)
    bbb_verdicts: list[Verdict] | None = Field(default=None, max_length=4)
    metric_filters: list[MetricRangeFilter] = Field(
        default_factory=list, max_length=32
    )
    sort: list[PredictionSortKey] = Field(default_factory=list, max_length=8)
    limit: int = Field(default=50, ge=1, le=500)
    offset: int = Field(default=0, ge=0)

    model_config = ConfigDict(extra="forbid")

    @model_validator(mode="after")
    def validate_bbb_range(self):
        if (
            self.bbb_min is not None
            and self.bbb_max is not None
            and self.bbb_min > self.bbb_max
        ):
            raise ValueError("bbb_min must not be greater than bbb_max")
        return self


__all__ = [
    "MetricGroup",
    "Verdict",
    "SortDirection",
    "PredictionMetricCreate",
    "PredictionResultBatchCreate",
    "MetricRangeFilter",
    "PredictionSortKey",
    "PredictionScreenRequest",
]
