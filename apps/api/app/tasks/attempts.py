"""Execution attempt helpers shared by task dispatchers and workers."""

from __future__ import annotations

import inspect
from typing import Any
from uuid import NAMESPACE_URL, uuid4, uuid5

from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

from app.common.time import utcnow
from app.models.tasks import Task, TaskStatus


EXECUTION_ATTEMPT_KEY = "execution_attempt_id"
EXECUTION_CONTROL_KEY = "execution_control"
CANCELLATION_PENDING_STATES = frozenset({"cancel_requested", "cancel_timeout"})


def new_execution_attempt_id() -> str:
    return uuid4().hex


def get_execution_attempt_id(task: Any) -> str | None:
    extra_data = getattr(task, "extra_data", None)
    if not isinstance(extra_data, dict):
        return None
    value = extra_data.get(EXECUTION_ATTEMPT_KEY)
    return value if isinstance(value, str) and value else None


def attempt_output_file_id(task: Any, relative_path: str, occurrence: int = 0) -> str:
    """派生「当前任务 + 当前 attempt」下某个产物的确定性 File id。

    worker 可能在执行器写完文件、任务事务提交前丢失，随后同一条 Celery 消息
    重投、同一 attempt 从 RUNNING 续接并再次执行。随机 id 会让第二次执行再写
    一份内容相同的物理文件（库中仍只有一条记录），重投因此不幂等。把 id 绑定到
    ``(task_id, attempt_id, relative_path, occurrence)`` 后，重投会覆盖同一个
    存储对象；不同 attempt 仍然各自独立。

    执行器产物与后处理产物（分子评分、legacy 标准化）必须共用这一套派生规则，
    否则同一类产物会在两条路径上得出不同的 id。
    """
    task_id = str(getattr(task, "id", "") or "unknown-task")
    attempt_id = get_execution_attempt_id(task) or "no-attempt"
    seed = f"{task_id}:{attempt_id}:{relative_path}:{occurrence}"
    return str(uuid5(NAMESPACE_URL, seed))


def set_execution_attempt_id(task: Any, attempt_id: str) -> None:
    extra_data = dict(task.extra_data) if isinstance(task.extra_data, dict) else {}
    extra_data[EXECUTION_ATTEMPT_KEY] = attempt_id
    task.extra_data = extra_data


def get_execution_control(task: Any) -> dict[str, Any]:
    extra_data = task.extra_data if isinstance(task.extra_data, dict) else {}
    control = extra_data.get(EXECUTION_CONTROL_KEY)
    return dict(control) if isinstance(control, dict) else {}


def mark_task_cancellation_requested(
    task: Any,
    *,
    attempt_id: str | None = None,
    reason: str = "user_requested",
) -> None:
    """Record that the current execution must stop before a retry is allowed."""
    current_attempt_id = attempt_id or get_execution_attempt_id(task)
    extra_data = dict(task.extra_data) if isinstance(task.extra_data, dict) else {}
    extra_data[EXECUTION_CONTROL_KEY] = {
        "state": "cancel_requested",
        "attempt_id": current_attempt_id,
        "requested_at": utcnow().isoformat(),
        "reason": reason,
    }
    task.extra_data = extra_data


def mark_task_cancellation_timed_out(
    task: Any,
    *,
    timed_out_at: str | None = None,
    reason: str = "worker_exit_not_confirmed",
) -> None:
    """Mark a canceled attempt as requiring manual intervention."""
    control = get_execution_control(task)
    if not control or control.get("state") != "cancel_requested":
        return
    extra_data = dict(task.extra_data) if isinstance(task.extra_data, dict) else {}
    extra_data[EXECUTION_CONTROL_KEY] = {
        **control,
        "state": "cancel_timeout",
        "timed_out_at": timed_out_at or utcnow().isoformat(),
        "timeout_reason": reason,
        "manual_intervention_required": True,
    }
    task.extra_data = extra_data


def mark_task_execution_released(
    task: Any,
    *,
    attempt_id: str | None = None,
    reason: str | None = None,
) -> None:
    """Mark the canceled attempt safe for a subsequent retry."""
    control = get_execution_control(task)
    if not control or control.get("state") not in CANCELLATION_PENDING_STATES:
        return
    controlled_attempt_id = control.get("attempt_id")
    if attempt_id and controlled_attempt_id and controlled_attempt_id != attempt_id:
        return
    extra_data = dict(task.extra_data) if isinstance(task.extra_data, dict) else {}
    extra_data[EXECUTION_CONTROL_KEY] = {
        **control,
        "state": "released",
        "released_at": utcnow().isoformat(),
        "release_reason": reason,
    }
    task.extra_data = extra_data


def is_task_cancellation_pending(task: Any) -> bool:
    return get_execution_control(task).get("state") in CANCELLATION_PENDING_STATES


def clear_task_execution_control(task: Any) -> None:
    extra_data = dict(task.extra_data) if isinstance(task.extra_data, dict) else {}
    if EXECUTION_CONTROL_KEY in extra_data:
        extra_data.pop(EXECUTION_CONTROL_KEY, None)
        task.extra_data = extra_data


async def commit_current_attempt(
    db: AsyncSession,
    *,
    task: Task,
    attempt_id: str | None,
    expected_status: TaskStatus | str,
) -> bool:
    """仅在当前执行 attempt 仍有效时提交任务变更。

    ``attempt_id is None`` 不再是无条件直通：旧任务（任务本身也没有 attempt）
    仍可提交，但一旦任务已被新 attempt 接管，不带 attempt 的迟到消息必须在
    WHERE 里被挡下（rowcount=0），否则它会原地覆盖新 attempt 的产物。
    """
    expected_status_value = (
        expected_status.value
        if isinstance(expected_status, TaskStatus)
        else expected_status
    )
    task_values = {
        "status": task.status,
        "started_at": task.started_at,
        "finished_at": task.finished_at,
        "execution_time_sec": task.execution_time_sec,
        "progress": task.progress,
        "progress_message": task.progress_message,
        "error_message": task.error_message,
        "retry_count": task.retry_count,
        "gpu_node_id": task.gpu_node_id,
        "gpu_index": task.gpu_index,
        "gpu_memory_allocated_mb": task.gpu_memory_allocated_mb,
        "extra_data": task.extra_data,
    }

    current_attempt_expression = Task.extra_data[EXECUTION_ATTEMPT_KEY].as_string()
    attempt_guard = (
        current_attempt_expression.is_(None)
        if attempt_id is None
        else current_attempt_expression == attempt_id
    )

    with db.no_autoflush:
        result = await db.execute(
            update(Task)
            .where(
                Task.id == task.id,
                Task.status == expected_status_value,
                attempt_guard,
            )
            .values(**task_values)
            .execution_options(synchronize_session=False)
        )

    if result.rowcount != 1:
        await db.rollback()
        return False

    await db.commit()
    return True


def invoke_with_optional_attempt(callback: Any, *, attempt_id: str, **kwargs: Any) -> Any:
    """Call legacy two-argument dispatchers without forcing an API break."""
    try:
        parameters = inspect.signature(callback).parameters.values()
    except (TypeError, ValueError):
        parameters = ()

    accepts_attempt = any(
        parameter.name == "attempt_id"
        or parameter.kind == inspect.Parameter.VAR_KEYWORD
        for parameter in parameters
    )
    if accepts_attempt:
        kwargs["attempt_id"] = attempt_id
    return callback(**kwargs)
