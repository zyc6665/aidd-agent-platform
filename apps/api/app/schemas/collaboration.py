"""AI 协作运行时请求/响应模型（Phase B / 设计 v2.0 §6.2）。

字段与约束以 ``packages/contracts/arch-v2/openapi.json`` 为唯一真源，对齐 B 阶段
12 个接口：7 个 POST 请求模型（响应模型同步提供）与 5 个 GET 的 data 响应模型。
"""

from __future__ import annotations

from datetime import datetime
from typing import Generic, Literal, TypeVar

from pydantic import BaseModel, Field

T = TypeVar("T")


class ApiEnvelope(BaseModel, Generic[T]):
    """统一响应信封（code / message / data / requestId / timestamp）。"""

    code: int = Field(..., ge=0)
    message: str = Field(..., min_length=1)
    data: T
    requestId: str = Field(..., min_length=1)
    timestamp: str = Field(..., min_length=1)


# ---------------------------------------------------------------------------
# POST 请求 / 响应
# ---------------------------------------------------------------------------


class DefinitionDraftRequest(BaseModel):
    instructions: str = Field(..., min_length=1)
    base_role: str = Field(..., min_length=1)


class DefinitionDraftResponse(BaseModel):
    definition_id: str = Field(..., min_length=1)
    draft_ref: str = Field(..., min_length=1)
    status: str = Field(..., min_length=1)


class DefinitionVersionRequest(BaseModel):
    draft_ref: str = Field(..., min_length=1)
    scope: Literal["temporary", "project"]


class DefinitionVersionResponse(BaseModel):
    definition_ref: str = Field(..., min_length=1)


class SaveTemplateRequest(BaseModel):
    expected_revision: int = Field(..., ge=1)
    expected_roster_version: int = Field(..., ge=0)
    name: str = Field(..., min_length=1)


class SaveTemplateResponse(BaseModel):
    draft_ref: str = Field(..., min_length=1)
    status: str = Field(..., min_length=1)


class ResolveIssueRequest(BaseModel):
    expected_revision: int = Field(..., ge=1)
    evidence_refs: list[str]
    reason: str = Field(..., min_length=1)


class ResolveIssueResponse(BaseModel):
    issue_id: str = Field(..., min_length=1)
    status: str = Field(..., min_length=1)


class ModelBindingRequest(BaseModel):
    subject_ref: str = Field(..., min_length=1)
    preference: str = Field(..., min_length=1)
    fallback: list[str]
    policy_version: int = Field(..., ge=0)


class ModelBindingResponse(BaseModel):
    binding_version: int = Field(..., ge=0)
    active_from: str = Field(..., min_length=1)


class CapacitySnapshotRequest(BaseModel):
    expected_revision: int = Field(..., ge=1)
    source_ref: str = Field(..., min_length=1)
    slots: int = Field(..., ge=0)
    expires_at: datetime = Field(..., json_schema_extra={"minLength": 1})


class CapacitySnapshotResponse(BaseModel):
    capacity_ref: str = Field(..., min_length=1)
    revision: int = Field(..., ge=0)


class ActionReviewRequest(BaseModel):
    expected_revision: int = Field(..., ge=1)
    options: list[str]
    selected: str = Field(..., min_length=1)
    cost_bound_ref: str = Field(..., min_length=1)
    impact_refs: list[str]
    reason: str = Field(..., min_length=1)


class ActionReviewResponse(BaseModel):
    entry_ref: str = Field(..., min_length=1)
    revision: int = Field(..., ge=0)


# ---------------------------------------------------------------------------
# GET 响应 data
# ---------------------------------------------------------------------------


class BranchItem(BaseModel):
    branch_id: str = Field(..., min_length=1)
    control_epoch: int = Field(..., ge=0)
    etag: str = Field(..., min_length=1)
    paused: bool
    dependencies: list[str]
    jobs: list[str]


class BranchesResponse(BaseModel):
    items: list[BranchItem]


class TurnResponse(BaseModel):
    status: str = Field(..., min_length=1)
    wait_generation: int = Field(..., ge=0)
    required: list[str]
    results: list[str]


class ReviewIssueItem(BaseModel):
    issue_id: str = Field(..., min_length=1)
    scope: str = Field(..., min_length=1)
    ref: str = Field(..., min_length=1)
    status: str = Field(..., min_length=1)


class ReviewsResponse(BaseModel):
    recommendation_version: int = Field(..., ge=0)
    issues: list[ReviewIssueItem]


class PlanDeltaResponse(BaseModel):
    cost_bound: int = Field(..., ge=0)
    affected: list[str]
    reuse_refs: list[str]
    requires_authorization: bool


class ModelUsageResponse(BaseModel):
    currency: str = Field(..., min_length=1)
    settled_minor: int = Field(..., ge=0)
    pending_minor: int = Field(..., ge=0)
    held_minor: int = Field(..., ge=0)
    input_tokens: int = Field(..., ge=0)
    output_tokens: int = Field(..., ge=0)
