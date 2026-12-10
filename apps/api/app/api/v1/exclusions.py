"""专利 / 既有分子排除清单 API（MOL-02-7 / G2）。

端点分两组注册：

- ``project_router``（前缀 ``/projects``）：项目内的清单列表与创建；
- ``router``：``/exclusion-lists/...`` 清单详情、条目与相似度过滤。

领域逻辑集中在 :mod:`app.services.exclusions`，本模块只负责 HTTP 语义、
权限入口与统一响应信封。
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, Query
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.dependencies import get_current_user
from app.common.responses import paginated_response, success_response
from app.common.search import DEFAULT_KEYWORD_MAX_LENGTH
from app.database.session import get_db
from app.models.users import User
from app.schemas.exclusions import (
    ExclusionFilterRequest,
    ExclusionItemBatchCreate,
    ExclusionListCreate,
    ExclusionListUpdate,
)
from app.services import exclusions as exclusions_service

router = APIRouter()
project_router = APIRouter()


@project_router.get("/{project_id}/exclusion-lists", response_model=dict)
async def list_project_exclusion_lists(
    project_id: str,
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=200),
    keyword: str | None = Query(None, max_length=DEFAULT_KEYWORD_MAX_LENGTH),
    status: str | None = Query(None, max_length=32),
    source_type: str | None = Query(None, max_length=32),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    items, total = await exclusions_service.list_exclusion_lists(
        db,
        project_id=project_id,
        user=current_user,
        page=page,
        page_size=page_size,
        keyword=keyword,
        status=status,
        source_type=source_type,
    )
    return paginated_response(
        items=[exclusions_service.serialize_exclusion_list(item) for item in items],
        total=total,
        page=page,
        page_size=page_size,
    )


@project_router.post("/{project_id}/exclusion-lists", response_model=dict)
async def create_project_exclusion_list(
    project_id: str,
    data: ExclusionListCreate,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    record = await exclusions_service.create_exclusion_list(
        db, project_id=project_id, data=data, user=current_user
    )
    _, item_count = await exclusions_service.get_exclusion_list(
        db, exclusion_list_id=record.exclusion_list_id, user=current_user
    )
    return success_response(
        data=exclusions_service.serialize_exclusion_list(
            record, item_count=item_count
        ),
        message="排除清单已创建",
    )


@router.get("/exclusion-lists/{exclusion_list_id}", response_model=dict)
async def get_exclusion_list(
    exclusion_list_id: str,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    record, item_count = await exclusions_service.get_exclusion_list(
        db, exclusion_list_id=exclusion_list_id, user=current_user
    )
    return success_response(
        data=exclusions_service.serialize_exclusion_list(
            record, item_count=item_count
        )
    )


@router.patch("/exclusion-lists/{exclusion_list_id}", response_model=dict)
async def update_exclusion_list(
    exclusion_list_id: str,
    data: ExclusionListUpdate,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    record = await exclusions_service.update_exclusion_list(
        db,
        exclusion_list_id=exclusion_list_id,
        data=data,
        user=current_user,
    )
    return success_response(
        data=exclusions_service.serialize_exclusion_list(record),
        message="排除清单已更新",
    )


@router.delete("/exclusion-lists/{exclusion_list_id}", response_model=dict)
async def delete_exclusion_list(
    exclusion_list_id: str,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    record = await exclusions_service.soft_delete_exclusion_list(
        db, exclusion_list_id=exclusion_list_id, user=current_user
    )
    return success_response(
        data={
            "exclusion_list_id": record.exclusion_list_id,
            "version": record.version,
        },
        message="排除清单已删除",
    )


@router.get("/exclusion-lists/{exclusion_list_id}/items", response_model=dict)
async def list_exclusion_items(
    exclusion_list_id: str,
    page: int = Query(1, ge=1),
    page_size: int = Query(50, ge=1, le=500),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    items, total = await exclusions_service.list_exclusion_items(
        db,
        exclusion_list_id=exclusion_list_id,
        user=current_user,
        page=page,
        page_size=page_size,
    )
    return paginated_response(
        items=[exclusions_service.serialize_exclusion_item(item) for item in items],
        total=total,
        page=page,
        page_size=page_size,
    )


@router.post("/exclusion-lists/{exclusion_list_id}/items", response_model=dict)
async def add_exclusion_items(
    exclusion_list_id: str,
    data: ExclusionItemBatchCreate,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    items = await exclusions_service.add_exclusion_items(
        db,
        exclusion_list_id=exclusion_list_id,
        items=data.items,
        user=current_user,
    )
    return success_response(
        data={
            "exclusion_list_id": exclusion_list_id,
            "items": [
                exclusions_service.serialize_exclusion_item(item) for item in items
            ],
            "added_count": len(items),
        },
        message="排除条目已导入",
    )


@router.delete(
    "/exclusion-lists/{exclusion_list_id}/items/{exclusion_item_id}",
    response_model=dict,
)
async def delete_exclusion_item(
    exclusion_list_id: str,
    exclusion_item_id: str,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    await exclusions_service.delete_exclusion_item(
        db,
        exclusion_list_id=exclusion_list_id,
        exclusion_item_id=exclusion_item_id,
        user=current_user,
    )
    return success_response(
        data={
            "exclusion_list_id": exclusion_list_id,
            "exclusion_item_id": exclusion_item_id,
        },
        message="排除条目已删除",
    )


@router.post("/exclusion-lists/{exclusion_list_id}:filter", response_model=dict)
async def filter_smiles_against_exclusion_list(
    exclusion_list_id: str,
    data: ExclusionFilterRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    result = await exclusions_service.filter_smiles_by_exclusion_list(
        db,
        smiles_list=data.smiles_list,
        exclusion_list_ids=[exclusion_list_id],
        user=current_user,
    )
    return success_response(data=result, message="相似性过滤完成")
