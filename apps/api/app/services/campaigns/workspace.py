"""研究任务工作台读取服务（DEV04：campaigns 列表 / members 只读投影）。

本波只提供只读查询，不写任何记录：
- ``list_project_campaigns``：按项目列出 Campaign，``updated_at desc, id desc``
  稳定排序；``cursor`` 为 offset 游标，``limit`` 默认 20、最大 100，非法输入 422。
- ``get_campaign_or_404`` + ``list_campaign_members``：从既有研究线程
  （``AgentSession.status == "research"``）投影参与者名单，不依赖成员表。
  只读取该 Campaign 所属项目内的研究线程，并按 ``state["campaign_id"]`` 过滤，
  确保不会返回其他 Campaign 或项目的线程。
"""

from __future__ import annotations

from typing import Any

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agent.models import AgentSession
from app.models.campaigns import Campaign
from app.services.campaigns.creation import RESEARCH_SESSION_STATUS

#: 分页默认条数与上限（契约 query ``limit`` 为可选字符串）。
DEFAULT_CAMPAIGN_LIMIT = 20
MAX_CAMPAIGN_LIMIT = 100

#: PostgreSQL INTEGER 上界（有符号 32 位），cursor offset 不得越界。
MAX_CURSOR_OFFSET = 2**31 - 1

#: 分页原始字符串长度上限：仅接受 ASCII 十进制数字，超长直接 422，
#: 避免超长数字触发解释器 int() 位数限制或做无意义的大整数转换。
MAX_PAGINATION_DIGITS = 10

#: 分页原始字符串长度上限（先于 strip 检查）：仅容忍数字前后少量空白，
#: 防止「5000 空格 + 1」这类超长输入靠 strip 绕过长度限制。
MAX_PAGINATION_RAW_LENGTH = MAX_PAGINATION_DIGITS + 2

#: 成员名单版本：当前只读投影，尚无成员表版本推进。
ROSTER_VERSION = 0


def _parse_ascii_uint(raw: str, *, detail: str) -> int:
    """把原始分页参数解析为非负整数；格式/范围异常统一抛 422。

    先对**未去空白原文**做长度上限检查（不超过 :data:`MAX_PAGINATION_RAW_LENGTH`，
    防止超长空白绕过），再去空白后要求为 ASCII 十进制数字且不超过
    :data:`MAX_PAGINATION_DIGITS` 位。``²`` / 全角数字等 ``str.isdigit()``
    误判的字符、超长数字以及整数转换失败都在 SQL 执行前被拦截为 422，不会泄漏
    ``ValueError`` / ``OverflowError`` / 数据库 ``DataError``。
    """
    raw_text = str(raw)
    if len(raw_text) > MAX_PAGINATION_RAW_LENGTH:
        raise HTTPException(status_code=422, detail=detail)
    text = raw_text.strip()
    if (
        not text
        or len(text) > MAX_PAGINATION_DIGITS
        or not (text.isascii() and text.isdigit())
    ):
        raise HTTPException(status_code=422, detail=detail)
    try:
        return int(text)
    except (TypeError, ValueError, OverflowError):
        raise HTTPException(status_code=422, detail=detail) from None


def parse_cursor_offset(cursor: str | None) -> int:
    """把 ``cursor`` 解析为 0..MAX_CURSOR_OFFSET 的整数 offset；非法输入抛 422。"""
    if cursor is None:
        return 0
    detail = "cursor 必须是非负整数"
    offset = _parse_ascii_uint(cursor, detail=detail)
    if offset > MAX_CURSOR_OFFSET:
        raise HTTPException(status_code=422, detail=detail)
    return offset


def parse_limit(limit: str | None) -> int:
    """把 ``limit`` 解析为 1..100 的整数；缺省 20，非法输入抛 422。"""
    if limit is None:
        return DEFAULT_CAMPAIGN_LIMIT
    detail = "limit 必须是 1 到 100 的整数"
    value = _parse_ascii_uint(limit, detail=detail)
    if value < 1 or value > MAX_CAMPAIGN_LIMIT:
        raise HTTPException(status_code=422, detail=detail)
    return value


def parse_campaign_pagination(
    cursor: str | None, limit: str | None
) -> tuple[int, int]:
    """纯解析分页 query 参数为 ``(offset, page_size)``；任一非法统一 422。

    供路由层在依赖解析（认证/权限 SQL）之前调用，保证非法参数不触发任何 DB 访问。
    """
    return parse_cursor_offset(cursor), parse_limit(limit)


async def list_project_campaigns(
    db: AsyncSession,
    *,
    project_id: str,
    cursor: str | None = None,
    limit: str | None = None,
    offset: int | None = None,
    page_size: int | None = None,
) -> dict[str, Any]:
    """列出项目下 Campaign（``updated_at desc, id desc``），返回契约 data 形态。

    ``offset`` / ``page_size`` 可由调用方预先解析传入（路由在权限 SQL 前校验），
    缺省时再从原始 ``cursor`` / ``limit`` 解析。
    """
    if offset is None:
        offset = parse_cursor_offset(cursor)
    if page_size is None:
        page_size = parse_limit(limit)
    stmt = (
        select(Campaign)
        .where(Campaign.project_id == project_id)
        .order_by(Campaign.updated_at.desc(), Campaign.id.desc())
        .offset(offset)
        .limit(page_size)
    )
    campaigns = (await db.execute(stmt)).scalars().all()
    return {
        "items": [
            {
                "campaign_id": str(campaign.id),
                "revision": int(campaign.current_revision),
                "status": str(campaign.status),
            }
            for campaign in campaigns
        ]
    }


async def get_campaign_or_404(db: AsyncSession, *, campaign_id: str) -> Campaign:
    """按 id 读取 Campaign；不存在时抛 404。"""
    campaign = (
        await db.execute(select(Campaign).where(Campaign.id == campaign_id))
    ).scalar_one_or_none()
    if campaign is None:
        raise HTTPException(status_code=404, detail="Campaign 不存在")
    return campaign


def _coerce_member_epoch(value: Any) -> int:
    """成员代次为非负整数；缺失或非法值按 0 处理。"""
    try:
        epoch = int(value or 0)
    except (TypeError, ValueError):
        return 0
    return max(epoch, 0)


def project_campaign_members(
    campaign: Campaign, sessions: list[AgentSession]
) -> dict[str, Any]:
    """把研究线程投影为参与者名单（纯函数，便于单元测试）。

    - 只接受 ``state["campaign_id"] == campaign.id`` 的线程；
    - ``instance_id`` 优先取 ``state.instance_id``，回退 ``thread_role`` / 线程 id；
    - 按 ``(instance_id, thread_id)`` 去重并排序，保证输出确定。
    """
    campaign_id = str(campaign.id)
    seen: set[tuple[str, str]] = set()
    members: list[dict[str, Any]] = []
    for session in sessions:
        raw_state = session.state
        state = dict(raw_state) if isinstance(raw_state, dict) else {}
        if str(state.get("campaign_id") or "") != campaign_id:
            continue
        thread_id = str(session.id)
        instance_id = str(
            state.get("instance_id") or state.get("thread_role") or thread_id
        )
        key = (instance_id, thread_id)
        if key in seen:
            continue
        seen.add(key)
        members.append(
            {
                "instance_id": instance_id,
                "thread_id": thread_id,
                "mode": str(
                    state.get("mode") or state.get("thread_role") or "member"
                ),
                "member_epoch": _coerce_member_epoch(state.get("member_epoch")),
                "status": str(state.get("member_status") or "active"),
            }
        )
    members.sort(key=lambda item: (item["instance_id"], item["thread_id"]))
    return {"roster_version": ROSTER_VERSION, "items": members}


async def list_campaign_members(
    db: AsyncSession, *, campaign: Campaign
) -> dict[str, Any]:
    """从 Campaign 所属项目内的研究线程投影参与者名单。"""
    stmt = (
        select(AgentSession)
        .where(
            AgentSession.project_id == campaign.project_id,
            AgentSession.status == RESEARCH_SESSION_STATUS,
        )
        .order_by(AgentSession.id.asc())
    )
    sessions = list((await db.execute(stmt)).scalars().all())
    return project_campaign_members(campaign, sessions)


__all__ = [
    "DEFAULT_CAMPAIGN_LIMIT",
    "MAX_CAMPAIGN_LIMIT",
    "MAX_CURSOR_OFFSET",
    "MAX_PAGINATION_DIGITS",
    "MAX_PAGINATION_RAW_LENGTH",
    "ROSTER_VERSION",
    "get_campaign_or_404",
    "list_campaign_members",
    "list_project_campaigns",
    "parse_campaign_pagination",
    "parse_cursor_offset",
    "parse_limit",
    "project_campaign_members",
]
