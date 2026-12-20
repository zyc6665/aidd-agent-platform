"""AI 协作运行时 HTTP 接口骨架（Phase B / 设计 v2.0 §6.2）。

覆盖 B 阶段 12 个端点（7 个 POST、5 个 GET）。当前全部仅返回 501 占位，真实实现与
鉴权/项目成员校验/信封封装在后续 Wave 补齐；路由**不在** ``api/v1/__init__.py`` 中
注册，接入需单独变更。

约定：所有 POST 携带 ``X-Idempotency-Key`` 请求头（由中间件/服务层处理）；路径参数
``p/c/d/m/t/v/i/id`` 分别为项目、Campaign、定义、成员、线程、建议版本、问题与变更单
引用。
"""

from __future__ import annotations

from typing import NoReturn

from fastapi import APIRouter, HTTPException, Query

from app.schemas.collaboration import (
    ActionReviewRequest,
    CapacitySnapshotRequest,
    DefinitionDraftRequest,
    DefinitionVersionRequest,
    ModelBindingRequest,
    ResolveIssueRequest,
    SaveTemplateRequest,
)

router = APIRouter()

_SKELETON_DETAIL = "Wave 1 skeleton"


def _not_implemented() -> NoReturn:
    """统一抛出 501 占位响应。"""
    raise HTTPException(status_code=501, detail=_SKELETON_DETAIL)


# ---------------------------------------------------------------------------
# 专家定义与模板（B02 / B07）
# ---------------------------------------------------------------------------


@router.post("/projects/{p}/agent-definitions/drafts", status_code=201)
async def create_definition_draft(
    p: str,
    payload: DefinitionDraftRequest,
) -> dict[str, object]:
    """创建专家定义草案。"""
    _not_implemented()


@router.post("/projects/{p}/agent-definitions/{d}/versions", status_code=201)
async def create_definition_version(
    p: str,
    d: str,
    payload: DefinitionVersionRequest,
) -> dict[str, object]:
    """固化项目专家定义版本。"""
    _not_implemented()


@router.post("/campaigns/{c}/members/{m}/save-template", status_code=201)
async def save_member_template(
    c: str,
    m: str,
    payload: SaveTemplateRequest,
) -> dict[str, object]:
    """保存脱敏的项目模板草案。"""
    _not_implemented()


# ---------------------------------------------------------------------------
# 分支 / 轮次 / 复核 / 变更单（B01 / B05 / B06 / B10）
# ---------------------------------------------------------------------------


@router.get("/campaigns/{c}/branches")
async def list_branches(c: str) -> dict[str, object]:
    """读取分支、依赖、控制人与控制代次。"""
    _not_implemented()


@router.get("/campaigns/{c}/threads/{t}/turns/{turn}")
async def get_turn(c: str, t: str, turn: str) -> dict[str, object]:
    """读取指定线程轮次的交付摘要与等待条件。"""
    _not_implemented()


@router.get("/campaigns/{c}/reviews/{v}")
async def get_reviews(c: str, v: str) -> dict[str, object]:
    """读取指定建议版本的待复核问题。"""
    _not_implemented()


@router.post("/campaigns/{c}/issues/{i}/resolutions", status_code=201)
async def resolve_issue(
    c: str,
    i: str,
    payload: ResolveIssueRequest,
) -> dict[str, object]:
    """登记异议处理意见与证据引用。"""
    _not_implemented()


@router.get("/campaigns/{c}/plan-deltas/{id}")
async def get_plan_delta(c: str, id: str) -> dict[str, object]:
    """查询变更单的影响、复用/失效与授权边界。"""
    _not_implemented()


# ---------------------------------------------------------------------------
# 模型绑定与用量（B13 / B14）
# ---------------------------------------------------------------------------


@router.post("/projects/{p}/model-bindings")
async def save_model_binding(
    p: str,
    payload: ModelBindingRequest,
) -> dict[str, object]:
    """按角色或实例保存模型偏好与回退序列。"""
    _not_implemented()


@router.get("/projects/{p}/model-usage")
async def get_model_usage(
    p: str,
    deployment_id: str | None = Query(default=None),
    role_ref: str | None = Query(default=None),
    from_: str | None = Query(default=None, alias="from"),
    to: str | None = Query(default=None),
) -> dict[str, object]:
    """按部署端点与角色查询模型推理开销。"""
    _not_implemented()


# ---------------------------------------------------------------------------
# 容量快照与行动取舍（B15 / B16）
# ---------------------------------------------------------------------------


@router.post("/campaigns/{c}/capacity-snapshots", status_code=201)
async def create_capacity_snapshot(
    c: str,
    payload: CapacitySnapshotRequest,
) -> dict[str, object]:
    """固定当前资源余量与可行性快照。"""
    _not_implemented()


@router.post("/campaigns/{c}/action-reviews", status_code=201)
async def create_action_review(
    c: str,
    payload: ActionReviewRequest,
) -> dict[str, object]:
    """追加行动取舍记录及理由。"""
    _not_implemented()
