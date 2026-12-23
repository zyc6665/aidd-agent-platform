"""Research Campaign v2.0 HTTP 接口（Wave 1 + DEV01）。

对齐设计 §7.2 的 A 阶段接口主干：``POST /projects/{p}/campaigns`` 与
``GET /projects/{p}/agent-definitions`` 已按契约实现（DEV01），其余端点仍返回
501 占位，真实实现与鉴权/项目成员校验在后续 Wave 补齐。路由**不在**
``api/v1/campaigns.py`` 内挂 feature flag，而是在 ``api/v1/__init__.py`` 注册时
统一用 ``AIDD_RESEARCH_MODE_ENABLED`` 包裹（关闭时整组研究路由 404）。

约定：所有 POST 携带 ``X-Idempotency-Key`` 请求头（创建端点强制必填并由
``idempotent_route`` 提供请求级幂等）；写请求体携带 ``expected_revision``；
路径参数 ``p/c/t/b/j/v`` 分别为项目、Campaign、线程、分支、作业与建议版本引用。
"""

from __future__ import annotations

from collections.abc import Callable, Coroutine
from typing import Any, NoReturn

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request, Response
from fastapi.responses import JSONResponse, StreamingResponse
from fastapi.routing import APIRoute
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.dependencies import get_current_user
from app.common.responses import success_response
from app.database.session import get_db
from app.middleware.idempotency import idempotent_route
from app.models.campaigns import Campaign
from app.models.users import User
from app.schemas.campaign_agent import CapabilitiesResponse, PreviewResponse
from app.schemas.campaign_runtime import (
    AuthorizeResponse,
    RevokeGrantRequest,
    RevokeGrantResponse,
)
from app.schemas.campaigns import (
    AgentDefinitionsResponse,
    AuthorizeRequest,
    BranchCommandRequest,
    CampaignCreateRequest,
    CampaignCreateResponse,
    CampaignStateResponse,
    HandoffDraftRequest,
    PreviewRequest,
    RevisionRequest,
    ThreadInputRequest,
)
from app.schemas.campaign_dispatch import CancelJobRequest
from app.schemas.collaboration import ApiEnvelope
from app.services.campaigns.creation import create_campaign as create_campaign_record
from app.services.campaigns.definitions import list_agent_definitions
from app.services.project_access import require_project_role

router = APIRouter()

READ_ROLES = {"viewer", "runner", "editor", "owner"}
WRITE_ROLES = {"runner", "editor", "owner"}

_SKELETON_DETAIL = "Wave 1 skeleton"


def _not_implemented() -> NoReturn:
    """统一抛出 501 占位响应。"""
    raise HTTPException(status_code=501, detail=_SKELETON_DETAIL)


async def require_project_write_access(
    p: str,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> None:
    """FastAPI 依赖：创建类幂等端点在进入幂等装饰器前复验项目写权限。

    FastAPI 先解析依赖再调用被 ``@idempotent_route`` 包装的端点函数，因此幂等
    重放也会先经过当前权限复验，被移出项目的成员无法用旧幂等键拿到缓存回执。
    """
    await require_project_role(
        db, project_id=p, user=current_user, allowed_roles=WRITE_ROLES
    )


async def require_campaign_write_access(
    c: str,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> Campaign:
    """FastAPI 依赖：在进入幂等装饰器前加载 Campaign 并复验项目写权限。

    FastAPI 先解析全部依赖再调用被 ``@idempotent_route`` 包装的端点函数，
    因此 ``authorize`` / ``revoke`` 的幂等重放（缓存 202 快照短路）也会先经过
    当前项目成员角色复验；成员被移除后同键重放不再返回旧回执。
    """
    from app.services.campaigns import runtime as runtime_service

    campaign = await runtime_service.load_campaign(db, c)
    await require_project_role(
        db,
        project_id=str(campaign.project_id),
        user=current_user,
        allowed_roles=WRITE_ROLES,
    )
    return campaign


async def require_campaign_read_access(
    c: str,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> Campaign:
    """FastAPI 依赖：在进入幂等装饰器前加载 Campaign 并复验项目读权限。

    FastAPI 先解析全部依赖再调用被 ``@idempotent_route`` 包装的端点函数，
    因此幂等重放（缓存 200 快照短路）也会先经过当前权限复验；被移出项目的
    成员无法用原幂等键拿到旧回执。
    """
    from app.services.campaigns import capabilities as capability_service

    campaign = await capability_service.load_campaign(db, c)
    if campaign is None:
        raise HTTPException(status_code=404, detail="Campaign 不存在")
    await require_project_role(
        db, project_id=campaign.project_id, user=current_user, allowed_roles=READ_ROLES
    )
    return campaign


def _parse_cursor_value(raw: str, field: str) -> int:
    """解析事件游标（非负整数）；非法值统一 400。"""
    try:
        value = int(str(raw).strip())
    except (TypeError, ValueError):
        raise HTTPException(
            status_code=400,
            detail={"reason": "INVALID_CURSOR", "fields": [field]},
        )
    if value < 0:
        raise HTTPException(
            status_code=400,
            detail={"reason": "INVALID_CURSOR", "fields": [field]},
        )
    return value


@router.post(
    "/projects/{p}/campaigns",
    status_code=201,
    response_model=ApiEnvelope[CampaignCreateResponse],
    dependencies=[Depends(require_project_write_access)],
)
@idempotent_route(path_template="/api/v1/projects/{p}/campaigns", resource_type="campaign")
async def create_campaign(
    p: str,
    payload: CampaignCreateRequest,
    request: Request,
    idempotency_key: str = Header(..., alias="X-Idempotency-Key", min_length=1),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> JSONResponse:
    """在项目下创建 Campaign、初始 Revision 与主线程。

    ``X-Idempotency-Key`` 必填；同键同文重放返回首响 201 快照，同键异文 409。
    成功固定返回 HTTP 201 与统一信封（data 含 campaign_id/thread_id/revision）。
    """
    created = await create_campaign_record(
        db,
        project_id=p,
        actor_id=str(current_user.id),
        goal=payload.goal,
        snapshot_ref=payload.snapshot_ref,
    )
    # 首响用 JSONResponse 显式带 201：幂等装饰器的快照会记录真实状态码，
    # 重放时才能还原同一个 201 而不是 200。
    return JSONResponse(
        status_code=201,
        content=success_response(
            data={
                "campaign_id": created.campaign_id,
                "thread_id": created.thread_id,
                "revision": created.revision,
            },
            code=201,
        ),
    )


@router.get(
    "/projects/{p}/agent-definitions",
    response_model=ApiEnvelope[AgentDefinitionsResponse],
)
async def get_agent_definitions(
    p: str,
    cursor: str = Query(default=None, min_length=1),
    q: str = Query(default=None, min_length=1),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict[str, object]:
    """读取 Phase A 获准的专家目录（支持 ``q`` 过滤与 offset ``cursor`` 分页）。"""
    await require_project_role(
        db, project_id=p, user=current_user, allowed_roles=READ_ROLES
    )
    return success_response(data=list_agent_definitions(q=q, cursor=cursor))


@router.get(
    "/campaigns/{c}",
    response_model=ApiEnvelope[CampaignStateResponse],
)
async def get_campaign(
    c: str,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict[str, object]:
    """读取 Campaign 可见状态、版本、事件序号、预算与当前建议版本。"""
    from app.services.campaigns import runtime as runtime_service

    campaign = await runtime_service.load_campaign(db, c)
    await require_project_role(
        db,
        project_id=str(campaign.project_id),
        user=current_user,
        allowed_roles=READ_ROLES,
    )
    data = await runtime_service.get_campaign_state(db, campaign)
    return success_response(data=data)


@router.post(
    "/campaigns/{c}/preview",
    response_model=ApiEnvelope[PreviewResponse],
)
@idempotent_route(
    path_template="/api/v1/campaigns/{c}/preview",
    resource_type="campaign_preview",
)
async def preview_campaign(
    c: str,
    payload: PreviewRequest,
    request: Request,
    idempotency_key: str = Header(..., alias="X-Idempotency-Key", min_length=1),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    campaign: Campaign = Depends(require_campaign_read_access),
) -> object:
    """只读预演当前修订的计划摘要、成本上界与阻塞项。

    ``X-Idempotency-Key`` 必填：同键同文重放首响 200 快照，同键异文 40905。
    版本不匹配返回 409 且 ``data.reason = STALE_REVISION``（不放行任何写入）。
    预演不创建/修改业务记录，也不派发任何作业。
    """
    from app.common.responses import error_response
    from app.services.campaigns import capabilities as capability_service
    from app.services.campaigns.commands import STALE_REVISION

    if payload.expected_revision != campaign.current_revision:
        content = error_response("版本已更新", code=409)
        content["data"] = {
            "reason": STALE_REVISION,
            "fields": ["expected_revision"],
        }
        return JSONResponse(status_code=409, content=content)

    revision = await capability_service.load_campaign_revision(
        db, str(campaign.id), int(campaign.current_revision)
    )
    if revision is None:
        raise HTTPException(status_code=404, detail="Campaign 修订不存在")
    result = await capability_service.compile_preview(
        db, campaign=campaign, revision=revision
    )
    return success_response(data=result.to_dict())


@router.get(
    "/campaigns/{c}/capabilities",
    response_model=ApiEnvelope[CapabilitiesResponse],
)
async def list_campaign_capabilities(
    c: str,
    cursor: str | None = Query(default=None, min_length=1),
    limit: str | None = Query(default=None, min_length=1),
    q: str | None = Query(default=None, min_length=1),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    campaign: Campaign = Depends(require_campaign_read_access),
) -> dict[str, object]:
    """查当前 Campaign 项目下统一可执行能力目录（真实可用工具 + 虚拟内置能力）。

    虚拟能力以 ``version="virtual"`` 明确标识；真实工具版本若与保留字 ``virtual``
    冲突则包装为 ``real:<version>``。停用/下架/非公开/失活/废弃版本工具不会出现在
    结果中。``cursor`` 为 offset 字符串，``limit`` 默认 50、上限 100；数字参数原始
    字符串长度超过 32 位或越界统一返回 422。
    """
    from app.services.campaigns import capabilities as capability_service

    data = await capability_service.list_capabilities(
        db, q=q, cursor=cursor, limit=limit
    )
    return success_response(data=data)


@router.post(
    "/campaigns/{c}/authorize",
    status_code=202,
    response_model=ApiEnvelope[AuthorizeResponse],
)
@idempotent_route(
    path_template="/api/v1/campaigns/{c}/authorize",
    resource_type="campaign_grant",
)
async def authorize_campaign(
    c: str,
    payload: AuthorizeRequest,
    request: Request,
    idempotency_key: str = Header(..., alias="X-Idempotency-Key", min_length=1),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    campaign: Campaign = Depends(require_campaign_write_access),
) -> JSONResponse:
    """一次授权并确认计划摘要；已授权后续任务沿用授权。"""
    from app.common.trace import get_trace_id
    from app.services.campaigns import runtime as runtime_service

    result = await runtime_service.authorize_campaign(
        db,
        campaign_id=str(campaign.id),
        actor_id=str(current_user.id),
        expected_revision=payload.expected_revision,
        plan_digest=payload.plan_digest,
        scope_ref=payload.scope_ref,
        budget_limit=payload.budget_limit,
        correlation_id=get_trace_id() or "",
    )
    return JSONResponse(
        status_code=202,
        content=success_response(
            data={
                "grant_id": result.grant_id,
                "intent_id": result.intent_id,
                "state": result.state,
            },
            code=202,
        ),
    )


@router.post("/campaigns/{c}/threads/{t}/inputs", status_code=202)
async def submit_thread_input(
    c: str,
    t: str,
    payload: ThreadInputRequest,
) -> dict[str, object]:
    """向指定线程提交输入，入口记录 received 并返回回执序号。"""
    _not_implemented()


@router.post("/campaigns/{c}/branches/{b}/commands", status_code=202)
async def post_branch_command(
    c: str,
    b: str,
    payload: BranchCommandRequest,
) -> dict[str, object]:
    """向分支下发控制命令并返回受理状态。"""
    _not_implemented()


@router.post(
    "/campaigns/{c}/jobs/{j}/cancel",
    status_code=202,
)
@idempotent_route(
    path_template="/api/v1/campaigns/{c}/jobs/{j}/cancel",
    resource_type="campaign_job",
)
async def cancel_job(
    c: str,
    j: str,
    payload: CancelJobRequest,
    request: Request,
    idempotency_key: str = Header(
        ...,
        alias="X-Idempotency-Key",
        min_length=1,
        pattern=r".*\S.*",
    ),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    campaign: Campaign = Depends(require_campaign_write_access),
) -> JSONResponse:
    """请求取消公开作业引用对应的执行意图（保留预算预留，阻止新派发）。

    ``X-Idempotency-Key`` 必填且不得为纯空白：同键同文重放首响 202 快照，同键
    异文 409。``expected_revision`` 失配返回 409 统一错误信封且
    ``data.reason=STALE_REVISION``、``data.fields=["expected_revision"]``；
    跨 Campaign 或不存在的作业统一 404；写权限在进入幂等装饰器前由依赖实时复验。
    """
    from app.common.responses import error_response
    from app.common.trace import get_trace_id
    from app.services.campaigns import runtime as runtime_service
    from app.services.campaigns.bridge import request_job_cancel

    try:
        result = await request_job_cancel(
            db,
            campaign_id=str(campaign.id),
            job_ref=j,
            expected_revision=payload.expected_revision,
            reason=payload.reason,
            actor_id=str(current_user.id),
            correlation_id=get_trace_id() or "",
        )
    except HTTPException as exc:
        detail = exc.detail
        if (
            exc.status_code == 409
            and isinstance(detail, dict)
            and detail.get("reason") == runtime_service.REASON_STALE_REVISION
        ):
            content = error_response("版本已更新", code=409)
            content["data"] = {
                "reason": detail.get("reason"),
                "fields": list(detail.get("fields") or ["expected_revision"]),
            }
            return JSONResponse(status_code=409, content=content)
        raise
    from app.schemas.campaign_dispatch import CancelJobResponse

    data = CancelJobResponse(job_id=result.job_id, state=result.state).model_dump()
    return JSONResponse(
        status_code=202,
        content=success_response(data=data, code=202),
    )


@router.post("/campaigns/{c}/revisions", status_code=201)
async def create_revision(
    c: str,
    payload: RevisionRequest,
) -> dict[str, object]:
    """提交受类型约束的修订差异，生成新 Revision。"""
    _not_implemented()


@router.get("/campaigns/{c}/events")
async def read_campaign_events(
    c: str,
    after: str | None = Query(default=None),
    last_event_id: str | None = Header(default=None, alias="Last-Event-ID"),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> StreamingResponse:
    """按授权可见范围续读有序事件（支持 ``after`` / Last-Event-ID）。"""
    from app.services.campaigns import runtime as runtime_service

    cursor_after = (
        _parse_cursor_value(after, "after") if after is not None else None
    )
    cursor_header = (
        _parse_cursor_value(last_event_id, "Last-Event-ID")
        if last_event_id is not None and last_event_id.strip() != ""
        else None
    )
    if (
        cursor_after is not None
        and cursor_header is not None
        and cursor_after != cursor_header
    ):
        raise HTTPException(
            status_code=400,
            detail={
                "reason": "CURSOR_CONFLICT",
                "fields": ["after", "Last-Event-ID"],
            },
        )
    cursor = (
        cursor_after
        if cursor_after is not None
        else (cursor_header if cursor_header is not None else 0)
    )

    campaign = await runtime_service.load_campaign(db, c)
    await require_project_role(
        db,
        project_id=str(campaign.project_id),
        user=current_user,
        allowed_roles=READ_ROLES,
    )
    events = await runtime_service.load_campaign_events(
        db, campaign_id=str(campaign.id), after=cursor
    )
    frames = [
        runtime_service.format_sse_event(
            runtime_service.build_event_envelope(event)
        )
        for event in events
    ]

    async def event_stream():
        for frame in frames:
            yield frame

    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@router.post(
    "/campaigns/{c}/grants/{g}/revoke",
    status_code=202,
    response_model=ApiEnvelope[RevokeGrantResponse],
)
@idempotent_route(
    path_template="/api/v1/campaigns/{c}/grants/{g}/revoke",
    resource_type="campaign_grant",
)
async def revoke_grant(
    c: str,
    g: str,
    payload: RevokeGrantRequest,
    request: Request,
    idempotency_key: str = Header(..., alias="X-Idempotency-Key", min_length=1),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    campaign: Campaign = Depends(require_campaign_write_access),
) -> JSONResponse:
    """撤销授权并阻止新派发；保留在途预留并返回未结作业列表。"""
    from app.common.trace import get_trace_id
    from app.services.campaigns import runtime as runtime_service

    result = await runtime_service.revoke_campaign_grant(
        db,
        campaign_id=str(campaign.id),
        grant_id=g,
        expected_revision=payload.expected_revision,
        reason=payload.reason,
        actor_id=str(current_user.id),
        correlation_id=get_trace_id() or "",
    )
    return JSONResponse(
        status_code=202,
        content=success_response(
            data={
                "status": result.status,
                "unsettled_jobs": list(result.unsettled_jobs),
            },
            code=202,
        ),
    )


@router.get("/campaigns/{c}/recommendations/{v}")
async def get_recommendation(
    c: str,
    v: int,
) -> dict[str, object]:
    """读取固定建议版本：覆盖、各组成员与证据定位。"""
    _not_implemented()


@router.post("/campaigns/{c}/handoff-drafts", status_code=201)
async def create_handoff_draft(
    c: str,
    payload: HandoffDraftRequest,
) -> dict[str, object]:
    """固定建议版本生成交接草稿；只返回内部草稿，无发送操作。"""
    _not_implemented()


# ---------------------------------------------------------------------------
# DEV04：研究模式工作台读取接口（campaigns 列表 / members 只读投影）
# ---------------------------------------------------------------------------

from app.schemas.campaign_workspace import (  # noqa: E402
    CampaignListResponse,
    CampaignMembersResponse,
)


class _PaginationValidatedRoute(APIRoute):
    """在依赖解析（含认证/权限 SQL）之前校验分页 query 参数。

    FastAPI 会把路由器的 include 依赖（本组为 ``require_feature_flag``，其自身依赖
    ``get_current_user`` 并查询 users 表）与参数级 ``Depends`` 都排在依赖解析阶段，
    查询参数校验只在依赖之后进行；因此仅靠参数级 ``Depends`` 无法避免非法
    ``cursor``/``limit`` 先触发认证 SQL。这里在路由 handler 最外层先做纯解析，
    非法输入直接 422，不进入任何依赖或数据库访问。
    """

    def get_route_handler(
        self,
    ) -> Callable[[Request], Coroutine[Any, Any, Response]]:
        original_handler = super().get_route_handler()

        async def guarded_handler(request: Request) -> Response:
            from app.services.campaigns.workspace import parse_campaign_pagination

            parse_campaign_pagination(
                request.query_params.get("cursor"),
                request.query_params.get("limit"),
            )
            return await original_handler(request)

        return guarded_handler


async def list_campaigns(
    p: str,
    cursor: str | None = Query(default=None, min_length=1),
    limit: str | None = Query(default=None, min_length=1),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict[str, object]:
    """列出项目下研究任务（``updated_at desc, id desc``，offset cursor 分页）。"""
    from app.services.campaigns.workspace import (
        list_project_campaigns,
        parse_campaign_pagination,
    )

    # 路由层 _PaginationValidatedRoute 已先做纯校验；这里再解析得到分页值，
    # 保证不依赖任何 DB/认证状态。
    offset, page_size = parse_campaign_pagination(cursor, limit)
    await require_project_role(
        db, project_id=p, user=current_user, allowed_roles=READ_ROLES
    )
    data = await list_project_campaigns(
        db, project_id=p, offset=offset, page_size=page_size
    )
    return success_response(data=data)


router.add_api_route(
    "/projects/{p}/campaigns",
    list_campaigns,
    methods=["GET"],
    response_model=ApiEnvelope[CampaignListResponse],
    route_class_override=_PaginationValidatedRoute,
)


@router.get(
    "/campaigns/{c}/members",
    response_model=ApiEnvelope[CampaignMembersResponse],
)
async def get_campaign_members(
    c: str,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict[str, object]:
    """列出 Campaign 参与者（从项目内研究线程只读投影，不返回其他任务线程）。"""
    from app.services.campaigns.workspace import (
        get_campaign_or_404,
        list_campaign_members,
    )

    campaign = await get_campaign_or_404(db, campaign_id=c)
    await require_project_role(
        db,
        project_id=str(campaign.project_id),
        user=current_user,
        allowed_roles=READ_ROLES,
    )
    data = await list_campaign_members(db, campaign=campaign)
    return success_response(data=data)


# ---------------------------------------------------------------------------
# A16：静态签名技能清单（GET /campaigns/{c}/skills）
# ---------------------------------------------------------------------------

from app.schemas.campaign_skills import CampaignSkillsResponse  # noqa: E402


class _SkillsPaginationValidatedRoute(APIRoute):
    """在依赖解析（含认证/权限 SQL）之前校验技能清单分页参数。

    与 DEV04 的 ``_PaginationValidatedRoute`` 同一思路：非法 ``cursor``/``limit``
    在路由 handler 最外层直接按 422 拒绝，不进入任何依赖或数据库访问。
    """

    def get_route_handler(
        self,
    ) -> Callable[[Request], Coroutine[Any, Any, Response]]:
        original_handler = super().get_route_handler()

        async def guarded_handler(request: Request) -> Response:
            from app.services.campaigns.skills import parse_skill_pagination

            parse_skill_pagination(
                request.query_params.get("cursor"),
                request.query_params.get("limit"),
            )
            return await original_handler(request)

        return guarded_handler


async def list_campaign_skills_endpoint(
    c: str,
    q: str | None = Query(default=None, min_length=1),
    cursor: str | None = Query(default=None, min_length=1),
    limit: str | None = Query(default=None, min_length=1),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict[str, object]:
    """按任务检索当前项目角色可见的静态签名技能（offset cursor 分页）。

    技能清单经静态签名与固定版本依赖校验，按项目角色过滤后再做 ``q`` 匹配与
    分页：不可见技能不出现、不计数。``revoked`` 技能保留可标识状态，执行解析器
    会阻止其新执行。非法 ``cursor``/``limit`` 统一 422（路由层已先于 SQL 校验）。
    """
    from app.services.campaigns import skills as skill_service
    from app.services.campaigns.workspace import get_campaign_or_404

    campaign = await get_campaign_or_404(db, campaign_id=c)
    _project, membership = await require_project_role(
        db,
        project_id=str(campaign.project_id),
        user=current_user,
        allowed_roles=READ_ROLES,
    )
    if getattr(current_user, "role", None) == "admin":
        project_role = "admin"
    elif membership is not None:
        project_role = str(membership.role)
    else:
        project_role = ""
    data = await skill_service.list_campaign_skills(
        db,
        str(campaign.id),
        project_role=project_role,
        q=q,
        cursor=cursor,
        limit=limit,
    )
    return success_response(data=data)


router.add_api_route(
    "/campaigns/{c}/skills",
    list_campaign_skills_endpoint,
    methods=["GET"],
    response_model=ApiEnvelope[CampaignSkillsResponse],
    route_class_override=_SkillsPaginationValidatedRoute,
)
