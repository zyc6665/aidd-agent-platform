"""Task execution record lifecycle for package-backed external runs."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime, timedelta
import logging
from typing import Any

from sqlalchemy import and_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.common.task_context import task_extra_data, task_project_id
from app.common.task_status import task_status_to_execution_state
from app.common.time import utcnow
from app.execution.executor_types import execution_type_for_tool_type
from app.models.executions import ExecutionRecord
from app.models.tasks import Task
from app.models.tool_packages import ToolPackage, ToolPackageVersion


logger = logging.getLogger(__name__)

EXECUTION_RECORD_ID_KEY = "execution_record_id"


def task_execution_record_id(task: Any) -> str | None:
    """Read the compatibility pointer stored on Task.extra_data."""
    value = task_extra_data(task).get(EXECUTION_RECORD_ID_KEY)
    return str(value) if value else None


def set_task_execution_record_id(task: Any, record_id: str | None) -> None:
    """Persist the execution record pointer in the task compatibility metadata."""
    data = task_extra_data(task)
    if record_id:
        data[EXECUTION_RECORD_ID_KEY] = str(record_id)
    else:
        data.pop(EXECUTION_RECORD_ID_KEY, None)
    task.extra_data = data


def task_external_execution_id(task: Any) -> str | None:
    """Read an adapter-owned external run handle from task metadata."""
    data = task_extra_data(task)
    for key in ("external_id", "remote_run_id"):
        value = data.get(key)
        if value:
            return str(value)
    return None


async def task_execution_record_external_id(
    db: AsyncSession,
    *,
    task: Any,
) -> str | None:
    """Read the external handle already persisted for the current task attempt."""
    record_id = task_execution_record_id(task)
    if not record_id:
        return None

    record = await db.get(ExecutionRecord, record_id)
    value = getattr(record, "external_id", None) if record is not None else None
    normalized_value = str(value or "").strip()
    return normalized_value or None


async def resolve_tool_package_version_id(
    db: AsyncSession,
    *,
    tool_slug: str,
    tool_version: str,
) -> str | None:
    """Resolve the immutable package version that matches a ToolVersion."""
    result = await db.execute(
        select(ToolPackageVersion.id)
        .join(ToolPackage, ToolPackage.id == ToolPackageVersion.package_id)
        .where(
            ToolPackage.slug == tool_slug,
            ToolPackageVersion.version == tool_version,
        )
    )
    return result.scalar_one_or_none()


async def start_task_execution_record(
    db: AsyncSession,
    *,
    task: Any,
    tool_slug: str,
    tool_version_id: str,
    tool_version: str,
    tool_type: str,
    attempt_id: str | None,
    tool_config: Mapping[str, Any] | None = None,
) -> ExecutionRecord | None:
    """Create one durable attempt record when the task is package-backed."""
    project_id = task_project_id(task)
    requested_by = getattr(task, "user_id", None)
    if not project_id or not requested_by:
        return None

    try:
        adapter_type = execution_type_for_tool_type(tool_type)
    except ValueError:
        return None

    package_version_id = await resolve_tool_package_version_id(
        db,
        tool_slug=tool_slug,
        tool_version=tool_version,
    )
    if not package_version_id:
        return None

    attempt_key = str(attempt_id or "initial")
    idempotency_key = f"task:{task.id}:attempt:{attempt_key}"
    existing = await db.scalar(
        select(ExecutionRecord).where(
            ExecutionRecord.idempotency_key == idempotency_key
        )
    )
    if existing is not None:
        set_task_execution_record_id(task, str(existing.id))
        return existing

    record = ExecutionRecord(
        project_id=str(project_id),
        requested_by=str(requested_by),
        tool_package_version_id=str(package_version_id),
        adapter_type=adapter_type,
        idempotency_key=idempotency_key,
        status="running",
        started_at=utcnow(),
        request_snapshot={
            "task_id": str(task.id),
            "tool_id": str(getattr(task, "tool_id", "")),
            "tool_version_id": str(tool_version_id),
            "tool_slug": tool_slug,
            "tool_version": tool_version,
            "attempt_id": attempt_id,
            "executor_type": tool_type,
            "adapter_type": adapter_type,
            "parameters": _safe_parameters(tool_config),
        },
    )
    db.add(record)
    await db.flush()
    set_task_execution_record_id(task, str(record.id))
    return record


async def finish_task_execution_record(
    db: AsyncSession,
    *,
    task: Any,
    status: str,
    external_id: str | None = None,
    error_message: str | None = None,
) -> ExecutionRecord | None:
    """Update the current attempt record without creating a second record."""
    record_id = task_execution_record_id(task)
    if not record_id:
        return None

    record = await db.get(ExecutionRecord, record_id)
    if record is None:
        return None
    record.status = status
    record.external_id = external_id or task_external_execution_id(task) or record.external_id
    record.error_message = error_message
    record.finished_at = utcnow()
    return record


async def finish_task_execution_record_best_effort(
    *,
    task: Any,
    status: str,
    external_id: str | None = None,
    error_message: str | None = None,
) -> None:
    """Persist terminal observability state without sharing the task transaction."""
    if not task_execution_record_id(task):
        return

    from app.database.session import async_session_factory

    try:
        async with async_session_factory() as session:
            try:
                await finish_task_execution_record(
                    session,
                    task=task,
                    status=status,
                    external_id=external_id,
                    error_message=error_message,
                )
                await session.commit()
            except Exception as exc:
                try:
                    await session.rollback()
                except Exception as rollback_exc:
                    logger.debug(
                        "执行记录会话回滚失败: %s",
                        rollback_exc,
                    )
                logger.warning(
                    "任务 %s 执行记录收尾失败，继续保留任务结果: %s",
                    getattr(task, "id", "<unknown>"),
                    exc,
                )
    except Exception as exc:
        logger.warning(
            "任务 %s 执行记录收尾失败，继续保留任务结果: %s",
            getattr(task, "id", "<unknown>"),
            exc,
        )


async def update_task_execution_record_external_id(
    db: AsyncSession,
    *,
    task: Any,
    external_id: str,
) -> ExecutionRecord | None:
    """Persist an adapter-owned external handle without changing record state."""
    record_id = task_execution_record_id(task)
    normalized_external_id = str(external_id or "").strip()
    if not record_id or not normalized_external_id:
        return None

    record = await db.get(ExecutionRecord, record_id)
    if record is None:
        return None
    record.external_id = normalized_external_id
    return record


async def touch_task_execution_record_best_effort(
    *,
    task: Any,
    now: datetime | None = None,
) -> None:
    """Refresh a running execution record heartbeat without sharing task state."""
    record_id = task_execution_record_id(task)
    if not record_id:
        return

    from app.database.session import async_session_factory

    try:
        async with async_session_factory() as session:
            record = await session.get(ExecutionRecord, record_id)
            if record is None or record.status != "running":
                return
            record.updated_at = now or utcnow()
            await session.commit()
    except Exception as exc:
        logger.warning(
            "任务 %s 执行记录心跳写入失败，继续保留主执行链: %s",
            getattr(task, "id", "<unknown>"),
            exc,
        )


def _task_attempt_expression():
    """Task 侧当前执行 attempt（JSON 字段，可能为 NULL：旧任务没有）。"""
    from app.tasks.attempts import EXECUTION_ATTEMPT_KEY

    return Task.extra_data[EXECUTION_ATTEMPT_KEY].as_string()


def _record_attempt_expression():
    """执行记录侧创建时写入的 attempt（旧记录可能没有）。"""
    return ExecutionRecord.request_snapshot["attempt_id"].as_string()


def running_records_query(*, batch_size: int = 100):
    """巡检要认领的「执行记录仍在 running、但关联任务已不该由它代表」的行。

    两类行：

    1. 关联任务已不是 RUNNING（或任务已不存在）——原有口径；
    2. 关联任务仍是 RUNNING，但记录的 attempt 与任务当前的
       ``execution_attempt_id`` 不一致。这说明任务已被一次显式重试接管，
       旧 attempt 的 running 记录是孤儿，必须收口，否则永远停在 running。
       两边任一 attempt 缺失时按「健康长任务」处理（老数据没有 attempt，
       不能凭年龄/缺失就判死）。

    筛选放在 SQL 里而不是 Python 里：否则一批健康的长任务会把 batch 限额
    吃完，孤儿行永远轮不到。单独抽成函数是为了让测试能把语句编译到
    PostgreSQL 方言上——这条语句只有在 PG 上才会暴露 `FOR UPDATE` 与外连接
    的问题，SQLite 一律忽略 `FOR UPDATE`。
    """
    task_attempt = _task_attempt_expression()
    record_attempt = _record_attempt_expression()
    return (
        select(ExecutionRecord)
        .outerjoin(Task, Task.id == ExecutionRecord.task_id)
        .where(
            ExecutionRecord.status == "running",
            or_(
                Task.id.is_(None),
                Task.status != "RUNNING",
                and_(
                    task_attempt.is_not(None),
                    record_attempt.is_not(None),
                    task_attempt != record_attempt,
                ),
            ),
        )
        .order_by(ExecutionRecord.started_at.asc())
        # `of=ExecutionRecord` 不是可选项：这里带 LEFT OUTER JOIN，
        # PostgreSQL 会以 `FOR UPDATE cannot be applied to the nullable side
        # of an outer join` 直接拒绝整条语句（SQLite 只会忽略 FOR UPDATE，
        # 所以单测全绿、生产每轮巡检都失败）。锁只加在执行记录上就够用了。
        .with_for_update(skip_locked=True, of=ExecutionRecord)
        .limit(batch_size)
    )


async def reconcile_running_execution_records(
    db: AsyncSession,
    *,
    now: datetime | None = None,
    stale_after: timedelta | None = timedelta(hours=24),
    batch_size: int = 100,
) -> int:
    """Converge running records after a worker or process interruption."""
    current_time = now or utcnow()
    cutoff = current_time - stale_after if stale_after is not None else None
    # 连接键用真列 `ExecutionRecord.task_id`（迁移 20261031_01 加列并回填），
    # 不再把 `request_snapshot->>'task_id'` 放进 JOIN 条件：JSON 提取进连接
    # 条件会让 PostgreSQL 放弃 `tasks.id` 的索引走哈希连接，而这里是 worker
    # 恢复与对账巡检的热点。历史行若列为 NULL，下方 `_record_task_id()` 仍从
    # JSON 兜底读取，行为不变。
    result = await db.execute(running_records_query(batch_size=batch_size))
    records = result.scalars().all()
    reconciled_count = 0

    for record in records:
        task_id = _record_task_id(record)
        if not task_id:
            _finish_reconciled_record(
                record,
                status="failed",
                error_message="执行记录缺少任务关联",
                finished_at=current_time,
            )
            reconciled_count += 1
            continue

        task = await db.get(Task, task_id)
        if task is None:
            _finish_reconciled_record(
                record,
                status="failed",
                error_message="关联任务不存在",
                finished_at=current_time,
            )
            reconciled_count += 1
            continue

        execution_status = task_status_to_execution_state(task.status)
        if execution_status in {"succeeded", "failed", "cancelled", "timeout"}:
            _finish_reconciled_record(
                record,
                status=execution_status,
                error_message=(
                    task.error_message
                    if execution_status in {"failed", "timeout"}
                    else None
                ),
                finished_at=task.finished_at or current_time,
            )
            reconciled_count += 1
            continue

        if str(getattr(task.status, "value", task.status)) == "RUNNING":
            # 没有心跳字段时不能仅凭年龄否定正常长任务；但 attempt 已被
            # 新一次执行接管时，这条记录确定是孤儿，直接收口。
            if _record_attempt_expired(record, task):
                _finish_reconciled_record(
                    record,
                    status="failed",
                    error_message="执行尝试已过期：任务已由新的 attempt 接管",
                    finished_at=current_time,
                )
                reconciled_count += 1
            continue

        record_started_at = getattr(record, "started_at", None) or getattr(
            record,
            "created_at",
            None,
        )
        if cutoff is not None and record_started_at is not None and record_started_at <= cutoff:
            _finish_reconciled_record(
                record,
                status="failed",
                error_message="执行记录超过保留运行时间",
                finished_at=current_time,
            )
            reconciled_count += 1

    if reconciled_count:
        await db.flush()
    return reconciled_count


def _record_attempt_expired(record: Any, task: Any) -> bool:
    """记录属于旧 attempt、且任务已被新 attempt 接管时返回 True。

    两边任一 side 没有 attempt 时返回 False：旧数据不能仅凭缺失就判死，
    正常长任务必须继续留着。
    """
    from app.tasks.attempts import EXECUTION_ATTEMPT_KEY

    snapshot = getattr(record, "request_snapshot", None)
    record_attempt = (
        snapshot.get("attempt_id") if isinstance(snapshot, Mapping) else None
    )
    extra_data = getattr(task, "extra_data", None)
    task_attempt = (
        extra_data.get(EXECUTION_ATTEMPT_KEY)
        if isinstance(extra_data, Mapping)
        else None
    )
    if not record_attempt or not task_attempt:
        return False
    return str(record_attempt) != str(task_attempt)


def _record_task_id(record: Any) -> str | None:
    snapshot = getattr(record, "request_snapshot", None)
    if not isinstance(snapshot, Mapping):
        return None
    value = snapshot.get("task_id")
    return str(value) if value else None


def _finish_reconciled_record(
    record: Any,
    *,
    status: str,
    error_message: str | None,
    finished_at: datetime,
) -> None:
    record.status = status
    record.error_message = error_message
    record.finished_at = finished_at


def _safe_parameters(tool_config: Mapping[str, Any] | None) -> dict[str, Any]:
    """Keep request snapshots free of runtime credentials and connection data."""
    if not isinstance(tool_config, Mapping):
        return {}
    allowed = {"timeout_sec", "gpu_required", "gpu_memory_required_mb", "mode"}
    return {key: tool_config[key] for key in allowed if key in tool_config}
