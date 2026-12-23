"""项目推理策略发布与路由预览 HTTP 接口（DEV12 / 设计 v2.0 推理专篇）。

路由注册在 ``api/v1/__init__.py``，与研究任务路由共用
``AIDD_RESEARCH_MODE_ENABLED`` feature flag；路径写全、无额外 prefix。

* ``POST /projects/{p}/model-policies``：项目 owner 发布不可变策略版本；
  ``X-Idempotency-Key`` 与 ``If-Match`` 必填，首版 ``If-Match: 0``；版本失配
  409 ``STALE_POLICY_VERSION``。
* ``POST /projects/{p}/model-routes/preview``：项目读角色只读预览；不写业务
  记录、不调用外部/供应商、不预留费用；撤权/策略越界/候选不可用时显式 block。

权限校验放在 FastAPI 依赖中，因而先于 ``@idempotent_route`` 执行：成员被撤权
后使用旧幂等键重放也会被当前权限复验拒绝。
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, Header, Request
from fastapi.responses import JSONResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.dependencies import get_current_user
from app.common.responses import error_response, success_response
from app.database.session import get_db
from app.middleware.idempotency import idempotent_route
from app.models.users import User
from app.schemas.collaboration import ApiEnvelope
from app.schemas.inference_policy import (
    ModelPolicyPublishRequest,
    ModelPolicyPublishResponse,
    RoutePreviewRequest,
    RoutePreviewResponse,
)
from app.services.inference import policy as policy_service
from app.services.project_access import require_project_role

router = APIRouter()

READ_ROLES = {"viewer", "runner", "editor", "owner"}
OWNER_ROLES = {"owner"}


async def require_project_owner_access(
    p: str,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> None:
    """策略发布权限：项目 owner（平台 admin 由 require_project_role 绕过）。"""
    await require_project_role(
        db,
        project_id=p,
        user=current_user,
        allowed_roles=OWNER_ROLES,
    )


async def require_project_read_access(
    p: str,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> None:
    """路由预览权限：项目读角色（含 viewer）。"""
    await require_project_role(
        db,
        project_id=p,
        user=current_user,
        allowed_roles=READ_ROLES,
    )


def _service_error_response(exc: policy_service.PolicyServiceError) -> JSONResponse:
    """按契约 ``Error`` 信封返回 409/422：``data={reason, fields}``，无额外字段。"""
    content = error_response(message=exc.message, code=exc.status_code, detail=None)
    content["data"] = {"reason": exc.reason, "fields": list(exc.fields)}
    return JSONResponse(status_code=exc.status_code, content=content)


@router.post(
    "/projects/{p}/model-policies",
    response_model=ApiEnvelope[ModelPolicyPublishResponse],
    dependencies=[Depends(require_project_owner_access)],
)
@idempotent_route(
    path_template="/api/v1/projects/{p}/model-policies",
    resource_type="model_policy",
)
async def publish_model_policy(
    p: str,
    payload: ModelPolicyPublishRequest,
    request: Request,
    idempotency_key: str = Header(..., alias="X-Idempotency-Key", min_length=1),
    if_match: str = Header(..., alias="If-Match", min_length=1),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> object:
    """发布项目推理策略版本；成功返回 ``{policy_version, state}``。"""
    try:
        result = await policy_service.publish_model_policy(
            db,
            project_id=p,
            actor_id=str(current_user.id),
            payload=payload,
            if_match_header=if_match,
        )
    except policy_service.PolicyServiceError as exc:
        return _service_error_response(exc)
    return success_response(data=result.to_dict())


@router.post(
    "/projects/{p}/model-routes/preview",
    response_model=ApiEnvelope[RoutePreviewResponse],
    dependencies=[Depends(require_project_read_access)],
)
@idempotent_route(
    path_template="/api/v1/projects/{p}/model-routes/preview",
    resource_type="model_route_preview",
)
async def preview_model_route(
    p: str,
    payload: RoutePreviewRequest,
    request: Request,
    idempotency_key: str = Header(..., alias="X-Idempotency-Key", min_length=1),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> object:
    """只读预览项目路由决策；不实际发请求、不预留费用。"""
    try:
        result = await policy_service.route_preview(
            db,
            project_id=p,
            payload=payload,
        )
    except policy_service.PolicyServiceError as exc:
        return _service_error_response(exc)
    return success_response(data=result.to_dict())


__all__ = [
    "OWNER_ROLES",
    "READ_ROLES",
    "preview_model_route",
    "publish_model_policy",
    "require_project_owner_access",
    "require_project_read_access",
    "router",
]
