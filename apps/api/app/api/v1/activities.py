"""活性数据与导入批次 API（DATA-02-3 / DATA-03-4）。

端点都挂在项目下：

- ``POST   /projects/{project_id}/activities:import``：批量导入（结构化行 / CSV）；
- ``GET    /projects/{project_id}/activities``：分页查询；
- ``DELETE /projects/{project_id}/activities/{activity_id}``：软删除；
- ``GET    /projects/{project_id}/import-batches``：批次列表；
- ``GET    /projects/{project_id}/import-batches/{import_batch_id}``：批次详情；
- ``GET    /projects/{project_id}/import-batches/{import_batch_id}/errors``：逐行错误。

领域逻辑集中在 :mod:`app.services.activities`，本模块只负责 HTTP 语义、
参数长度约束与统一响应信封。
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, Query
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.dependencies import get_current_user
from app.common.responses import paginated_response, success_response
from app.database.session import get_db
from app.models.users import User
from app.schemas.activities import ActivityImportRequest
from app.services import activities as activities_service

project_router = APIRouter()


@project_router.post("/{project_id}/activities:import", response_model=dict)
async def import_activities(
    project_id: str,
    data: ActivityImportRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    batch, errors = await activities_service.import_activities(
        db, project_id=project_id, data=data, user=current_user
    )
    return success_response(
        data={
            "batch": activities_service.serialize_import_batch(batch),
            "inserted_count": batch.success_rows,
            "errors": [
                activities_service.serialize_import_error(error) for error in errors
            ],
        },
        message="活性数据导入完成",
    )


@project_router.get("/{project_id}/activities", response_model=dict)
async def list_activities(
    project_id: str,
    compound_id: str | None = Query(None, max_length=40),
    candidate_id: str | None = Query(None, max_length=40),
    target_id: str | None = Query(None, max_length=40),
    metric_code: str | None = Query(None, max_length=32),
    assay_name: str | None = Query(None, max_length=300),
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=200),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    items, total = await activities_service.list_activities(
        db,
        project_id=project_id,
        user=current_user,
        compound_id=compound_id,
        candidate_id=candidate_id,
        target_id=target_id,
        metric_code=metric_code,
        assay_name=assay_name,
        page=page,
        page_size=page_size,
    )
    return paginated_response(
        items=[activities_service.serialize_activity(item) for item in items],
        total=total,
        page=page,
        page_size=page_size,
    )


@project_router.delete("/{project_id}/activities/{activity_id}", response_model=dict)
async def delete_activity(
    project_id: str,
    activity_id: str,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    record = await activities_service.soft_delete_activity(
        db, project_id=project_id, activity_id=activity_id, user=current_user
    )
    return success_response(
        data=activities_service.serialize_activity(record),
        message="活性记录已删除",
    )


@project_router.get("/{project_id}/import-batches", response_model=dict)
async def list_import_batches(
    project_id: str,
    business_type: str | None = Query(None, max_length=32),
    status: str | None = Query(None, max_length=16),
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=200),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    items, total = await activities_service.list_import_batches(
        db,
        project_id=project_id,
        user=current_user,
        business_type=business_type,
        status=status,
        page=page,
        page_size=page_size,
    )
    return paginated_response(
        items=[activities_service.serialize_import_batch(item) for item in items],
        total=total,
        page=page,
        page_size=page_size,
    )


@project_router.get("/{project_id}/import-batches/{import_batch_id}", response_model=dict)
async def get_import_batch(
    project_id: str,
    import_batch_id: str,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    batch = await activities_service.load_import_batch(
        db, project_id=project_id, import_batch_id=import_batch_id, user=current_user
    )
    error_count = await activities_service.count_import_errors(
        db, import_batch_id=batch.import_batch_id
    )
    payload = activities_service.serialize_import_batch(batch)
    payload["error_count"] = error_count
    return success_response(data=payload)


@project_router.get(
    "/{project_id}/import-batches/{import_batch_id}/errors", response_model=dict
)
async def list_import_errors(
    project_id: str,
    import_batch_id: str,
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=200),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    items, total = await activities_service.list_import_errors(
        db,
        project_id=project_id,
        import_batch_id=import_batch_id,
        user=current_user,
        page=page,
        page_size=page_size,
    )
    return paginated_response(
        items=[activities_service.serialize_import_error(item) for item in items],
        total=total,
        page=page,
        page_size=page_size,
    )
