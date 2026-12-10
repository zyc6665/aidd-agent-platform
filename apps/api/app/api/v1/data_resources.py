"""Professional data resource catalog APIs (DATA-04 / H-02 / D-06).

端点分两组注册：

- ``router``（前缀 ``/resources``）：资源目录 CRUD 与资源关联；
- ``project_router``（前缀 ``/projects``）：项目已绑定的资源列表。

领域逻辑集中在 :mod:`app.services.data_resources`，本模块只负责 HTTP 语义、
权限入口与统一响应信封。
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, Query
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.dependencies import get_current_user
from app.common.responses import paginated_response, success_response
from app.common.search import DEFAULT_KEYWORD_MAX_LENGTH
from app.common.time import isoformat_utc
from app.database.session import get_db
from app.models.users import User
from app.schemas.data_resources import (
    DataResourceCreate,
    DataResourceRefCreate,
    DataResourceUpdate,
)
from app.services import data_resources as resources_service

router = APIRouter()
project_router = APIRouter()


@router.get("", response_model=dict)
async def list_resources(
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=200),
    resource_type: str | None = Query(None, max_length=32),
    keyword: str | None = Query(None, max_length=DEFAULT_KEYWORD_MAX_LENGTH),
    status: str | None = Query(None, max_length=32),
    update_status: str | None = Query(None, max_length=16),
    visibility: str | None = Query(None, max_length=16),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    items, total = await resources_service.list_resources(
        db,
        user=current_user,
        page=page,
        page_size=page_size,
        resource_type=resource_type,
        keyword=keyword,
        status=status,
        update_status=update_status,
        visibility=visibility,
    )
    return paginated_response(
        items=[resources_service.serialize_resource(item) for item in items],
        total=total,
        page=page,
        page_size=page_size,
    )


@router.post("", response_model=dict)
async def create_resource(
    data: DataResourceCreate,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    resource = await resources_service.create_resource(
        db, data=data, user=current_user
    )
    return success_response(
        data=resources_service.serialize_resource(resource),
        message="数据资源已创建",
    )


@router.get("/{resource_id}", response_model=dict)
async def get_resource(
    resource_id: str,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    resource = await resources_service.get_resource(
        db, resource_id=resource_id, user=current_user
    )
    return success_response(data=resources_service.serialize_resource(resource))


@router.patch("/{resource_id}", response_model=dict)
async def update_resource(
    resource_id: str,
    data: DataResourceUpdate,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    resource = await resources_service.update_resource(
        db, resource_id=resource_id, data=data, user=current_user
    )
    return success_response(
        data=resources_service.serialize_resource(resource),
        message="数据资源已更新",
    )


@router.delete("/{resource_id}", response_model=dict)
async def delete_resource(
    resource_id: str,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    resource = await resources_service.soft_delete_resource(
        db, resource_id=resource_id, user=current_user
    )
    return success_response(
        data={
            "resource_id": resource.resource_id,
            "deleted_at": isoformat_utc(resource.deleted_at),
            "version": resource.version,
        },
        message="数据资源已删除",
    )


@router.post("/{resource_id}/refs", response_model=dict)
async def create_resource_ref(
    resource_id: str,
    data: DataResourceRefCreate,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    ref = await resources_service.create_ref(
        db, resource_id=resource_id, data=data, user=current_user
    )
    return success_response(
        data=resources_service.serialize_ref(ref),
        message="数据资源关联已创建",
    )


@router.get("/{resource_id}/refs", response_model=dict)
async def list_resource_refs(
    resource_id: str,
    project_id: str | None = Query(None, max_length=40),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    refs = await resources_service.list_refs(
        db,
        resource_id=resource_id,
        user=current_user,
        project_id=project_id,
    )
    return success_response(
        data=[resources_service.serialize_ref(ref) for ref in refs]
    )


@router.delete("/{resource_id}/refs/{resource_ref_id}", response_model=dict)
async def delete_resource_ref(
    resource_id: str,
    resource_ref_id: str,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    await resources_service.delete_ref(
        db,
        resource_id=resource_id,
        resource_ref_id=resource_ref_id,
        user=current_user,
    )
    return success_response(
        data={"resource_id": resource_id, "resource_ref_id": resource_ref_id},
        message="数据资源关联已删除",
    )


@project_router.get("/{project_id}/resources", response_model=dict)
async def list_project_resources(
    project_id: str,
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=200),
    resource_type: str | None = Query(None, max_length=32),
    keyword: str | None = Query(None, max_length=DEFAULT_KEYWORD_MAX_LENGTH),
    status: str | None = Query(None, max_length=32),
    update_status: str | None = Query(None, max_length=16),
    visibility: str | None = Query(None, max_length=16),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    items, total = await resources_service.list_project_resources(
        db,
        project_id=project_id,
        user=current_user,
        page=page,
        page_size=page_size,
        resource_type=resource_type,
        keyword=keyword,
        status=status,
        update_status=update_status,
        visibility=visibility,
    )
    return paginated_response(
        items=[resources_service.serialize_resource(item) for item in items],
        total=total,
        page=page,
        page_size=page_size,
    )
