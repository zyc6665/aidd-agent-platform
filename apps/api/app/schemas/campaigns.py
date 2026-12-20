"""Research Campaign v2.0 请求/响应模型（Wave 0 骨架）。

对齐设计 §7.2 的 A 阶段接口主干；仅定义结构，端点实现留待 Wave 1。
"""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, Field


class CampaignCreateRequest(BaseModel):
    goal: str = Field(..., min_length=1)
    snapshot_ref: str | None = None


class CampaignCreateResponse(BaseModel):
    campaign_id: str
    revision: int
    main_thread_id: str


class CampaignStateResponse(BaseModel):
    campaign_id: str
    status: str
    revision: int
    last_seq: int
    budget: dict[str, Any] = Field(default_factory=dict)
    current_recommendation_ref: str | None = None


class PreviewRequest(BaseModel):
    expected_revision: int


class AuthorizeRequest(BaseModel):
    expected_revision: int
    plan_digest: str
    scope_ref: str
    budget_limit: float = Field(ge=0)


class ThreadInputRequest(BaseModel):
    mode: str
    text: str
    expected_revision: int


class BranchCommandRequest(BaseModel):
    command: str
    expected_revision: int


class CancelJobRequest(BaseModel):
    expected_revision: int
    reason: str | None = None


class RevisionRequest(BaseModel):
    expected_revision: int
    priority: str | None = None
    min_x: float | None = None


class HandoffDraftRequest(BaseModel):
    expected_revision: int
    recommendation_version: int
    candidate_ids: list[str] = Field(default_factory=list)
