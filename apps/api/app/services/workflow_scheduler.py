"""Workflow node scheduling service."""

from __future__ import annotations

import logging
from typing import Any, Awaitable, Callable

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.common.exceptions import QuotaExceededException, ValidationException
from app.common.time import utcnow
from app.models.users import User
from app.models.workflows import WorkflowRun
from app.services.workflow_condition_scheduler import schedule_condition_node
from app.services.workflow_dependencies import dependencies_satisfied
from app.services.workflow_loop_scheduler import schedule_loop_node
from app.services.workflow_map_scheduler import schedule_map_node
from app.services.workflow_run_failures import mark_workflow_node_failed
from app.services.workflow_skip import skip_dependents_of_failed_nodes
from app.services.workflow_task_lookup import WorkflowTaskAttributionConflict
from app.services.workflow_tool_scheduler import schedule_workflow_node
from app.services.workflow_validation import (
    is_condition_node,
    is_loop_node,
    is_map_node,
    is_tool_node,
    nodes_by_id,
)

logger = logging.getLogger(__name__)


ScheduleTaskFn = Callable[..., Awaitable[Any]]

# 节点进入这些状态即视为已终结，不再参与调度；run 收口时据此判定是否收敛。
TERMINAL_NODE_STATUSES = frozenset({"success", "failure", "skipped", "blocked"})
# 其中这两种表示「未成功」：任一出现即把 run 收敛为 failure。
FAILED_NODE_STATUSES = frozenset({"failure", "blocked"})


async def start_ready_workflow_nodes(
    db: AsyncSession,
    *,
    current_user: User,
    run: WorkflowRun,
    schedule_task_fn: ScheduleTaskFn,
) -> int:
    definition = dict(run.definition or {})
    node_states = dict(run.node_states or {})
    indexed_nodes = nodes_by_id(definition)
    scheduled_count = 0

    # 研究关联 run 的每个任务创建边界都重新加锁执行共享持久准入；旧快捷
    # workflow run（无 ExecutionIntent）返回 None，保持原路完全不变。
    from app.services.campaigns.bridge import (
        ResearchDispatchDenied,
        build_research_dispatch_guard,
    )

    dispatch_guard = await build_research_dispatch_guard(
        db, run=run, schedule_task_fn=schedule_task_fn
    )
    active_schedule_task_fn = (
        dispatch_guard if dispatch_guard is not None else schedule_task_fn
    )
    dispatch_denied = False

    # Kill unreachable branches before scheduling: a node whose dependency
    # already failed (detected by an earlier sync, possibly in another branch)
    # must never be submitted in this pass.
    skip_dependents_of_failed_nodes(node_states, definition=definition)

    for current_node_id in run.execution_order or []:
        state = dict(node_states.get(current_node_id) or {})
        node = indexed_nodes[current_node_id]
        resuming_map = is_map_node(node) and state.get("status") == "waiting_task"
        if state.get("status") not in {None, "pending", "ready"} and not resuming_map:
            continue
        if resuming_map:
            # A map node keeps its ``waiting_task`` status while its first
            # batch runs.  Without re-entering the scheduler here, items that
            # never fit under ``max_parallelism`` were never submitted and the
            # map waited forever.
            if not _map_has_pending_items(state, node):
                continue
        elif not dependencies_satisfied(
            definition=definition,
            node_states=node_states,
            node_id=current_node_id,
        ):
            continue

        try:
            if is_condition_node(node):
                if await schedule_condition_node(
                    run=run,
                    node_id=current_node_id,
                    node=node,
                    node_states=node_states,
                ):
                    scheduled_count += 1
            elif is_map_node(node):
                if await schedule_map_node(
                    db,
                    current_user=current_user,
                    run=run,
                    node_id=current_node_id,
                    node=node,
                    node_states=node_states,
                    schedule_task_fn=active_schedule_task_fn,
                ):
                    scheduled_count += 1
            elif is_tool_node(node):
                if await schedule_workflow_node(
                    db,
                    current_user=current_user,
                    run=run,
                    node_id=current_node_id,
                    node=node,
                    node_states=node_states,
                    schedule_task_fn=active_schedule_task_fn,
                ):
                    scheduled_count += 1
            elif is_loop_node(node):
                if await schedule_loop_node(
                    db,
                    current_user=current_user,
                    run=run,
                    node_id=current_node_id,
                    node=node,
                    node_states=node_states,
                    schedule_task_fn=active_schedule_task_fn,
                ):
                    scheduled_count += 1
        except ResearchDispatchDenied:
            # 持久准入失败（取消/撤权/暂停/漂移/绑定未提交）：当前及后续节点
            # 一律不得创建新任务；已创建的在途任务由后续取消/对账语义处理。
            dispatch_denied = True
        except WorkflowTaskAttributionConflict as exc:
            # 幂等键被另一条任务占着且归属失配（Q-08 返修 P1）。这不是可重试的
            # 暂时性错误：同一 (run, node, attempt) 在唯一索引下永远建不出新行，
            # 每轮 reconcile 重复尝试只会刷 500。把节点标记失败并留下占用者与
            # 失配维度，run 才能收敛；用户重试节点会走递增后的 attempt 重新调度。
            _record_workflow_attribution_conflict(exc.mismatched_dimensions)
            mark_workflow_node_failed(
                run,
                node_states=node_states,
                node_id=current_node_id,
                state=dict(node_states.get(current_node_id) or state),
                error_message=exc.message,
            )
        except ValidationException as exc:
            # An invalid node contract (missing tool, bad params, foreign
            # pinned version) is deterministic.  Fail this node and keep
            # scheduling independent branches instead of aborting the run and
            # poisoning the reconciliation batch for every other run.
            mark_workflow_node_failed(
                run,
                node_states=node_states,
                node_id=current_node_id,
                state=dict(node_states.get(current_node_id) or state),
                error_message=exc.message or str(exc),
            )
        except QuotaExceededException as exc:
            # Quota rejection is deterministic for this node too.  Letting it
            # escape aborted the whole run *and* every other run sharing the
            # reconciliation batch; leaving the node pending made it retry the
            # same doomed submission on every sync.
            mark_workflow_node_failed(
                run,
                node_states=node_states,
                node_id=current_node_id,
                state=dict(node_states.get(current_node_id) or state),
                error_message=exc.message or str(exc),
            )

        # Any failure produced above (invalid contract, quota, condition
        # evaluation error) must kill its dependents before the next node is
        # examined: a failed loop body’s downstream used to be schedulable in
        # the very same pass.
        skip_dependents_of_failed_nodes(node_states, definition=definition)
        if dispatch_denied:
            break

    if dispatch_guard is not None:
        # map/loop 节点可能在批量提交中途被准入拒绝而抛出，此时已成功提交的
        # 任务由 guard 计数，run 仍需进入 waiting_task 而不是回落 pending。
        scheduled_count = max(
            scheduled_count, int(dispatch_guard.scheduled_calls)
        )
    new_status = run.status
    new_finished_at = run.finished_at
    new_error_message = run.error_message
    new_started_at = run.started_at
    if scheduled_count > 0:
        new_status = "waiting_task"
        # A node failure no longer stamps the run terminal, but another pass of
        # this function may have; the run is still active while branches make
        # progress.  A terminal error message would then describe a run that is
        # no longer finished, so clear it together with ``finished_at``.
        new_finished_at = None
        new_error_message = None
        new_started_at = new_started_at or utcnow()
    elif run.execution_order and all(
        (node_states.get(current_node_id) or {}).get("status")
        in TERMINAL_NODE_STATUSES
        for current_node_id in run.execution_order
    ):
        failed_node_ids = [
            current_node_id
            for current_node_id in run.execution_order
            if (node_states.get(current_node_id) or {}).get("status")
            in FAILED_NODE_STATUSES
        ]
        new_status = "failure" if failed_node_ids else "success"
        new_finished_at = utcnow()
        if not failed_node_ids:
            # A successful run must not keep the error of a branch that was
            # retried or otherwise recovered.
            new_error_message = None
        if failed_node_ids and not new_error_message:
            node_errors = [
                str((node_states.get(failed_id) or {}).get("error_message") or "")
                for failed_id in failed_node_ids
            ]
            node_errors = [message for message in node_errors if message]
            new_error_message = (
                node_errors[0]
                if node_errors
                else (
                    "Workflow run stopped because node(s) failed or blocked: "
                    + ", ".join(failed_node_ids)
                )
            )
    elif run.status == "pending":
        new_status = "pending"

    # 取消竞态防护：持行锁重读最新运行状态。工作流取消入口可能与调度器并发
    # 提交，若运行/节点已被取消，任何在途调度都不能把它覆盖回 waiting_task。
    locked_run = None
    run_identity = getattr(run, "id", None)
    if run_identity is not None and hasattr(db, "execute"):
        locked_run = (
            await db.execute(
                select(WorkflowRun)
                .where(WorkflowRun.id == str(run_identity))
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        ).scalar_one_or_none()
    if locked_run is not None:
        fresh_states = dict(locked_run.node_states or {})
        merged_states = dict(node_states)
        for node_id_value, fresh_state in fresh_states.items():
            if (
                isinstance(fresh_state, dict)
                and fresh_state.get("status") == "canceled"
            ):
                merged_states[node_id_value] = dict(fresh_state)
        node_states = merged_states
        if str(locked_run.status or "") == "canceled":
            new_status = "canceled"
            new_finished_at = locked_run.finished_at
            new_error_message = locked_run.error_message
            new_started_at = locked_run.started_at or new_started_at

    run.node_states = node_states
    run.status = new_status
    run.finished_at = new_finished_at
    run.error_message = new_error_message
    run.started_at = new_started_at

    await db.commit()
    await db.refresh(run)
    return scheduled_count


def _record_workflow_attribution_conflict(dimensions: tuple[str, ...]) -> None:
    """Count attribution conflicts without letting metrics break scheduling.

    Prometheus 未安装时 ``get_metrics().enabled`` 为 False，方法内部直接返回；
    万一指标模块本身出问题，也不能把一次本可受控失败的调度变成 500。
    """
    try:
        from app.monitoring.prometheus_metrics import get_metrics

        get_metrics().record_workflow_attribution_conflict(
            ",".join(dimensions) or "unknown"
        )
    except Exception:  # pragma: no cover - metrics must never be fatal
        logger.debug("failed to record workflow attribution conflict metric", exc_info=True)


def _map_has_pending_items(state: dict[str, Any], node: dict[str, Any]) -> bool:
    """Whether a running map node still has items that were never submitted.

    ``schedule_map_node`` only starts one batch at a time (``max_parallelism``);
    the remaining items are submitted by later scheduler passes.  A map node
    keeps ``waiting_task`` during its first batch, so the scheduler must look
    inside ``sub_tasks`` instead of skipping every non-pending node.
    """
    items = state.get("map_items")
    if not isinstance(items, list):
        # Not expanded yet; let schedule_map_node resolve the items.
        return True
    sub_tasks = {
        key: value for key, value in (state.get("sub_tasks") or {}).items()
        if isinstance(value, dict)
    }
    if len(sub_tasks) >= len(items):
        return False
    active = sum(
        1 for sub_state in sub_tasks.values()
        if sub_state.get("status") in ("pending", "waiting_task", "running")
    )
    try:
        max_parallelism = int(node.get("max_parallelism", 10))
    except (TypeError, ValueError):
        max_parallelism = 10
    return active < max_parallelism
