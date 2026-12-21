"""Phase C 平台集成请求/响应模型（设计 v2.0 §3–§7）。

字段与约束以 ``packages/contracts/arch-v2/openapi.json`` 为唯一真源，对齐 C 阶段
13 个接口：8 个 POST 请求模型（含 SimMeasurement 嵌套模型与响应模型）与 5 个 GET
的 data 响应模型。响应统一使用 :class:`app.schemas.collaboration.ApiEnvelope`。
"""

from __future__ import annotations

import re
from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

#: 与 B 阶段 CapacitySnapshotRequest.expires_at 相同的严格带时区 RFC3339 校验。
_RFC3339_WITH_TZ_RE = re.compile(
    r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?"
    r"(?P<tz>Z|(?P<sign>[+-])(?P<hour>\d{2}):(?P<minute>\d{2}))$"
)


def _require_strict_rfc3339(value: Any, field_name: str) -> datetime:
    if not isinstance(value, str):
        raise ValueError(f"{field_name} 必须是带时区的 RFC3339 字符串")
    match = _RFC3339_WITH_TZ_RE.fullmatch(value)
    if match is None:
        raise ValueError(f"{field_name} 必须是带时区的 RFC3339 字符串")
    if match.group("tz") != "Z":
        offset_hours = int(match.group("hour"))
        offset_minutes = int(match.group("minute"))
        if not (0 <= offset_hours <= 23 and 0 <= offset_minutes <= 59):
            raise ValueError(f"{field_name} 时区偏移超出有效范围")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValueError(f"{field_name} 不是合法的 RFC3339 时间") from exc
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError(f"{field_name} 必须包含时区")
    return parsed


# ---------------------------------------------------------------------------
# POST 请求 / 响应
# ---------------------------------------------------------------------------


class PreviewAnalysisRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    expected_revision: int = Field(..., ge=1)
    spec_ref: str = Field(..., min_length=1)


class PreviewAnalysisResponse(BaseModel):
    scope_ref: str = Field(..., min_length=1)
    preview_ref: str = Field(..., min_length=1)
    digest: str = Field(..., min_length=1)
    cost_bound: int = Field(..., ge=0)
    isolated: bool


class AnalysisRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    expected_revision: int = Field(..., ge=1)
    preview_ref: str = Field(..., min_length=1)
    digest: str = Field(..., min_length=1)


class AnalysisResponse(BaseModel):
    analysis_id: str = Field(..., min_length=1)
    intent_id: str = Field(..., min_length=1)
    status: str = Field(..., min_length=1)


class MemoryRevisionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    supersedes: str = Field(..., min_length=1)
    source_ref: str = Field(..., min_length=1)
    reason: str = Field(..., min_length=1)


class MemoryRevisionResponse(BaseModel):
    memory_id: str = Field(..., min_length=1)
    impacts: list[str]


class PreviewReleaseRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    manifest_ref: str = Field(..., min_length=1)


class PreviewReleaseResponse(BaseModel):
    digest: str = Field(..., min_length=1)
    blockers: list[str]


class ReleaseRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    manifest_ref: str = Field(..., min_length=1)
    digest: str = Field(..., min_length=1)


class ReleaseResponse(BaseModel):
    release_id: str = Field(..., min_length=1)
    scope: str = Field(..., min_length=1)


class SimMeasurement(BaseModel):
    """MeasurementReturned@1 严格字段（嵌套于 FeedbackEnvelope@1）。"""

    model_config = ConfigDict(extra="forbid")

    schema: Literal["MeasurementReturned@1"]
    source_system: str = Field(..., min_length=1)
    event_id: str = Field(..., min_length=1)
    revision: int = Field(..., ge=1)
    project_id: str = Field(..., min_length=1)
    handoff_line_id: str = Field(..., min_length=1)
    sample_id: str = Field(..., min_length=1)
    batch_id: str = Field(..., min_length=1)
    structure_version: str = Field(..., min_length=1)
    target_context: str = Field(..., min_length=1)
    endpoint: str = Field(..., min_length=1)
    protocol_version: str = Field(..., min_length=1)
    value: float
    unit: str = Field(..., min_length=1)
    relation: Literal["=", "<", ">", "<=", ">="]
    replicate: int = Field(..., ge=1)
    qc: Literal["PASS", "FAIL", "PENDING"]
    measured_at: datetime
    source_sha256: str = Field(..., pattern=r"^[0-9a-f]{64}$")

    @field_validator("measured_at", mode="before")
    @classmethod
    def _validate_measured_at(cls, value: Any) -> datetime:
        return _require_strict_rfc3339(value, "measured_at")


class SimEventRequest(BaseModel):
    """FeedbackEnvelope@1：模拟入口仅接受 SIMULATOR 的隔离事件。"""

    model_config = ConfigDict(extra="forbid")

    kind: Literal["FeedbackEnvelope@1"]
    op: Literal["record", "correct", "withdraw"]
    source_system: Literal["SIMULATOR"]
    project_id: str = Field(..., min_length=1, pattern=r"\S")
    record_id: str = Field(..., min_length=1, pattern=r"\S")
    event_id: str = Field(..., min_length=1, pattern=r"\S")
    revision: int = Field(..., ge=1)
    previous_event_id: str | None = Field(..., min_length=1, pattern=r"\S")
    reason: str = Field(..., min_length=1, pattern=r"\S")
    measurement: SimMeasurement | None

    @model_validator(mode="after")
    def _validate_op_semantics(self) -> "SimEventRequest":
        if self.op == "record":
            if self.revision != 1:
                raise ValueError("record 事件 revision 必须为 1")
            if self.previous_event_id is not None:
                raise ValueError("record 事件 previous_event_id 必须为空")
            if self.measurement is None:
                raise ValueError("record 事件必须包含 measurement")
        elif self.op == "correct":
            if self.revision < 2:
                raise ValueError("correct 事件 revision 必须大于等于 2")
            if self.previous_event_id is None:
                raise ValueError("correct 事件必须给出 previous_event_id")
            if self.measurement is None:
                raise ValueError("correct 事件必须包含 measurement")
        elif self.op == "withdraw":
            if self.revision < 2:
                raise ValueError("withdraw 事件 revision 必须大于等于 2")
            if self.previous_event_id is None:
                raise ValueError("withdraw 事件必须给出 previous_event_id")
            if self.measurement is not None:
                raise ValueError("withdraw 事件 measurement 必须为空")
        return self


class SimulateResponse(BaseModel):
    event_id: str = Field(..., min_length=1)
    status: Literal["applied", "pending", "duplicate", "quarantined", "conflict"]


class InferenceReconcileRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    receipt_ref: str = Field(..., min_length=1)


class InferenceReconcileResponse(BaseModel):
    attempt_id: str = Field(..., min_length=1)
    status: str = Field(..., min_length=1)
    actual_minor: int = Field(..., ge=0)
    currency: str = Field(..., min_length=1)


class RoundDraftRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    expected_revision: int = Field(..., ge=1)
    source_ref: str = Field(..., min_length=1)
    watermark: int = Field(..., ge=0)
    diff_ref: str = Field(..., min_length=1)


class RoundDraftResponse(BaseModel):
    draft_ref: str = Field(..., min_length=1)
    state: str = Field(..., min_length=1)
    new_jobs: Literal[0]
    revision: int = Field(..., ge=0)


# ---------------------------------------------------------------------------
# GET 响应 data
# ---------------------------------------------------------------------------


class AnalysisStateResponse(BaseModel):
    status: str = Field(..., min_length=1)
    code_ref: str = Field(..., min_length=1)
    checks: list[str]
    outputs: list[str]


class MemoryItem(BaseModel):
    memory_id: str = Field(..., min_length=1)
    source_ref: str = Field(..., min_length=1)
    status: str = Field(..., min_length=1)


class MemoriesResponse(BaseModel):
    items: list[MemoryItem]


class DeploymentItem(BaseModel):
    deployment_id: str = Field(..., min_length=1)
    queue_depth: int = Field(..., ge=0)
    status: str = Field(..., min_length=1)


class DeploymentsResponse(BaseModel):
    items: list[DeploymentItem]


class SimulationRecordResponse(BaseModel):
    record_id: str = Field(..., min_length=1)
    revision: int = Field(..., ge=0)
    status: str = Field(..., min_length=1)
    events: list[str]
    impacts: list[str]


class ImpactResponse(BaseModel):
    affected: list[str]
    flags: list[str]
    watermark: int = Field(..., ge=0)
