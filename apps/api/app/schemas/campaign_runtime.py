"""研究运行时请求/响应模型（DEV05 / 设计 v2.0 §7.2）。

字段与约束以 ``packages/contracts/arch-v2/openapi.json`` 为唯一真源：仅补充
``authorize`` / ``revoke`` 的响应结构，读写状态复用
``app.schemas.campaigns`` 中的 ``CampaignStateResponse`` / ``CampaignBudget``。
"""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field


class AuthorizeResponse(BaseModel):
    """``POST /campaigns/{c}/authorize`` 的 202 数据体。"""

    grant_id: str = Field(..., min_length=1)
    intent_id: str = Field(..., min_length=1)
    state: str = Field(..., min_length=1)


class RevokeGrantRequest(BaseModel):
    """``POST /campaigns/{c}/grants/{g}/revoke`` 请求体。"""

    model_config = ConfigDict(extra="forbid")

    expected_revision: int = Field(..., ge=1)
    reason: str = Field(..., min_length=1)


class RevokeGrantResponse(BaseModel):
    """``POST /campaigns/{c}/grants/{g}/revoke`` 的 202 数据体。"""

    status: str = Field(..., min_length=1)
    unsettled_jobs: list[str]


class CampaignEventEnvelope(BaseModel):
    """SSE ``data:`` 承载的事件信封（``at`` 为带 Z 的 UTC ISO 字符串）。"""

    campaign_id: str = Field(..., min_length=1)
    seq: int = Field(..., ge=0)
    revision: int = Field(..., ge=0)
    type: str = Field(..., min_length=1)
    at: str = Field(..., min_length=1)
    correlation_id: str
    data: dict = Field(default_factory=dict)


__all__ = [
    "AuthorizeResponse",
    "CampaignEventEnvelope",
    "RevokeGrantRequest",
    "RevokeGrantResponse",
]
