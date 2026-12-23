"""Workflow loop node scheduling and reconciliation."""

from __future__ import annotations

from typing import Any, Awaitable, Callable

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.common.exceptions import QuotaExceededException
from app.common.task_context import WorkflowTaskContext, workflow_task_context
from app.common.time import utcnow_iso
from app.models.tasks import Task, TaskStatus
from app.models.users import User
from app.models.workflows import WorkflowRun
from app.schemas.tasks import TaskCreate
from app.services.run_preparation import prepare_workflow_node_run
from app.services.workflow_loop_convergence import evaluate_loop_convergence
from app.services.workflow_task_lookup import find_existing_workflow_node_task
from app.services.workflow_tool_lookup import load_available_workflow_tool
from app.services.workflow_tool_version import load_resolved_tool_version, resolve_tool_version


ScheduleTaskFn = Callable[..., Awaitable[Any]]


async def schedule_loop_node(
    db: AsyncSession,
    *,
    current_user: User,
    run: WorkflowRun,
    node_id: str,
    node: dict[str, Any],
    node_states: dict[str, Any],
    schedule_task_fn: ScheduleTaskFn,
) -> bool:
    """调度 loop 节点的首次迭代。"""
    body: list[dict[str, Any]] = [dict(bn) for bn in node.get("body") or []]
    if not body:
        state = node_states.get(node_id) or {}
        state["status"] = "failure"
        state["error_message"] = "Loop node has no body nodes"
        node_states[node_id] = state
        return False

    max_iterations = int(node.get("max_iterations") or 10)
    state = dict(node_states.get(node_id) or {})

    if "loop_iteration" not in state:
        state["loop_iteration"] = 1
        state["loop_max_iterations"] = max_iterations
        state["loop_body_states"] = {}
        state["loop_history"] = []

    iteration = state["loop_iteration"]
    attempt = _workflow_node_attempt(state)

    # Validate and prepare every body node that still needs scheduling BEFORE
    # submitting any task.  A bad parameter contract on the second body node
    # used to fail the loop after the first task was already queued, leaving
    # sub-tasks that the (never-persisted) loop state did not track.
    #
    # Each plan carries its own tool: a loop body may contain several different
    # tools, and using the last iterated body's tool for every submission
    # silently ran the wrong tool for all but the final node.
    plans: list[tuple[str, str, Any, Any, Any]] = []
    for body_node in body:
        body_node_id = body_node.get("id")
        sub_node_id = f"{node_id}/{body_node_id}[{iteration}]"
        body_states: dict[str, Any] = state.setdefault("loop_body_states", {})
        existing = body_states.get(body_node_id, {})

        if existing.get("status") in ("pending", "waiting_task", "running", "success", "failure"):
            continue

        tool = await load_available_workflow_tool(db, node=body_node)
        resolved_version_id, _ = resolve_tool_version(
            body_states.get(body_node_id) or {}, body_node, tool
        )
        resolved_version = await load_resolved_tool_version(
            db, tool=tool, resolved_version_id=resolved_version_id
        )
        node_params = {
            **dict(body_node.get("params") or {}),
            "workflow_run_id": str(run.id),
            "workflow_node_id": str(sub_node_id),
            "workflow_definition_id": str(run.workflow_definition_id),
            "workflow_node_type": "loop_body",
            "workflow_node_attempt": attempt,
            "loop_iteration": iteration,
        }

        preparation_node = {
            **body_node,
            "semantic_inputs": dict(node.get("semantic_inputs") or {}),
            "artifact_inputs": dict(node.get("artifact_inputs") or {}),
            "artifact_input_slots": list(node.get("artifact_input_slots") or []),
        }
        prepared = await prepare_workflow_node_run(
            db,
            run=run,
            node_id=sub_node_id,
            node=preparation_node,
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
        plans.append((body_node_id, sub_node_id, prepared, resolved_version_id, tool))

    scheduled = False
    body_states = state.setdefault("loop_body_states", {})
    for plan_index, (
        body_node_id,
        sub_node_id,
        prepared,
        resolved_version_id,
        plan_tool,
    ) in enumerate(plans):
        node_params = prepared.params
        state["input_file_ids"] = prepared.file_ids
        state["input_bindings"] = prepared.input_bindings

        existing_task = await find_existing_workflow_node_task(
            db,
            run_id=str(run.id),
            node_id=str(sub_node_id),
            attempt=attempt,
            project_id=str(run.project_id) if run.project_id else None,
            tool_version_id=resolved_version_id,
        )

        if existing_task:
            body_states[body_node_id] = {
                "task_id": existing_task.id,
                "status": existing_task.status,
            }
            scheduled = True
            continue

        try:
            with workflow_task_context(
                WorkflowTaskContext(
                    run_id=str(run.id),
                    node_id=str(sub_node_id),
                    attempt=attempt,
                    project_id=(
                        str(run.project_id) if run.project_id else None
                    ),
                    definition_id=(
                        str(run.workflow_definition_id)
                        if run.workflow_definition_id
                        else None
                    ),
                    node_type="loop",
                    tool_version_id=resolved_version_id,
                )
            ):
                task = await schedule_task_fn(
                    db=db,
                    current_user=current_user,
                    task_data=TaskCreate(
                        name=f"Workflow {run.name} - {sub_node_id}",
                        project_id=run.project_id,
                        tool_id=plan_tool.id,
                        tool_version_id=resolved_version_id,
                        params=node_params,
                        file_ids=list(prepared.file_ids),
                        input_bindings=prepared.input_bindings,
                        standard_input_uploads=prepared.standard_input_uploads,
                    ),
                )
        except QuotaExceededException as exc:
            # As with map items: a mid-batch rejection must not discard the
            # body tasks already submitted by this pass.  The rejected body and
            # the remaining ones cannot be retried under this attempt (the
            # service already persisted a REJECTED row on the same workflow
            # key), so record them as failed; reconciliation fails the loop
            # once the live bodies reach a terminal state.
            if not (scheduled or body_states):
                raise
            message = getattr(exc, "message", None) or str(exc)
            for skipped_id, *_ in plans[plan_index:]:
                body_states[skipped_id] = {
                    "status": "failure",
                    "error_message": (
                        "Loop body submission aborted by quota rejection: "
                        f"{message}"
                    ),
                }
            state["loop_body_states"] = body_states
            node_states[node_id] = state
            break
        except Exception as exc:
            from app.services.campaigns.bridge import ResearchDispatchDenied

            if not isinstance(exc, ResearchDispatchDenied):
                raise
            # 与 map 一致：已创建任何 body 子任务/状态时父节点保持 waiting_task
            # 以保留在途任务对账语义；完全未派发才置 blocked，绝不回落 pending。
            state["loop_body_states"] = body_states
            if scheduled or body_states:
                state["status"] = "waiting_task"
                state["dispatch_denied_reason"] = exc.reason
                node_states[node_id] = state
            else:
                state["status"] = "blocked"
                state["blocked_reason"] = (
                    "Research dispatch denied: " + str(exc.reason or "unknown")
                )
                state["finished_at"] = utcnow_iso()
                node_states[node_id] = state
            raise

        body_states[body_node_id] = {
            "task_id": task.id,
            "status": "waiting_task",
        }
        state["loop_body_states"] = body_states
        node_states[node_id] = state
        scheduled = True

    state["loop_body_states"] = body_states

    if scheduled:
        state["status"] = "waiting_task"
    elif state.get("status") != "waiting_task":
        state["status"] = state.get("status", "pending")

    node_states[node_id] = state
    return scheduled


def _workflow_node_attempt(state: dict[str, Any]) -> int:
    """Return the retry attempt the loop node is currently on."""
    try:
        return max(1, int(state.get("workflow_node_attempt") or 1))
    except (TypeError, ValueError):
        return 1


async def reconcile_loop_body(
    db: AsyncSession,
    *,
    node_id: str,
    node: dict[str, Any],
    state: dict[str, Any],
    node_states: dict[str, Any],
    run: WorkflowRun,
) -> bool:
    """检查 loop body 任务状态，决定继续迭代或结束。"""
    body: list[dict[str, Any]] = [dict(bn) for bn in node.get("body") or []]
    body_states: dict[str, Any] = dict(state.get("loop_body_states") or {})

    if not body or not body_states:
        return False

    all_done = True
    any_failed = False

    for body_node in body:
        body_node_id = body_node.get("id")
        sub_state = dict(body_states.get(body_node_id) or {})

        if sub_state.get("status") in ("success", "failure"):
            if sub_state.get("status") == "failure":
                any_failed = True
            continue

        task_id = sub_state.get("task_id")
        if not task_id:
            # The scheduler only enters a loop while it is pending, so a body
            # that never received a task can no longer be dispatched.  Record
            # it as failed instead of waiting for it forever.
            sub_state["status"] = "failure"
            sub_state["error_message"] = "Loop body task was not scheduled"
            any_failed = True
            body_states[body_node_id] = sub_state
            continue

        task_result = await db.execute(
            select(Task)
            .options(selectinload(Task.outputs))
            .where(Task.id == str(task_id))
        )
        task = task_result.scalar_one_or_none()
        if not task:
            sub_state["status"] = "failure"
            sub_state["error_message"] = "Loop body task not found"
            any_failed = True
            body_states[body_node_id] = sub_state
            continue

        if task.status in {TaskStatus.PENDING.value, TaskStatus.QUEUED.value}:
            # 节点状态词表只有 pending/running，排队中按 pending 呈现
            sub_state["status"] = "pending"
            all_done = False
            body_states[body_node_id] = sub_state
            continue

        if task.status == TaskStatus.RUNNING.value:
            sub_state["status"] = "running"
            all_done = False
            body_states[body_node_id] = sub_state
            continue

        if task.status in {
            TaskStatus.FAILURE.value,
            TaskStatus.CANCELED.value,
            TaskStatus.TIMEOUT.value,
            # 同 workflow_waiting_task：被拒的循环体任务等同失败，
            # 否则循环永远等不到一个不会开始的任务。
            TaskStatus.REJECTED.value,
        }:
            sub_state["status"] = "failure"
            sub_state["error_message"] = task.error_message or "Loop body task failed"
            any_failed = True
        elif task.status == TaskStatus.SUCCESS.value:
            sub_state["status"] = "success"
            if task.outputs and task.outputs.result:
                sub_state["result"] = task.outputs.result

        body_states[body_node_id] = sub_state

    state["loop_body_states"] = body_states

    if not all_done:
        # A body may already have failed while its siblings are still running.
        # Close the loop only after every body reaches a terminal state: a
        # failed loop lets the run converge, and retrying the node then would
        # dispatch those live bodies a second time under a new attempt.
        state["status"] = "waiting_task"
        node_states[node_id] = state
        return False

    if any_failed:
        state["status"] = "failure"
        state["error_message"] = (
            f"Loop node {node_id} iteration {state.get('loop_iteration')} failed"
        )
        state["finished_at"] = utcnow_iso()
        node_states[node_id] = state
        return True

    iteration = state.get("loop_iteration", 1)
    max_iterations = state.get("loop_max_iterations", 10)

    history: list[dict[str, Any]] = state.get("loop_history") or []
    current_outputs = {
        bn_id: bs.get("result")
        for bn_id, bs in body_states.items()
    }
    history.append({
        "iteration": iteration,
        "outputs": current_outputs,
    })
    state["loop_history"] = history

    previous_outputs = history[-2].get("outputs") if len(history) >= 2 else None

    converged = evaluate_loop_convergence(
        node.get("convergence_condition"),
        body_states=body_states,
        previous_iteration_outputs=previous_outputs,
    )

    if converged or iteration >= max_iterations:
        state["status"] = "success"
        state["loop_converged"] = converged
        state["loop_total_iterations"] = iteration
        state["finished_at"] = utcnow_iso()
        merged_outputs: dict[str, Any] = {}
        for result in current_outputs.values():
            if isinstance(result, dict):
                merged_outputs.update(result)
        state["semantic_outputs"] = merged_outputs
        node_states[node_id] = state
        return True

    state["loop_iteration"] = iteration + 1
    state["loop_body_states"] = {}
    state["status"] = "pending"
    node_states[node_id] = state
    return False
