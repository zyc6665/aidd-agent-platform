"""Workflow run persistence and synchronization service."""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.common.exceptions import ValidationException
from app.common.time import utcnow_iso
from app.models.tasks import Task, TaskStatus
from app.models.users import User
from app.models.workflows import WorkflowRun
from app.schemas.workflows import WorkflowRunCreate
from app.services.project_migration import ensure_migration_project_for_owner
from app.tasks.cancellation import cancel_platform_task
from app.services.workflow_cancellation import mark_workflow_run_canceled
from app.services.workflow_inputs import validate_input_files
from app.services.workflow_loop_scheduler import reconcile_loop_body
from app.services.workflow_map_scheduler import reconcile_map_sub_tasks
from app.services.workflow_node_states import initial_node_states
from app.services.workflow_run_access import ensure_run_operation_access
from app.services.workflow_run_materialization import (
    materialize_workflow_run_definition,
    workflow_requires_standard_binding_project,
)
from app.services.workflow_run_queries import load_definition_for_run, load_run_for_user
from app.services.workflow_run_retry import prepare_workflow_node_retry
from app.services.workflow_scheduler import start_ready_workflow_nodes
from app.services.workflow_task_success import apply_successful_task_outputs
from app.services.workflow_validation import (
    is_loop_node,
    is_map_node,
    nodes_by_id,
    required_workflow_inputs,
    validate_workflow_definition,
)
from app.services.workflow_waiting_task import load_finished_workflow_node_task


WORKFLOW_RUN_TERMINAL_STATUSES = {"success", "failure", "canceled"}


async def prepare_workflow_run(
    db: AsyncSession,
    *,
    current_user: User,
    workflow_definition_id: str,
    data: WorkflowRunCreate,
) -> WorkflowRun:
    """加载定义、校验输入并物化一条 ``pending`` 运行记录（只 flush）。

    不调用 ``start_ready_workflow_nodes``、不 commit：供研究模式 T2 绑定在
    同一事务内创建运行记录，提交后再由 T3 派发；旧快捷路径
    :func:`create_workflow_run` 也先调用本函数再推进调度，保持原行为。
    """
    workflow = await load_definition_for_run(
        db,
        workflow_definition_id=workflow_definition_id,
        current_user=current_user,
    )
    definition = {
        "nodes": [dict(node) for node in (workflow.nodes or [])],
        "edges": [dict(edge) for edge in (workflow.edges or [])],
        "selected_tool_by_node": dict(workflow.selected_tool_by_node or {}),
        "artifact_bindings_by_node": dict(workflow.artifact_bindings_by_node or {}),
    }
    execution_order = validate_workflow_definition(definition)
    materialized_definition = await materialize_workflow_run_definition(
        db,
        definition=definition,
    )
    input_files = await validate_input_files(
        db,
        current_user=current_user,
        input_files=data.input_files,
        project_id=workflow.project_id,
    )
    missing_inputs = sorted(required_workflow_inputs(definition) - set(input_files.keys()))
    if missing_inputs:
        raise ValidationException(
            "Workflow run is missing required inputs: " + ", ".join(missing_inputs)
        )

    project_id = workflow.project_id
    if project_id is None and await workflow_requires_standard_binding_project(
        db,
        materialized_definition,
    ):
        project = await ensure_migration_project_for_owner(db, current_user)
        project_id = str(project.id)

    run = WorkflowRun(
        owner_id=current_user.id,
        workflow_definition_id=workflow.id,
        project_id=project_id,
        name=data.name or workflow.name,
        status="pending",
        definition=materialized_definition,
        input_files=input_files,
        execution_order=execution_order,
        node_states=initial_node_states(materialized_definition, execution_order),
        artifact_lineage={},
    )
    db.add(run)
    await db.flush()
    return run


async def create_workflow_run(
    db: AsyncSession,
    *,
    current_user: User,
    workflow_definition_id: str,
    data: WorkflowRunCreate,
    schedule_task_fn,
) -> WorkflowRun:
    """旧快捷工作流入口：准备运行记录后立即推进就绪节点（原公共行为）。"""
    run = await prepare_workflow_run(
        db,
        current_user=current_user,
        workflow_definition_id=workflow_definition_id,
        data=data,
    )
    await start_ready_workflow_nodes(
        db,
        current_user=current_user,
        run=run,
        schedule_task_fn=schedule_task_fn,
    )
    return run


async def _research_dispatch_allowed(
    db: AsyncSession, *, run: WorkflowRun
) -> bool:
    """研究关联运行在调用调度器前执行共享持久准入；旧快捷运行直接放行。

    返回 ``True`` 表示允许 ``start_ready_workflow_nodes``；``False`` 表示当前
    处于取消/撤权/暂停/未提交绑定/版本漂移等状态，只能回填已完成任务输出，
    不得创建新的执行尝试。
    """
    from app.services.campaigns.bridge import research_dispatch_admission

    if db is None:
        # 仅单测会用 None 注入假会话；无持久层时按旧快捷路径放行。
        return True
    admission = await research_dispatch_admission(
        db, run_id=str(run.id), run=run, lock=True
    )
    if admission is None:
        return True
    return bool(admission.allowed)


async def _lock_run_row(db: AsyncSession, run_id: str) -> WorkflowRun | None:
    """持行锁重读最新 WorkflowRun，避免并发取消被调度/同步覆盖。"""
    return (
        await db.execute(
            select(WorkflowRun)
            .where(WorkflowRun.id == str(run_id))
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()


def _merged_canceled_node_states(
    node_states: dict,
    fresh_node_states: dict | None,
) -> dict:
    """保留最新持久层中已取消节点，禁止被本地在途状态覆盖回 waiting_task。"""
    merged = dict(node_states)
    for node_id, fresh_state in (fresh_node_states or {}).items():
        if (
            isinstance(fresh_state, dict)
            and fresh_state.get("status") == "canceled"
        ):
            merged[node_id] = dict(fresh_state)
    return merged


async def _persist_run_state_preserving_canceled(
    db: AsyncSession,
    *,
    run: WorkflowRun,
    node_states: dict,
    artifact_lineage: dict,
) -> WorkflowRun:
    """提交前持锁合入已取消节点状态；运行已取消时保持取消终态。"""
    locked = await _lock_run_row(db, str(run.id))
    target = locked or run
    fresh_states = dict(target.node_states or {})
    target.node_states = _merged_canceled_node_states(node_states, fresh_states)
    target.artifact_lineage = artifact_lineage
    return target


async def sync_workflow_run(
    db: AsyncSession,
    *,
    current_user: User,
    run_id: str,
    schedule_task_fn,
) -> WorkflowRun:
    run = await load_run_for_user(db, run_id=run_id, current_user=current_user)
    node_states = dict(run.node_states or {})
    artifact_lineage = dict(run.artifact_lineage or {})

    for node_id in run.execution_order or []:
        state = dict(node_states.get(node_id) or {})
        if state.get("status") != "waiting_task":
            continue

        # Map nodes have sub-tasks; delegate to reconcile_map_sub_tasks
        definition = dict(run.definition or {})
        indexed_nodes = nodes_by_id(definition)
        node = indexed_nodes.get(node_id)
        if is_map_node(node) and state.get("sub_tasks"):
            await reconcile_map_sub_tasks(
                db,
                node_id=node_id,
                state=state,
                node_states=node_states,
                run=run,
            )
            # A composite node's task_id belongs to its children.  Falling
            # through to ``load_finished_workflow_node_task`` would read the
            # *map node* state (no task_id while children run) and fail the
            # parent in the middle of its own sub-tasks.
            continue

        # Loop nodes have body sub-tasks; delegate to reconcile_loop_body
        if is_loop_node(node) and state.get("loop_body_states"):
            await reconcile_loop_body(
                db,
                node_id=node_id,
                node=node,
                state=state,
                node_states=node_states,
                run=run,
            )
            continue

        task = await load_finished_workflow_node_task(
            db,
            run=run,
            node_states=node_states,
            node_id=node_id,
            state=state,
        )
        if task is None:
            continue

        await apply_successful_task_outputs(
            db,
            run=run,
            node_states=node_states,
            artifact_lineage=artifact_lineage,
            node_id=node_id,
            state=state,
            task=task,
        )

    if run.status != "failure":
        if await _research_dispatch_allowed(db, run=run):
            run.node_states = node_states
            run.artifact_lineage = artifact_lineage
            await start_ready_workflow_nodes(
                db,
                current_user=current_user,
                run=run,
                schedule_task_fn=schedule_task_fn,
            )
            run = await load_run_for_user(db, run_id=run_id, current_user=current_user)
        else:
            # 已完成任务输出回填保留，但不创建新派发。提交前保留并发取消写入
            # 的 canceled 节点状态，避免把已取消节点覆盖回 waiting_task。
            await _persist_run_state_preserving_canceled(
                db,
                run=run,
                node_states=node_states,
                artifact_lineage=artifact_lineage,
            )
            await db.commit()
            await db.refresh(run)
    else:
        await _persist_run_state_preserving_canceled(
            db,
            run=run,
            node_states=node_states,
            artifact_lineage=artifact_lineage,
        )
        await db.commit()
        await db.refresh(run)
    return run


async def _sync_research_run_cancel_requested(
    db: AsyncSession,
    *,
    run: WorkflowRun,
    current_user: User,
) -> bool:
    """研究关联 run 取消时联动执行意图（锁 Campaign/ExecutionIntent）。"""
    from app.services.campaigns.bridge import mark_research_run_cancel_requested

    return await mark_research_run_cancel_requested(
        db,
        run_id=str(run.id),
        reason="workflow_run_canceled",
        actor_id=str(current_user.id),
    )


async def cancel_workflow_run(
    db: AsyncSession,
    *,
    current_user: User,
    run_id: str,
) -> WorkflowRun:
    run = await load_run_for_user(db, run_id=run_id, current_user=current_user)
    await ensure_run_operation_access(db, run=run, current_user=current_user)

    if run.status == "canceled":
        # 重复取消幂等：确保研究关联运行已协同写过 cancel_state=requested，
        # 旧快捷运行 helper 返回 False 不改任何数据。
        if await _sync_research_run_cancel_requested(
            db, run=run, current_user=current_user
        ):
            await db.commit()
            await db.refresh(run)
        return run
    if run.status in WORKFLOW_RUN_TERMINAL_STATUSES:
        raise ValidationException(f"Cannot cancel terminal workflow run: {run.status}")

    # 研究关联 run：先按固定锁序锁 Campaign → ExecutionIntent 并写请求取消，
    # 再锁 WorkflowRun 落取消状态；与派发准入共用 Campaign 行锁边界，阻止后续
    # 调度/同步把节点覆盖回 waiting_task 或误标 intent submitted。
    await _sync_research_run_cancel_requested(
        db, run=run, current_user=current_user
    )
    locked_run = await _lock_run_row(db, str(run.id))
    if locked_run is not None:
        run = locked_run
    if run.status == "canceled":
        await db.commit()
        await db.refresh(run)
        return run
    if run.status in WORKFLOW_RUN_TERMINAL_STATUSES:
        raise ValidationException(f"Cannot cancel terminal workflow run: {run.status}")

    task_ids = set(mark_workflow_run_canceled(run, finished_at=utcnow_iso()))
    # 除节点状态里记录的 task_id 外，再兜底纳入该 run 名下仍在途的任务：
    # 取消与调度并发时，刚提交的任务可能还来不及写回 node_states。
    active_task_ids = (
        await db.execute(
            select(Task.id).where(
                Task.workflow_run_id == str(run.id),
                Task.status.in_(
                    (
                        TaskStatus.PENDING.value,
                        TaskStatus.QUEUED.value,
                        TaskStatus.RUNNING.value,
                    )
                ),
            )
        )
    ).scalars().all()
    task_ids.update(str(task_id) for task_id in active_task_ids)

    if task_ids:
        result = await db.execute(select(Task).where(Task.id.in_(sorted(task_ids))))
        for task in result.scalars().all():
            await cancel_platform_task(db, task=task, current_user=current_user)

    await db.commit()
    await db.refresh(run)
    return run


async def retry_workflow_run_node(
    db: AsyncSession,
    *,
    current_user: User,
    run_id: str,
    node_id: str,
    schedule_task_fn,
) -> WorkflowRun:
    run = await load_run_for_user(db, run_id=run_id, current_user=current_user)
    await ensure_run_operation_access(db, run=run, current_user=current_user)
    prepare_workflow_node_retry(run, node_id=node_id)

    if await _research_dispatch_allowed(db, run=run):
        await start_ready_workflow_nodes(
            db,
            current_user=current_user,
            run=run,
            schedule_task_fn=schedule_task_fn,
        )
    else:
        await _persist_run_state_preserving_canceled(
            db,
            run=run,
            node_states=dict(run.node_states or {}),
            artifact_lineage=dict(run.artifact_lineage or {}),
        )
        await db.commit()
        await db.refresh(run)
    return await load_run_for_user(db, run_id=run_id, current_user=current_user)
