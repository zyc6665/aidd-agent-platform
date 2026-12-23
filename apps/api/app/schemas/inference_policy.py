"""项目推理策略与路由预览请求/响应模型（DEV12）。

字段与约束以 ``packages/contracts/arch-v2/openapi.json`` 的 ``policyPublish``
与 ``routePreview`` 操作为唯一真源。所有请求/响应数据模型均禁止多余字段。
"""

from __future__ import annotations

from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_validator

#: 部署标识/允许列表项的统一模式（与契约 ``pattern`` 一致）。
AllowedIdentifier = Annotated[
    str,
    StringConstraints(pattern=r"^[a-zA-Z][a-zA-Z0-9_.-]{0,63}$"),
]


class ModelPolicyPublishRequest(BaseModel):
    """发布项目推理策略请求体（内网交付线只接受 internal_only）。"""

    model_config = ConfigDict(extra="forbid")

    mode: Literal["internal_only"]
    external: Literal[False]
    allowed: list[AllowedIdentifier] = Field(..., min_length=1)
    preferred: AllowedIdentifier
    outbound_classes: list[Any] = Field(..., max_length=0)
    currency: Literal["CNY", "USD"]
    limit_minor: int = Field(..., ge=0)
    grant_ref: str = Field(..., min_length=1)

    @field_validator("external", mode="before")
    @classmethod
    def _require_strict_false(cls, value: Any) -> Any:
        """JSON 0/1 等宽松布尔值不接受：``external`` 必须严格为 false。"""
        if value is not False:
            raise ValueError("external 必须为 false")
        return value


class ModelPolicyPublishResponse(BaseModel):
    """发布策略成功回执（data 字段严格对齐契约）。"""

    model_config = ConfigDict(extra="forbid")

    policy_version: int = Field(..., ge=0)
    state: str = Field(..., min_length=1)


class RoutePreviewRequest(BaseModel):
    """路由预览请求体；只读，不实际发请求、不预留费用。"""

    model_config = ConfigDict(extra="forbid")

    context_ref: str = Field(..., min_length=1)
    role_ref: str = Field(..., min_length=1)
    policy_version: int = Field(..., ge=0)
    preference: str = Field(..., min_length=1)


class RoutePreviewResponse(BaseModel):
    """路由预览结果（data 字段严格对齐契约）。"""

    model_config = ConfigDict(extra="forbid")

    decision: Literal["allow", "block", "queue"]
    deployment: str | None
    reason: str = Field(..., min_length=1)
    estimated_minor: int = Field(..., ge=0)
    currency: str = Field(..., min_length=1)
    policy_version: int = Field(..., ge=0)


__all__ = [
    "AllowedIdentifier",
    "ModelPolicyPublishRequest",
    "ModelPolicyPublishResponse",
    "RoutePreviewRequest",
    "RoutePreviewResponse",
]
