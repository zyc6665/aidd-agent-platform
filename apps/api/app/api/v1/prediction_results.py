"""预测结果 API（ADMET-05 / G3 / D-05 / D-08）。

端点都挂在项目下（``/projects/{project_id}/prediction-results``）：

- ``POST .../prediction-results:batch``：批量写入一次任务运行的指标集；
- ``GET  .../prediction-results``：分页查询；
- ``POST .../prediction-results:screen``：候选物多指标筛查与排序。

领域逻辑集中在 :mod:`app.services.prediction_results`，本模块只负责 HTTP
语义、参数校验与统一响应信封。
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, Query
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.dependencies import get_current_user
from app.common.responses import paginated_response, success_response
from app.database.session import get_db
from app.models.users import User
from app.schemas.prediction_results import (
    PredictionResultBatchCreate,
    PredictionScreenRequest,
)
from app.services import prediction_results as prediction_results_service

project_router = APIRouter()


@project_router.post("/{project_id}/prediction-results:batch", response_model=dict)
async def record_prediction_results(
    project_id: str,
    data: PredictionResultBatchCreate,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    records = await prediction_results_service.record_prediction_results(
        db, project_id=project_id, data=data, user=current_user
    )
    return success_response(
        data={
            "task_id": data.task_id,
            "candidate_id": data.candidate_id,
            "target_id": data.target_id,
            "items": [
                prediction_results_service.serialize_prediction_result(record)
                for record in records
            ],
            "recorded_count": len(records),
        },
        message="预测结果已写入",
    )


@project_router.get("/{project_id}/prediction-results", response_model=dict)
async def list_prediction_results(
    project_id: str,
    task_id: str | None = Query(None, max_length=40),
    candidate_id: str | None = Query(None, max_length=40),
    target_id: str | None = Query(None, max_length=40),
    metric_group: str | None = Query(None, max_length=32),
    metric_code: str | None = Query(None, max_length=64),
    verdict: str | None = Query(None, max_length=16),
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=200),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    items, total = await prediction_results_service.list_prediction_results(
        db,
        project_id=project_id,
        user=current_user,
        task_id=task_id,
        candidate_id=candidate_id,
        target_id=target_id,
        metric_group=metric_group,
        metric_code=metric_code,
        verdict=verdict,
        page=page,
        page_size=page_size,
    )
    return paginated_response(
        items=[
            prediction_results_service.serialize_prediction_result(item)
            for item in items
        ],
        total=total,
        page=page,
        page_size=page_size,
    )


@project_router.post("/{project_id}/prediction-results:screen", response_model=dict)
async def screen_prediction_results(
    project_id: str,
    data: PredictionScreenRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    items, total = await prediction_results_service.screen_prediction_results(
        db, project_id=project_id, data=data, user=current_user
    )
    return success_response(
        data={
            "items": items,
            "total": total,
            "limit": data.limit,
            "offset": data.offset,
        },
        message="预测结果筛查完成",
    )
