"""Workflow task lookup helpers."""

from __future__ import annotations

from sqlalchemy import Text, cast, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.common.exceptions import ConflictException
from app.common.task_context import task_project_id
from app.models.tasks import Task, TaskInput, TaskStatus

# 归属五元组里，run/node/attempt 由 SQL 条件过滤，剩下这两个维度的失配
# 说明「三元组已被占用，但占用的不是本次调度」。
MISMATCH_PROJECT = "project_id"
MISMATCH_TOOL_VERSION = "tool_version_id"
MISMATCH_OCCUPANCY = "occupancy"


class WorkflowTaskAttributionConflict(ConflictException):
    """工作流节点的幂等键已被另一条任务占用，且归属校验不通过。

    为什么必须显式抛出（而不是 ``return None`` 让调用方去新建）：唯一索引
    ``uq_tasks_workflow_node_attempt`` 是全量唯一（迁移 20261030_06），被占用的
    ``(run, node, attempt)`` 不会因为「查不到」而释放。旧实现 ``return None``
    后调用方继续建任务，撞唯一键 → ``IntegrityError`` → 回查仍失配 → 裸 ``raise``，
    该节点在每一轮 reconcile 都冒 500、永不推进（Q-08 返修）。

    这个异常携带占位任务与失配维度，调度器据此把节点标记为失败并给出可读原因。
    """

    def __init__(
        self,
        *,
        run_id: str,
        node_id: str,
        attempt: int,
        occupied_task_id: str | None,
        mismatched_dimensions: tuple[str, ...],
    ) -> None:
        self.run_id = str(run_id)
        self.node_id = str(node_id)
        self.attempt = int(attempt)
        self.occupied_task_id = (
            str(occupied_task_id) if occupied_task_id is not None else None
        )
        self.mismatched_dimensions = tuple(mismatched_dimensions)
        dimensions = ", ".join(self.mismatched_dimensions) or MISMATCH_OCCUPANCY
        super().__init__(
            "Workflow node task is occupied by another task: "
            f"run_id={self.run_id} node_id={self.node_id} "
            f"attempt={self.attempt} occupied_task_id={self.occupied_task_id} "
            f"mismatched={dimensions}",
            detail={
                "reason": "workflow_task_attribution_conflict",
                "run_id": self.run_id,
                "node_id": self.node_id,
                "attempt": self.attempt,
                "occupied_task_id": self.occupied_task_id,
                "mismatched_dimensions": list(self.mismatched_dimensions),
            },
        )


# 这些状态下的节点任务仍代表一次有效调度；终态 FAILURE/CANCELED/TIMEOUT/REJECTED
# 允许同一节点重新建任务（数据库幂等键此时已随旧任务存在，故重试走「就地重试」
# 同一 task 行，而不是新建行）。
ACTIVE_WORKFLOW_TASK_STATUSES = frozenset(
    {
        TaskStatus.PENDING.value,
        TaskStatus.QUEUED.value,
        TaskStatus.RUNNING.value,
        TaskStatus.SUCCESS.value,
    }
)


async def find_existing_workflow_node_task(
    db: AsyncSession,
    *,
    run_id: str,
    node_id: str,
    attempt: int = 1,
    project_id: str | None = None,
    tool_version_id: str | None = None,
) -> Task | None:
    """Return the task already scheduled for one workflow node attempt.

    查 ``(workflow_run_id, workflow_node_id, workflow_node_attempt)`` 三列
    （由迁移 20261030_06 落成真列 + 唯一索引），不再扫描「最近 20 条」再解析
    ``TaskInput.params``。

    Q-08：认领必须校验五元组 ``project / run / node / attempt /
    tool_version``。仅凭三列认领时，一条被历史回退逻辑误标（或并发写坏）的
    任务会把结果与谱系并进另一个项目 / 另一个工具版本的节点。调用方应传入
    ``project_id`` 与 ``tool_version_id``；不传时保留旧的宽松语义（仅供
    legacy 调用方/测试）。
    """
    result = await db.execute(
        select(Task)
        .where(
            Task.workflow_run_id == str(run_id),
            Task.workflow_node_id == str(node_id),
            Task.workflow_node_attempt == int(attempt),
            Task.status.in_(ACTIVE_WORKFLOW_TASK_STATUSES),
        )
        .order_by(Task.created_at.desc(), Task.id.desc())
        .limit(1)
    )
    found = result.scalar_one_or_none()
    if found is not None:
        mismatches = _claim_mismatches(
            found,
            project_id=project_id,
            tool_version_id=tool_version_id,
        )
        if mismatches:
            # 三元组仍被这一行占着（唯一索引全量生效）。返回 None 会让调用方
            # 新建任务并撞唯一键，所以这里必须把「被占用但不是本次调度」显式
            # 报告给调度器，由它把节点标记失败（Q-08 返修 P1）。
            raise WorkflowTaskAttributionConflict(
                run_id=run_id,
                node_id=node_id,
                attempt=attempt,
                occupied_task_id=found.id,
                mismatched_dimensions=tuple(mismatches),
            )
        return found

    legacy = await _find_legacy_task_by_params(
        db,
        run_id=str(run_id),
        node_id=str(node_id),
        attempt=int(attempt),
        project_id=project_id,
        tool_version_id=tool_version_id,
    )
    if legacy is None:
        return None
    # 五元组已在回退查询里逐项校验；认领只补 run/node/attempt 三列，
    # 任务行自己的项目与工具版本不会被改写。
    return await _claim_snapshot_columns(
        db,
        legacy,
        run_id=str(run_id),
        node_id=str(node_id),
        attempt=int(attempt),
        project_id=project_id,
        tool_version_id=tool_version_id,
    )


def _claim_mismatches(
    task: Task,
    *,
    project_id: str | None,
    tool_version_id: str | None,
) -> list[str]:
    """五元组里 run/node/attempt 已在 SQL 过滤，这里补 project / tool_version。"""
    mismatches: list[str] = []
    if project_id is not None:
        task_project = task_project_id(task)
        if task_project is None or str(task_project) != str(project_id):
            mismatches.append(MISMATCH_PROJECT)
    if tool_version_id is not None:
        task_version = getattr(task, "tool_version_id", None)
        if task_version is None or str(task_version) != str(tool_version_id):
            mismatches.append(MISMATCH_TOOL_VERSION)
    return mismatches


def _claim_matches(
    task: Task,
    *,
    project_id: str | None,
    tool_version_id: str | None,
) -> bool:
    """五元组里 run/node/attempt 已在 SQL 过滤，这里补 project / tool_version。"""
    return not _claim_mismatches(
        task,
        project_id=project_id,
        tool_version_id=tool_version_id,
    )


# 历史任务只能按服务端上下文写入的**规范键名**认领。旧驼峰拼写（
# ``workflowRunId`` 等）不再接受：它们无法区分服务端注入与客户端伪造，
# 而 Q-08 之后普通提交的规范键已在落库前剥除。
_LEGACY_RUN_PARAM_KEY = "workflow_run_id"
_LEGACY_NODE_PARAM_KEY = "workflow_node_id"
_LEGACY_ATTEMPT_PARAM_KEY = "workflow_node_attempt"


def _legacy_attempt(params: dict[str, object]) -> int | None:
    """读取历史 params 里的 attempt；缺失按 1，非法值视为不可认领。"""
    raw = params.get(_LEGACY_ATTEMPT_PARAM_KEY)
    if raw in (None, ""):
        return 1
    try:
        return max(int(raw), 1)
    except (TypeError, ValueError):
        return None


async def _find_legacy_task_by_params(
    db: AsyncSession,
    *,
    run_id: str,
    node_id: str,
    attempt: int,
    project_id: str | None,
    tool_version_id: str | None,
) -> Task | None:
    """回退按 ``TaskInput.params`` 找回没有快照列的历史任务。

    为什么需要：迁移 ``20261030_06`` 只给每组 ``(run, node)`` 里的一条历史行回填三列；
    同组若有多条非终态重复行，落选者三列留 NULL。没有这条回退，它们就再也查不到——
    调度器会另建一条新任务，而那条旧任务继续跑，重复占算力、重复写产物。这里查到即
    顺手认领（写回三列），下一个调度周期起就走精确三列查询。

    Q-08b：回退查询必须与精确查询一样按五元组过滤。此前只看 run/node 就把
    请求里的 attempt 写回，attempt=1 的历史行会被 attempt=2 的查询认领，
    幂等键形同虚设；project/tool_version 也必须在这里逐候选校验，否则第一
    个 params 匹配但项目不符的候选会遮住后面真正匹配的行。
    """
    result = await db.execute(
        select(Task)
        .join(TaskInput, TaskInput.task_id == Task.id)
        .where(
            Task.workflow_run_id.is_(None),
            Task.status.in_(ACTIVE_WORKFLOW_TASK_STATUSES),
            cast(TaskInput.params, Text).like(f"%{node_id}%"),
        )
        .order_by(Task.created_at.asc(), Task.id.asc())
    )
    for task in result.scalars().all():
        row = await db.execute(select(TaskInput.params).where(TaskInput.task_id == task.id))
        params = row.scalar_one_or_none()
        if not isinstance(params, dict):
            continue
        if str(params.get(_LEGACY_RUN_PARAM_KEY) or "") != run_id:
            continue
        if str(params.get(_LEGACY_NODE_PARAM_KEY) or "") != node_id:
            continue
        if _legacy_attempt(params) != attempt:
            continue
        if not _claim_matches(
            task,
            project_id=project_id,
            tool_version_id=tool_version_id,
        ):
            continue
        return task
    return None


async def _claim_snapshot_columns(
    db: AsyncSession,
    task: Task,
    *,
    run_id: str,
    node_id: str,
    attempt: int,
    project_id: str | None,
    tool_version_id: str | None,
) -> Task | None:
    """给回退查到的历史行补写三列；并发下只允许一个写入者成功。

    用 ``WHERE workflow_run_id IS NULL`` 保证「谁先认领谁生效」，撞唯一索引说明别人
    已经认领了另一行，此时重新精确查一次；Q-08b 要求这次回查重新应用五元组，
    不能因为「刚插入失败」就跳过 project/tool_version 校验。
    """
    try:
        async with db.begin_nested():
            await db.execute(
                update(Task)
                .where(Task.id == task.id, Task.workflow_run_id.is_(None))
                .values(
                    workflow_run_id=run_id,
                    workflow_node_id=node_id,
                    workflow_node_attempt=attempt,
                )
            )
    except IntegrityError:
        claimed = await _find_by_snapshot(
            db,
            run_id=run_id,
            node_id=node_id,
            attempt=attempt,
        )
        if claimed is not None and _claim_matches(
            claimed,
            project_id=project_id,
            tool_version_id=tool_version_id,
        ):
            return claimed
        return None
    refreshed = await db.get(Task, task.id, populate_existing=True)
    return refreshed or task


async def _find_by_snapshot(
    db: AsyncSession,
    *,
    run_id: str,
    node_id: str,
    attempt: int,
) -> Task | None:
    result = await db.execute(
        select(Task).where(
            Task.workflow_run_id == run_id,
            Task.workflow_node_id == node_id,
            Task.workflow_node_attempt == attempt,
            Task.status.in_(ACTIVE_WORKFLOW_TASK_STATUSES),
        )
    )
    return result.scalars().first()


async def find_task_occupying_workflow_node(
    db: AsyncSession,
    *,
    run_id: str,
    node_id: str,
    attempt: int,
) -> Task | None:
    """Return the row holding ``(run, node, attempt)`` regardless of status.

    唯一索引不区分状态：一条已终态（FAILURE/CANCELED/...）的行同样占着三元组。
    精确查询只认 ACTIVE 状态，所以插入撞唯一键后仍可能「查不到」占用者；这里
    补一次不带状态过滤的查询，让调用方能把控制流变成明确的归属冲突，而不是
    裸 ``raise IntegrityError``（Q-08 返修 P1）。
    """
    result = await db.execute(
        select(Task)
        .where(
            Task.workflow_run_id == str(run_id),
            Task.workflow_node_id == str(node_id),
            Task.workflow_node_attempt == int(attempt),
        )
        .order_by(Task.created_at.desc(), Task.id.desc())
        .limit(1)
    )
    return result.scalar_one_or_none()
