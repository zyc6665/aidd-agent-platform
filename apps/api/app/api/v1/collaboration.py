"""AI 协作运行时 HTTP 接口骨架（Phase B / 设计 v2.0 §6.2）。

覆盖 B 阶段 12 个端点（7 个 POST、5 个 GET）。当前全部仅返回 501 占位，真实实现与
鉴权/项目成员校验/业务逻辑在后续 Wave 补齐；路由**不在** ``api/v1/__init__.py`` 中
注册，接入需单独变更。

约定：所有 POST 携带必填 ``X-Idempotency-Key`` 请求头；``definitionVersion`` 与
``modelBinding`` 另需必填 ``If-Match``；所有响应均通过 ``ApiEnvelope[T]`` 统一信封。
路径参数 ``p/c/d/m/t/v/i/id`` 分别为项目、Campaign、定义、成员、线程、建议版本、
问题与变更单引用。
"""

from __future__ import annotations

from typing import NoReturn

from fastapi import APIRouter, Header, HTTPException, Query

from app.schemas.collaboration import (
    ActionReviewRequest,
    ActionReviewResponse,
    ApiEnvelope,
    BranchesResponse,
    CapacitySnapshotRequest,
    CapacitySnapshotResponse,
    DefinitionDraftRequest,
    DefinitionDraftResponse,
    DefinitionVersionRequest,
    DefinitionVersionResponse,
    ModelBindingRequest,
    ModelBindingResponse,
    ModelUsageResponse,
    PlanDeltaResponse,
    ResolveIssueRequest,
    ResolveIssueResponse,
    ReviewsResponse,
    SaveTemplateRequest,
    SaveTemplateResponse,
    TurnResponse,
)

router = APIRouter()

_SKELETON_DETAIL = "Wave 1 skeleton"


def _not_implemented() -> NoReturn:
    """统一抛出 501 占位响应。"""
    raise HTTPException(status_code=501, detail=_SKELETON_DETAIL)


# ---------------------------------------------------------------------------
# 专家定义与模板（B02 / B07）
# ---------------------------------------------------------------------------


@router.post(
    "/projects/{p}/agent-definitions/drafts",
    status_code=201,
    response_model=ApiEnvelope[DefinitionDraftResponse],
)
async def create_definition_draft(
    p: str,
    payload: DefinitionDraftRequest,
    idempotency_key: str = Header(..., alias="X-Idempotency-Key", min_length=1),
) -> dict[str, object]:
    """创建专家定义草案。"""
    _not_implemented()


@router.post(
    "/projects/{p}/agent-definitions/{d}/versions",
    status_code=201,
    response_model=ApiEnvelope[DefinitionVersionResponse],
)
async def create_definition_version(
    p: str,
    d: str,
    payload: DefinitionVersionRequest,
    idempotency_key: str = Header(..., alias="X-Idempotency-Key", min_length=1),
    if_match: str = Header(..., alias="If-Match", min_length=1),
) -> dict[str, object]:
    """固化项目专家定义版本。"""
    _not_implemented()


@router.post(
    "/campaigns/{c}/members/{m}/save-template",
    status_code=201,
    response_model=ApiEnvelope[SaveTemplateResponse],
)
async def save_member_template(
    c: str,
    m: str,
    payload: SaveTemplateRequest,
    idempotency_key: str = Header(..., alias="X-Idempotency-Key", min_length=1),
) -> dict[str, object]:
    """保存脱敏的项目模板草案。"""
    _not_implemented()


# ---------------------------------------------------------------------------
# 分支 / 轮次 / 复核 / 变更单（B01 / B05 / B06 / B10）
# ---------------------------------------------------------------------------


@router.get(
    "/campaigns/{c}/branches",
    response_model=ApiEnvelope[BranchesResponse],
)
async def list_branches(c: str) -> dict[str, object]:
    """读取分支、依赖、控制人与控制代次。"""
    _not_implemented()


@router.get(
    "/campaigns/{c}/threads/{t}/turns/{turn}",
    response_model=ApiEnvelope[TurnResponse],
)
async def get_turn(c: str, t: str, turn: str) -> dict[str, object]:
    """读取指定线程轮次的交付摘要与等待条件。"""
    _not_implemented()


@router.get(
    "/campaigns/{c}/reviews/{v}",
    response_model=ApiEnvelope[ReviewsResponse],
)
async def get_reviews(c: str, v: str) -> dict[str, object]:
    """读取指定建议版本的待复核问题。"""
    _not_implemented()


@router.post(
    "/campaigns/{c}/issues/{i}/resolutions",
    status_code=201,
    response_model=ApiEnvelope[ResolveIssueResponse],
)
async def resolve_issue(
    c: str,
    i: str,
    payload: ResolveIssueRequest,
    idempotency_key: str = Header(..., alias="X-Idempotency-Key", min_length=1),
) -> dict[str, object]:
    """登记异议处理意见与证据引用。"""
    _not_implemented()


@router.get(
    "/campaigns/{c}/plan-deltas/{id}",
    response_model=ApiEnvelope[PlanDeltaResponse],
)
async def get_plan_delta(c: str, id: str) -> dict[str, object]:
    """查询变更单的影响、复用/失效与授权边界。"""
    _not_implemented()


# ---------------------------------------------------------------------------
# 模型绑定与用量（B13 / B14）
# ---------------------------------------------------------------------------


@router.post(
    "/projects/{p}/model-bindings",
    response_model=ApiEnvelope[ModelBindingResponse],
)
async def save_model_binding(
    p: str,
    payload: ModelBindingRequest,
    idempotency_key: str = Header(..., alias="X-Idempotency-Key", min_length=1),
    if_match: str = Header(..., alias="If-Match", min_length=1),
) -> dict[str, object]:
    """按角色或实例保存模型偏好与回退序列。"""
    _not_implemented()


@router.get(
    "/projects/{p}/model-usage",
    response_model=ApiEnvelope[ModelUsageResponse],
)
async def get_model_usage(
    p: str,
    deployment_id: str = Query(default=None, min_length=1),
    role_ref: str = Query(default=None, min_length=1),
    from_: str = Query(default=None, alias="from", min_length=1),
    to: str = Query(default=None, min_length=1),
) -> dict[str, object]:
    """按部署端点与角色查询模型推理开销。"""
    _not_implemented()


# ---------------------------------------------------------------------------
# 容量快照与行动取舍（B15 / B16）
# ---------------------------------------------------------------------------


@router.post(
    "/campaigns/{c}/capacity-snapshots",
    status_code=201,
    response_model=ApiEnvelope[CapacitySnapshotResponse],
)
async def create_capacity_snapshot(
    c: str,
    payload: CapacitySnapshotRequest,
    idempotency_key: str = Header(..., alias="X-Idempotency-Key", min_length=1),
) -> dict[str, object]:
    """固定当前资源余量与可行性快照。"""
    _not_implemented()


@router.post(
    "/campaigns/{c}/action-reviews",
    status_code=201,
    response_model=ApiEnvelope[ActionReviewResponse],
)
async def create_action_review(
    c: str,
    payload: ActionReviewRequest,
    idempotency_key: str = Header(..., alias="X-Idempotency-Key", min_length=1),
) -> dict[str, object]:
    """追加行动取舍记录及理由。"""
    _not_implemented()
