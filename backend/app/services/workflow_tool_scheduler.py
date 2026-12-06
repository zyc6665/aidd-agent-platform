"""Workflow tool node scheduling."""

from __future__ import annotations

from typing import Any, Awaitable, Callable

from sqlalchemy.ext.asyncio import AsyncSession

from app.common.task_context import WorkflowTaskContext, workflow_task_context
from app.common.time import utcnow_iso
from app.models.users import User
from app.models.workflows import WorkflowRun
from app.schemas.tasks import TaskCreate
from app.services.run_preparation import prepare_workflow_node_run
from app.services.workflow_task_lookup import find_existing_workflow_node_task
from app.services.workflow_tool_lookup import load_available_workflow_tool
from app.services.workflow_tool_version import load_resolved_tool_version, resolve_tool_version


ScheduleTaskFn = Callable[..., Awaitable[Any]]


def _workflow_node_attempt(state: dict[str, Any]) -> int:
    """Return the retry attempt the node is currently on."""
    try:
        return max(1, int(state.get("workflow_node_attempt") or 1))
    except (TypeError, ValueError):
        return 1


async def schedule_workflow_node(
    db: AsyncSession,
    *,
    current_user: User,
    run: WorkflowRun,
    node_id: str,
    node: dict[str, Any],
    node_states: dict[str, Any],
    schedule_task_fn: ScheduleTaskFn,
) -> bool:
    """Prepare inputs and schedule one plain tool node."""
    state = dict(node_states.get(node_id) or {})
    if state.get("task_id"):
        state["status"] = "waiting_task"
        node_states[node_id] = state
        return False

    attempt = _workflow_node_attempt(state)
    tool = await load_available_workflow_tool(db, node=node)
    resolved_version_id, resolved_version_label = resolve_tool_version(state, node, tool)
    resolved_version = await load_resolved_tool_version(
        db, tool=tool, resolved_version_id=resolved_version_id
    )
    # Record the version that was actually loaded and validated.  The label
    # returned by ``resolve_tool_version`` is None for a legacy snapshot that
    # carried only an id; persisting it would leave the node state claiming
    # the wrong (or no) version while the task ran under another one.
    actual_version_id = getattr(resolved_version, "id", None) or resolved_version_id
    actual_version_label = getattr(resolved_version, "version", None) or resolved_version_label
    node_params = {
        **dict(node.get("params") or {}),
        "workflow_run_id": str(run.id),
        "workflow_node_id": str(node_id),
        "workflow_definition_id": str(run.workflow_definition_id),
        "workflow_node_type": str(node.get("kind") or node.get("type") or "tool"),
        "workflow_node_attempt": attempt,
    }
    prepared = await prepare_workflow_node_run(
        db,
        run=run,
        node_id=node_id,
        node=node,
        node_states=node_states,
        tool=tool,
        current_user=current_user,
        params=node_params,
        tool_version=resolved_version,
    )
    if prepared is None:
        return False
    if prepared.binding_decisions:
        state["binding_decisions"] = prepared.binding_decisions
        node_states[node_id] = state
    if not prepared.ready:
        state.update(
            {
                "status": "blocked",
                "blocked_reason": prepared.blocked_reason,
                "finished_at": utcnow_iso(),
            }
        )
        node_states[node_id] = state
        return False

    input_file_ids = prepared.file_ids
    task_input_bindings = prepared.input_bindings
    node_params = prepared.params
    existing_task = await find_existing_workflow_node_task(
        db,
        run_id=str(run.id),
        node_id=str(node_id),
        attempt=attempt,
        project_id=str(run.project_id) if run.project_id else None,
        tool_version_id=actual_version_id,
    )
    if existing_task:
        state.update(
            {
                "status": "waiting_task",
                "tool_id": tool.id,
                "tool_slug": tool.slug,
                "tool_version_id": actual_version_id,
                "tool_version": {
                    "id": actual_version_id,
                    "version": actual_version_label,
                },
                "task_id": existing_task.id,
                "input_file_ids": input_file_ids,
                "input_bindings": task_input_bindings,
                "params": node_params,
                "started_at": state.get("started_at") or utcnow_iso(),
            }
        )
        node_states[node_id] = state
        return False

    # 归属只从这份服务端上下文进入建任务服务（Q-08）：params 里的
    # workflow_* 键只是工具输入的一部分，不能决定任务落到哪个 run/node。
    with workflow_task_context(
        WorkflowTaskContext(
            run_id=str(run.id),
            node_id=str(node_id),
            attempt=attempt,
            project_id=str(run.project_id) if run.project_id else None,
            definition_id=(
                str(run.workflow_definition_id)
                if run.workflow_definition_id
                else None
            ),
            node_type=str(node.get("kind") or node.get("type") or "tool"),
            tool_version_id=actual_version_id,
        )
    ):
        task = await schedule_task_fn(
            db=db,
            current_user=current_user,
            task_data=TaskCreate(
                name=f"Workflow {run.name} - {node_id}",
                project_id=run.project_id,
                tool_id=tool.id,
                tool_version_id=actual_version_id,
                params=node_params,
                file_ids=input_file_ids,
                input_bindings=task_input_bindings,
                standard_input_uploads=prepared.standard_input_uploads,
            ),
        )

    state = dict(node_states.get(node_id) or {})
    state.update(
        {
            "status": "waiting_task",
            "tool_id": tool.id,
            "tool_slug": tool.slug,
            "tool_version_id": actual_version_id,
            "tool_version": {
                "id": actual_version_id,
                "version": actual_version_label,
            },
            "task_id": task.id,
            "input_file_ids": input_file_ids,
            "input_bindings": task_input_bindings,
            "params": node_params,
            "started_at": utcnow_iso(),
        }
    )
    node_states[node_id] = state
    return True
