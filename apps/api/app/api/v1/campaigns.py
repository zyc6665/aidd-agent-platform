"""Research Campaign v2.0 HTTP 接口骨架（Wave 1）。

对齐设计 §7.2 的 A 阶段接口主干。当前全部端点仅返回 501 占位，真实实现与
鉴权/项目成员校验/信封封装在后续 Wave 补齐；路由**不在** ``api/v1/__init__.py``
中注册，接入需单独变更。

约定：所有 POST 携带 ``X-Idempotency-Key`` 请求头（由中间件/服务层处理），
写请求体携带 ``expected_revision``；路径参数 ``p/c/t/b/j/v`` 分别为项目、
Campaign、线程、分支、作业与建议版本引用。
"""

from __future__ import annotations

from typing import NoReturn

from fastapi import APIRouter, HTTPException, Query

from app.schemas.campaigns import (
    AuthorizeRequest,
    BranchCommandRequest,
    CampaignCreateRequest,
    CancelJobRequest,
    HandoffDraftRequest,
    PreviewRequest,
    RevisionRequest,
    ThreadInputRequest,
)

router = APIRouter()

_SKELETON_DETAIL = "Wave 1 skeleton"


def _not_implemented() -> NoReturn:
    """统一抛出 501 占位响应。"""
    raise HTTPException(status_code=501, detail=_SKELETON_DETAIL)


@router.post("/projects/{p}/campaigns", status_code=201)
async def create_campaign(
    p: str,
    payload: CampaignCreateRequest,
) -> dict[str, object]:
    """在项目下创建 Campaign、初始 Revision 与主线程。"""
    _not_implemented()


@router.get("/campaigns/{c}")
async def get_campaign(c: str) -> dict[str, object]:
    """读取 Campaign 可见状态、版本、事件序号、预算与当前建议引用。"""
    _not_implemented()


@router.post("/campaigns/{c}/preview")
async def preview_campaign(
    c: str,
    payload: PreviewRequest,
) -> dict[str, object]:
    """预演计划，返回 plan_digest、成本上限、阻塞项与受影响分支。"""
    _not_implemented()


@router.post("/campaigns/{c}/authorize", status_code=202)
async def authorize_campaign(
    c: str,
    payload: AuthorizeRequest,
) -> dict[str, object]:
    """一次授权并确认计划摘要；已授权后续任务沿用授权。"""
    _not_implemented()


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


@router.post("/campaigns/{c}/jobs/{j}/cancel", status_code=202)
async def cancel_job(
    c: str,
    j: str,
    payload: CancelJobRequest,
) -> dict[str, object]:
    """请求取消公开作业引用对应的执行意图。"""
    _not_implemented()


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
    after: int = Query(default=0, ge=0),
) -> dict[str, object]:
    """按授权可见范围续读有序事件（支持 ``after`` / Last-Event-ID）。"""
    _not_implemented()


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
