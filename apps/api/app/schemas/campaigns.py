"""Research Campaign v2.0 请求/响应模型（Wave 0 骨架）。

字段与约束以 ``packages/contracts/arch-v2/openapi.json`` 为唯一真源，对齐设计 §7.2
的 A 阶段 11 个主干端点；仅定义结构，端点实现留待 Wave 1。
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class CampaignCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    goal: str = Field(..., min_length=1)
    snapshot_ref: str = Field(..., min_length=1)


class CampaignCreateResponse(BaseModel):
    campaign_id: str = Field(..., min_length=1)
    thread_id: str = Field(..., min_length=1)
    revision: int = Field(..., ge=0)


class AgentDefinitionItem(BaseModel):
    model_config = ConfigDict(extra="forbid")

    definition_ref: str = Field(..., min_length=1)
    name: str = Field(..., min_length=1)
    base_role: str = Field(..., min_length=1)


class AgentDefinitionsResponse(BaseModel):
    items: list[AgentDefinitionItem]


class CampaignBudget(BaseModel):
    """Campaign 预算快照（契约中 budget 为可空对象）。"""

    limit: int = Field(..., ge=0)
    reserved: int = Field(..., ge=0)
    spent: int = Field(..., ge=0)


class CampaignStateResponse(BaseModel):
    status: str = Field(..., min_length=1)
    revision: int = Field(..., ge=0)
    last_seq: int = Field(..., ge=0)
    budget: CampaignBudget | None
    recommendation_version: int | None = Field(..., ge=0)


class PreviewRequest(BaseModel):
    expected_revision: int = Field(..., ge=1)


class AuthorizeRequest(BaseModel):
    expected_revision: int = Field(..., ge=1)
    plan_digest: str = Field(..., min_length=1)
    scope_ref: str = Field(..., min_length=1)
    budget_limit: int = Field(..., ge=1)


class ThreadInputRequest(BaseModel):
    mode: Literal["ask", "steer", "follow_up"]
    text: str = Field(..., min_length=1)
    expected_revision: int = Field(..., ge=1)


class BranchCommandRequest(BaseModel):
    command: Literal["pause", "resume", "takeover", "stop_agent", "return_control"]
    expected_revision: int = Field(..., ge=1)


class CancelJobRequest(BaseModel):
    expected_revision: int = Field(..., ge=1)
    reason: str = Field(..., min_length=1)


class RevisionRequest(BaseModel):
    expected_revision: int = Field(..., ge=1)
    priority: Literal["x", "y"] | None = None
    min_x: int | None = Field(default=None, ge=0, le=100)


class HandoffDraftRequest(BaseModel):
    expected_revision: int = Field(..., ge=1)
    recommendation_version: int = Field(..., ge=1)
    candidate_ids: list[str]
