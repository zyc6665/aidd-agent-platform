"""Administrator audit log query API (docs/05 §11, docs/06 P-38).

The audit trail has two destinations (see ``app.services.audit_sink``): a rotating
JSON file that survives database outages, and the ``audit_logs`` table that this
endpoint reads. Only administrators may query it — the trail names who did what,
so read access is itself a privileged operation and is recorded.

Filters follow the columns the table actually has (actor / action / result /
resource / time range) rather than a free-text search: an auditor arriving with a
ticket number needs deterministic, index-backed lookups, not fuzzy matching.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from fastapi import APIRouter, Depends, Query
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.dependencies import get_admin_user
from app.common.exceptions import ValidationException
from app.common.keyset import apply_desc_keyset, encode_cursor, next_cursor
from app.common.responses import paginated_response, success_response
from app.common.time import isoformat_utc
from app.common.trace import get_trace_id
from app.database.session import get_db
from app.logging.audit import AuditAction, ResourceType, get_audit_logger
from app.models.traceability import AuditLog
from app.models.users import User

router = APIRouter()

__all__ = ["router"]

#: Guard rails for the external filter surface. Unknown values are rejected rather
#: than silently ignored — an auditor must never believe they filtered when they did not.
MAX_PAGE_SIZE = 200

#: 入库值是大写枚举（见 ``app.services.audit_sink.event_to_row``）。校验用大写集合，
#: 但查询时把调用方传入的小写也归一化，避免审计员按文档抄 ``login`` 却被 422 挡住。
_AUDIT_ACTIONS = {item.value.upper() for item in AuditAction}
_RESOURCE_TYPES = {item.value.upper() for item in ResourceType}
_RESULT_VALUES = {"SUCCESS", "FAILURE", "DENIED", "ERROR"}


def _iso(value: Any) -> str | None:
    """序列化时间时补 ``Z``（库里是 naive UTC，见 ``app.common.time``）。"""
    if value is None:
        return None
    return isoformat_utc(value)


def _to_naive_utc(value: datetime | None) -> datetime | None:
    """把带时区的入参归一到库里的 naive UTC，便于直接比较时间列。"""
    if value is None:
        return None
    if value.tzinfo is None:
        return value
    return value.astimezone(UTC).replace(tzinfo=None)


def serialize_audit_log(row: AuditLog) -> dict[str, Any]:
    return {
        "id": str(row.id),
        "actor": row.actor,
        "actor_id": row.actor_id,
        "action": row.action,
        "result": row.result,
        "resource_type": row.resource_type,
        "resource_id": row.resource_id,
        "resource_name": row.resource_name,
        "project_id": row.project_id,
        "detail": row.detail or {},
        "ip": row.ip,
        "user_agent": row.user_agent,
        "request_id": row.request_id,
        "created_at": _iso(row.created_at),
    }


@router.get("", summary="审计日志查询")
async def list_audit_logs(
    actor: str | None = Query(default=None, description="操作者用户名（精确匹配）"),
    action: str | None = Query(default=None, description="动作，见 AuditAction"),
    result: str | None = Query(default=None, description="success/failure/denied/error"),
    resource_type: str | None = Query(default=None, description="资源类型，见 ResourceType"),
    resource_id: str | None = Query(default=None, description="资源 ID（精确匹配）"),
    project_id: str | None = Query(
        default=None, max_length=40, description="归属项目 ID（精确匹配）"
    ),
    request_id: str | None = Query(default=None, description="请求 ID（精确匹配）"),
    start_time: datetime | None = Query(default=None, description="起始时间（含）"),
    end_time: datetime | None = Query(default=None, description="结束时间（含）"),
    page: int = Query(1, ge=1),
    page_size: int = Query(50, ge=1, le=MAX_PAGE_SIZE),
    cursor: str | None = Query(
        default=None,
        description=(
            "游标分页（深分页用）。传入上一页响应里的 nextCursor 即可，"
            "此时不再返回 total，只用 nextCursor/hasMore 翻页"
        ),
    ),
    current_user: User = Depends(get_admin_user),
    db: AsyncSession = Depends(get_db),
):
    """Page through the audit trail with index-backed filters."""
    action = action.upper() if action else None
    resource_type = resource_type.upper() if resource_type else None
    result = result.upper() if result else None
    if action and action not in _AUDIT_ACTIONS:
        raise ValidationException(f"不支持的审计动作: {action}")
    if resource_type and resource_type not in _RESOURCE_TYPES:
        raise ValidationException(f"不支持的资源类型: {resource_type}")
    if result and result not in _RESULT_VALUES:
        raise ValidationException(f"不支持的审计结果: {result}")
    if start_time and end_time and start_time > end_time:
        raise ValidationException("起始时间不能晚于结束时间")

    # 库里的 created_at 是 naive UTC（见 app.common.time）。FastAPI 会把带 Z / +08:00
    # 的入参解析成 aware datetime，直接拿去比 naive 列，在 PostgreSQL 下会按会话时区
    # 隐式转换，筛选窗口整体偏 8 小时。这里显式归一到 naive UTC。
    start_time = _to_naive_utc(start_time)
    end_time = _to_naive_utc(end_time)

    query = select(AuditLog)
    if actor:
        query = query.where(AuditLog.actor == actor)
    if action:
        query = query.where(AuditLog.action == action)
    if result:
        query = query.where(AuditLog.result == result)
    if resource_type:
        query = query.where(AuditLog.resource_type == resource_type)
    if resource_id:
        query = query.where(AuditLog.resource_id == resource_id)
    if project_id:
        query = query.where(AuditLog.project_id == project_id)
    if request_id:
        query = query.where(AuditLog.request_id == request_id)
    if start_time:
        query = query.where(AuditLog.created_at >= start_time)
    if end_time:
        query = query.where(AuditLog.created_at <= end_time)

    if cursor:
        # keyset：审计日志只增不改，(created_at DESC, id DESC) 是全序，翻页不重不漏。
        # 不在这里算 total —— 12 万行 count(*) 要 8.5ms 且随数据量线性增长，
        # 而深分页的全部收益就是别再让数据库为翻页越翻越慢。
        query, _last = apply_desc_keyset(
            query,
            timestamp_column=AuditLog.created_at,
            id_column=AuditLog.id,
            cursor=cursor,
        )
        fetched = list(
            (
                await db.execute(
                    query.order_by(AuditLog.created_at.desc(), AuditLog.id.desc())
                    .limit(page_size + 1)
                )
            ).scalars().all()
        )
        has_more = len(fetched) > page_size
        rows = fetched[:page_size]
        payload = paginated_response(
            items=[serialize_audit_log(row) for row in rows],
            total=0,
            page=page,
            page_size=page_size,
        )
        data = payload["data"]
        data["nextCursor"] = next_cursor(
            fetched, timestamp_attr="created_at", id_attr="id", limit=page_size
        )
        data["hasMore"] = has_more
        data["totalKnown"] = False
        data["total"] = None
        data["total_pages"] = None
        return payload

    total = (await db.execute(select(func.count()).select_from(query.subquery()))).scalar_one()
    rows = (
        await db.execute(
            query.order_by(AuditLog.created_at.desc(), AuditLog.id.desc())
            .offset((page - 1) * page_size)
            .limit(page_size)
        )
    ).scalars().all()
    offset = (page - 1) * page_size
    has_more = bool(rows) and (offset + len(rows)) < int(total)

    # Reading the trail is itself an auditable action (docs/10 AUD-06 adjacent):
    # the file trail records it without needing this request's transaction to commit.
    get_audit_logger().log_data_access(
        user_id=str(current_user.id),
        resource_type=ResourceType.SYSTEM,
        resource_id="audit_logs",
        action=AuditAction.READ,
        reason="查询审计日志",
        user_email=current_user.email,
        # 显式带上本请求的 traceId：谁查过审计日志，就能和这次请求的日志、
        # 响应头 X-Request-Id 对上（docs/12 DEF-02）。
        request_id=get_trace_id(),
    )

    payload = paginated_response(
        items=[serialize_audit_log(row) for row in rows],
        total=total,
        page=page,
        page_size=page_size,
    )
    data = payload["data"]
    # 偏移模式也给出 nextCursor，客户端想从第 N 页切成游标翻页时可直接接上。
    data["nextCursor"] = (
        encode_cursor([rows[-1].created_at, rows[-1].id]) if rows and has_more else None
    )
    data["hasMore"] = has_more
    data["totalKnown"] = True
    return payload


@router.get("/facets", summary="审计日志过滤取值")
async def get_audit_facets(
    current_user: User = Depends(get_admin_user),
    db: AsyncSession = Depends(get_db),
):
    """Distinct actors/actions present in the trail, so the console can offer real options."""
    actors = (
        await db.execute(select(AuditLog.actor).distinct().order_by(AuditLog.actor))
    ).scalars().all()
    actions = (
        await db.execute(select(AuditLog.action).distinct().order_by(AuditLog.action))
    ).scalars().all()
    return success_response(
        data={
            "actors": [value for value in actors if value],
            "actions": [value for value in actions if value],
            "resultValues": sorted(_RESULT_VALUES),
            "resourceTypes": sorted(_RESOURCE_TYPES),
        }
    )
