"""研究任务工作台读取模型（DEV04：campaigns / members）。

字段与约束以 ``packages/contracts/arch-v2/openapi.json`` 为唯一真源：
- ``GET /api/v1/projects/{p}/campaigns`` data：``{items: [{campaign_id, revision, status}]}``
- ``GET /api/v1/campaigns/{c}/members`` data：``{roster_version, items: [{instance_id,
  thread_id, mode, member_epoch, status}]}``

所有对象均 ``additionalProperties: false``（``extra="forbid"``），字段不多不少。
"""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field


class CampaignListItem(BaseModel):
    model_config = ConfigDict(extra="forbid")

    campaign_id: str = Field(..., min_length=1)
    revision: int = Field(..., ge=0)
    status: str = Field(..., min_length=1)


class CampaignListResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    items: list[CampaignListItem]


class CampaignMemberItem(BaseModel):
    model_config = ConfigDict(extra="forbid")

    instance_id: str = Field(..., min_length=1)
    thread_id: str = Field(..., min_length=1)
    mode: str = Field(..., min_length=1)
    member_epoch: int = Field(..., ge=0)
    status: str = Field(..., min_length=1)


class CampaignMembersResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    roster_version: int = Field(..., ge=0)
    items: list[CampaignMemberItem]


__all__ = [
    "CampaignListItem",
    "CampaignListResponse",
    "CampaignMemberItem",
    "CampaignMembersResponse",
]
