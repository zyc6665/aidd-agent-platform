"""Research Campaign v2.0 技能清单响应模型（A16）。

字段与约束以 ``packages/contracts/arch-v2/openapi.json`` 为唯一真源：
``GET /api/v1/campaigns/{c}/skills`` 200 ``data`` 为 ``{"items": [...]}``，
每项仅含 ``skill_ref`` / ``summary`` / ``requirements`` / ``state`` 四个字段
（``additionalProperties: false``）。``state`` 投影为 ``available`` /
``unavailable`` / ``revoked``。
"""

from __future__ import annotations

from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field


class CampaignSkillItem(BaseModel):
    """技能清单条目（字段严格，不多不少）。"""

    model_config = ConfigDict(extra="forbid")

    skill_ref: str = Field(..., min_length=1)
    summary: str = Field(..., min_length=1)
    requirements: list[Annotated[str, Field(min_length=1)]] = Field(...)
    state: str = Field(..., min_length=1)


class CampaignSkillsResponse(BaseModel):
    """技能清单响应数据。"""

    model_config = ConfigDict(extra="forbid")

    items: list[CampaignSkillItem] = Field(...)


__all__ = [
    "CampaignSkillItem",
    "CampaignSkillsResponse",
]
