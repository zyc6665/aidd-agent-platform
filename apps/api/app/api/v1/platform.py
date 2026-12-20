"""Phase C 平台集成 HTTP 接口骨架（设计 v2.0 §3–§7）。

覆盖 C 阶段 13 个端点（8 个 POST、5 个 GET）。当前全部仅返回 501 占位，真实实现与
鉴权/项目成员校验/业务逻辑在后续 Wave 补齐；路由**不在** ``api/v1/__init__.py`` 中
注册，接入需单独变更。

约定：所有 POST 携带必填 ``X-Idempotency-Key`` 请求头；``memoryRevision``、
``release`` 与 ``inferenceReconcile`` 另需必填 ``If-Match``；所有响应均通过
``ApiEnvelope[T]`` 统一信封。
"""

from __future__ import annotations

from typing import NoReturn

from fastapi import APIRouter, Header, HTTPException, Query

from app.schemas.collaboration import ApiEnvelope
from app.schemas.platform import (
    AnalysisRequest,
    AnalysisResponse,
    AnalysisStateResponse,
    DeploymentsResponse,
    ImpactResponse,
    InferenceReconcileRequest,
    InferenceReconcileResponse,
    MemoriesResponse,
    MemoryRevisionRequest,
    MemoryRevisionResponse,
    PreviewAnalysisRequest,
    PreviewAnalysisResponse,
    PreviewReleaseRequest,
    PreviewReleaseResponse,
    ReleaseRequest,
    ReleaseResponse,
    RoundDraftRequest,
    RoundDraftResponse,
    SimEventRequest,
    SimulateResponse,
    SimulationRecordResponse,
)

router = APIRouter()

_SKELETON_DETAIL = "Wave 1 skeleton"


def _not_implemented() -> NoReturn:
    """统一抛出 501 占位响应。"""
    raise HTTPException(status_code=501, detail=_SKELETON_DETAIL)


# ---------------------------------------------------------------------------
# 隔离分析（C06 / C05 / C08）
# ---------------------------------------------------------------------------


@router.post(
    "/campaigns/{c}/analyses/preview",
    response_model=ApiEnvelope[PreviewAnalysisResponse],
)
async def preview_analysis(
    c: str,
    payload: PreviewAnalysisRequest,
    idempotency_key: str = Header(..., alias="X-Idempotency-Key", min_length=1),
) -> dict[str, object]:
    """只读预演隔离分析，不派发任何实验作业。"""
    _not_implemented()


@router.post(
    "/campaigns/{c}/analyses",
    status_code=202,
    response_model=ApiEnvelope[AnalysisResponse],
)
async def submit_analysis(
    c: str,
    payload: AnalysisRequest,
    idempotency_key: str = Header(..., alias="X-Idempotency-Key", min_length=1),
) -> dict[str, object]:
    """指定预演摘要并复查授权后提交隔离分析。"""
    _not_implemented()


@router.get(
    "/campaigns/{c}/analyses/{id}",
    response_model=ApiEnvelope[AnalysisStateResponse],
)
async def get_analysis_state(c: str, id: str) -> dict[str, object]:
    """读取分析代码版本、执行状态、输出检查与合格产物引用。"""
    _not_implemented()


# ---------------------------------------------------------------------------
# 项目记忆（C07）
# ---------------------------------------------------------------------------


@router.get(
    "/projects/{p}/memories",
    response_model=ApiEnvelope[MemoriesResponse],
)
async def list_memories(
    p: str,
    subject: str = Query(default=None, min_length=1),
    as_of: str = Query(default=None, min_length=1),
    kind: str = Query(default=None, min_length=1),
    cursor: str = Query(default=None, min_length=1),
) -> dict[str, object]:
    """按 subject、as_of、kind、cursor 检索项目记忆。"""
    _not_implemented()


@router.post(
    "/projects/{p}/memory-revisions",
    status_code=201,
    response_model=ApiEnvelope[MemoryRevisionResponse],
)
async def create_memory_revision(
    p: str,
    payload: MemoryRevisionRequest,
    idempotency_key: str = Header(..., alias="X-Idempotency-Key", min_length=1),
    if_match: str = Header(..., alias="If-Match", min_length=1),
) -> dict[str, object]:
    """追加更正原因与来源并返回受影响引用。"""
    _not_implemented()


# ---------------------------------------------------------------------------
# 发布与部署（C01 / C10 / C09）
# ---------------------------------------------------------------------------


@router.post(
    "/projects/{p}/releases/preview",
    response_model=ApiEnvelope[PreviewReleaseResponse],
)
async def preview_release(
    p: str,
    payload: PreviewReleaseRequest,
    idempotency_key: str = Header(..., alias="X-Idempotency-Key", min_length=1),
) -> dict[str, object]:
    """解析发布依赖并列出不兼容项。"""
    _not_implemented()


@router.post(
    "/projects/{p}/releases",
    status_code=201,
    response_model=ApiEnvelope[ReleaseResponse],
)
async def create_release(
    p: str,
    payload: ReleaseRequest,
    idempotency_key: str = Header(..., alias="X-Idempotency-Key", min_length=1),
    if_match: str = Header(..., alias="If-Match", min_length=1),
) -> dict[str, object]:
    """绑定已核配置摘要并记录生效策略。"""
    _not_implemented()


@router.get(
    "/projects/{p}/deployments",
    response_model=ApiEnvelope[DeploymentsResponse],
)
async def list_deployments(p: str) -> dict[str, object]:
    """返回可见部署及健康、队列、限制（过滤凭据）。"""
    _not_implemented()


# ---------------------------------------------------------------------------
# 回流模拟（C12 / C13）
# ---------------------------------------------------------------------------


@router.post(
    "/projects/{p}/feedback-sim/events",
    response_model=ApiEnvelope[SimulateResponse],
)
async def simulate_feedback_event(
    p: str,
    payload: SimEventRequest,
    idempotency_key: str = Header(..., alias="X-Idempotency-Key", min_length=1),
) -> dict[str, object]:
    """接收隔离模拟事件并返回 applied/pending/duplicate/quarantined/conflict。"""
    _not_implemented()


@router.get(
    "/projects/{p}/feedback-sim/records/{id}",
    response_model=ApiEnvelope[SimulationRecordResponse],
)
async def get_simulation_record(p: str, id: str) -> dict[str, object]:
    """读取修订、撤回及影响清单。"""
    _not_implemented()


# ---------------------------------------------------------------------------
# 推理对账 / 影响 / 下一轮（C16 / C17 / C18）
# ---------------------------------------------------------------------------


@router.post(
    "/projects/{p}/model-attempts/{id}/reconcile",
    response_model=ApiEnvelope[InferenceReconcileResponse],
)
async def reconcile_inference_attempt(
    p: str,
    id: str,
    payload: InferenceReconcileRequest,
    idempotency_key: str = Header(..., alias="X-Idempotency-Key", min_length=1),
    if_match: str = Header(..., alias="If-Match", min_length=1),
) -> dict[str, object]:
    """按推理服务回单对账。"""
    _not_implemented()


@router.get(
    "/campaigns/{c}/impacts/{event}",
    response_model=ApiEnvelope[ImpactResponse],
)
async def get_impact(
    c: str,
    event: str,
    cursor: str = Query(default=None, min_length=1),
    limit: str = Query(default=None, min_length=1),
) -> dict[str, object]:
    """查看修订影响与复核提示。"""
    _not_implemented()


@router.post(
    "/campaigns/{c}/round-drafts",
    status_code=201,
    response_model=ApiEnvelope[RoundDraftResponse],
)
async def create_round_draft(
    c: str,
    payload: RoundDraftRequest,
    idempotency_key: str = Header(..., alias="X-Idempotency-Key", min_length=1),
) -> dict[str, object]:
    """按最新有效水位生成下一轮草案（不创建作业）。"""
    _not_implemented()
