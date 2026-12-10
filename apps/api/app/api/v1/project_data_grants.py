"""项目间数据授权与化合物项目引用 API（DATA-01-5 / G7）。

端点分两组注册，统一挂在 ``/projects/{project_id}`` 下：

- ``data-grants``：创建 / 出站与入站列表 / 撤销；
- ``compound-refs``：项目化合物引用列表 / 更新可见范围与标签 / 软删除。

领域逻辑集中在 :mod:`app.services.project_data_grants`，本模块只负责 HTTP
语义、权限入口与统一响应信封。
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, Query
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.dependencies import get_current_user
from app.common.responses import paginated_response, success_response
from app.database.session import get_db
from app.models.users import User
from app.schemas.project_data_grants import (
    CompoundProjectRefUpdate,
    CompoundRefVisibility,
    GrantStatus,
    ProjectDataGrantCreate,
    ProjectDataGrantRevoke,
    ResourceType,
)
from app.services import project_data_grants as grants_service

project_router = APIRouter()


# ---------------------------------------------------------------------------
# Data grants
# ---------------------------------------------------------------------------


@project_router.post("/{project_id}/data-grants", response_model=dict)
async def create_project_data_grant(
    project_id: str,
    data: ProjectDataGrantCreate,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    record, created = await grants_service.create_data_grant(
        db, project_id=project_id, data=data, user=current_user
    )
    await db.commit()
    await db.refresh(record)
    return success_response(
        data=grants_service.serialize_grant(record),
        message="数据授权已创建" if created else "相同授权已存在，已复用",
    )


@project_router.get("/{project_id}/data-grants", response_model=dict)
async def list_project_data_grants(
    project_id: str,
    direction: str = Query("outgoing", pattern="^(outgoing|incoming|all)$"),
    status: GrantStatus | None = Query(None),
    resource_type: ResourceType | None = Query(None),
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=200),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    records, total = await grants_service.list_data_grants(
        db,
        project_id=project_id,
        user=current_user,
        direction=direction,
        status=status,
        resource_type=resource_type,
        page=page,
        page_size=page_size,
    )
    return paginated_response(
        items=[grants_service.serialize_grant(record) for record in records],
        total=total,
        page=page,
        page_size=page_size,
    )


@project_router.post("/{project_id}/data-grants/{grant_id}:revoke", response_model=dict)
async def revoke_project_data_grant(
    project_id: str,
    grant_id: str,
    data: ProjectDataGrantRevoke | None = None,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    record = await grants_service.revoke_data_grant(
        db,
        project_id=project_id,
        grant_id=grant_id,
        user=current_user,
        remark=data.remark if data is not None else None,
    )
    await db.commit()
    await db.refresh(record)
    return success_response(
        data=grants_service.serialize_grant(record),
        message="数据授权已撤销",
    )


# ---------------------------------------------------------------------------
# Compound project refs
# ---------------------------------------------------------------------------


@project_router.get("/{project_id}/compound-refs", response_model=dict)
async def list_project_compound_refs(
    project_id: str,
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=200),
    visibility: CompoundRefVisibility | None = Query(None),
    include_deleted: bool = Query(False),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    records, total = await grants_service.list_compound_refs(
        db,
        project_id=project_id,
        user=current_user,
        page=page,
        page_size=page_size,
        visibility=visibility,
        include_deleted=include_deleted,
    )
    return paginated_response(
        items=[grants_service.serialize_compound_ref(record) for record in records],
        total=total,
        page=page,
        page_size=page_size,
    )


@project_router.patch("/{project_id}/compound-refs/{ref_id}", response_model=dict)
async def update_project_compound_ref(
    project_id: str,
    ref_id: str,
    data: CompoundProjectRefUpdate,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    record = await grants_service.update_compound_ref(
        db,
        project_id=project_id,
        ref_id=ref_id,
        data=data,
        user=current_user,
    )
    await db.commit()
    await db.refresh(record)
    return success_response(
        data=grants_service.serialize_compound_ref(record),
        message="化合物项目引用已更新",
    )


@project_router.delete("/{project_id}/compound-refs/{ref_id}", response_model=dict)
async def delete_project_compound_ref(
    project_id: str,
    ref_id: str,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    record = await grants_service.soft_delete_compound_ref(
        db,
        project_id=project_id,
        ref_id=ref_id,
        user=current_user,
    )
    await db.commit()
    await db.refresh(record)
    return success_response(
        data={
            "ref_id": record.ref_id,
            "deleted_at": grants_service.serialize_compound_ref(record)["deleted_at"],
        },
        message="化合物项目引用已删除",
    )
