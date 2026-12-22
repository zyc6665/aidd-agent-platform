"""Research Campaign v2.0 能力发现与预演响应模型（DEV06）。

字段与约束以 ``packages/contracts/arch-v2/openapi.json`` 为唯一真源：

* ``POST /api/v1/campaigns/{c}/preview`` 200 ``data``：``plan_ref``、``plan_digest``、
  ``scope_ref``、``cost_bound``、``blockers``、``inputs``（``additionalProperties: false``）；
* ``GET /api/v1/campaigns/{c}/capabilities`` 200 ``data``：``items``，每项只含
  ``id`` 与 ``version``（``additionalProperties: false``）。虚拟（内置）能力用
  ``version="virtual"`` 明确标识；真实工具若当前版本恰好为保留字 ``virtual``（或已带
  ``real:`` 前缀），契约版本包装为 ``real:<version>``，与同名虚拟能力共存且可区分
  （见 ``services/campaigns/capabilities.py``）。

请求模型 ``PreviewRequest`` 复用 ``app.schemas.campaigns``，不在此重复定义。
"""

from __future__ import annotations

from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field


class PreviewResponse(BaseModel):
    """只读预演响应数据（不含内部执行字段，模型不得追加额外字段）。"""

    model_config = ConfigDict(extra="forbid")

    plan_ref: str = Field(..., min_length=1)
    plan_digest: str = Field(..., min_length=1)
    scope_ref: str = Field(..., min_length=1)
    cost_bound: int = Field(..., ge=0)
    blockers: list[str] = Field(...)
    inputs: list[Annotated[str, Field(min_length=1)]] = Field(...)


class CapabilityItem(BaseModel):
    """能力目录条目：契约仅暴露 ``id`` / ``version`` 两字段。"""

    model_config = ConfigDict(extra="forbid")

    id: str = Field(..., min_length=1)
    version: str = Field(..., min_length=1)


class CapabilitiesResponse(BaseModel):
    """能力目录响应数据。"""

    model_config = ConfigDict(extra="forbid")

    items: list[CapabilityItem] = Field(...)


__all__ = [
    "CapabilitiesResponse",
    "CapabilityItem",
    "PreviewResponse",
]
