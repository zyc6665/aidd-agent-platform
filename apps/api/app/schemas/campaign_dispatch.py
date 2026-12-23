"""研究任务工作流派发辅助模型（DEV07）。

定义公开接口与桥接服务的请求/响应辅助形状；取消接口使用本模块的严格请求
模型（``extra="forbid"``），契约真源为
``packages/contracts/arch-v2/openapi.json``。
"""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, ConfigDict, Field


class CancelJobRequest(BaseModel):
    """``POST /campaigns/{c}/jobs/{j}/cancel`` 的请求体（拒绝额外字段）。"""

    model_config = ConfigDict(extra="forbid")

    expected_revision: int = Field(..., ge=1)
    reason: str = Field(..., min_length=1)


class CancelJobResponse(BaseModel):
    """``POST /campaigns/{c}/jobs/{j}/cancel`` 的 202 data。"""

    model_config = ConfigDict(extra="forbid")

    job_id: str = Field(..., min_length=1)
    state: str = Field(..., min_length=1)


class IntentBindingResponse(BaseModel):
    """执行意图绑定结果（T2）的响应投影。"""

    model_config = ConfigDict(extra="forbid")

    intent_id: str = Field(..., min_length=1)
    workflow_run_id: str = Field(..., min_length=1)
    plan_digest: str = Field(..., min_length=1)
    step_key: str = Field(..., min_length=1)
    attempt: int = Field(..., ge=1)
    metadata: dict[str, Any] = Field(default_factory=dict)


__all__ = ["CancelJobRequest", "CancelJobResponse", "IntentBindingResponse"]
