"""Compatibility accessors and server-side context for task creation."""

from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any, Iterator


PROJECT_ID_KEY = "project_id"

# 工作流 routing 参数属于平台保留命名空间，唯一真源是
# ``app.services.tool_contracts.RESERVED_WORKFLOW_PARAM_NAMESPACE``：剥除逻辑在
# ``app.services.run_preparation.is_reserved_workflow_param``。这里不再维护
# 第二份键集合，避免两份名单漂移（Q-08 返修 P3）。


@dataclass(frozen=True)
class WorkflowTaskContext:
    """服务端生成的工作流归属上下文。

    工作流归属只能来自调度器在服务端设置的这份上下文，**不能**从客户端提交的
    ``params`` 推断：普通任务只要在 params 里带上 ``workflow_run_id`` 等键，
    就会被调度器当成该节点的任务认领，结果与谱系被并入他人工作流（Q-08）。
    """

    run_id: str
    node_id: str
    attempt: int = 1
    project_id: str | None = None
    definition_id: str | None = None
    node_type: str = "tool"
    tool_version_id: str | None = None


_current_workflow_task_context: ContextVar[WorkflowTaskContext | None] = ContextVar(
    "current_workflow_task_context",
    default=None,
)


def current_workflow_task_context() -> WorkflowTaskContext | None:
    """返回当前调用链上的工作流归属上下文（非工作流入口为 None）。"""
    return _current_workflow_task_context.get()


@contextmanager
def workflow_task_context(context: WorkflowTaskContext) -> Iterator[None]:
    """在调度器调用建任务服务的这一小段里挂上服务端归属上下文。"""
    token = _current_workflow_task_context.set(context)
    try:
        yield
    finally:
        _current_workflow_task_context.reset(token)


def task_extra_data(task: Any) -> dict[str, Any]:
    """Return task metadata as a defensive dictionary."""
    data = getattr(task, "extra_data", None)
    return dict(data) if isinstance(data, dict) else {}


def task_project_id(task: Any) -> str | None:
    """Read the project context from a task.

    Prefers the real ``tasks.project_id`` column. Falls back to the legacy
    ``extra_data["project_id"]`` for lightweight objects (``SimpleNamespace`` in
    tests, pre-migration snapshots) that never had the column.
    """
    value = getattr(task, "project_id", None)
    if not value:
        value = task_extra_data(task).get(PROJECT_ID_KEY)
    return str(value) if value else None


def set_task_project_id(
    extra_data: dict[str, Any] | None,
    project_id: str | None,
) -> dict[str, Any]:
    """Return task metadata with the compatibility project context applied."""
    data = dict(extra_data or {})
    if project_id:
        data[PROJECT_ID_KEY] = str(project_id)
    else:
        data.pop(PROJECT_ID_KEY, None)
    return data
