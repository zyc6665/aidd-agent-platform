"""工作流节点任务建任务幂等测试（Task 4-5）。

验证三件事：
1. 工作流调度器挂上服务端上下文后，建任务时把
   ``workflow_run_id``/``workflow_node_id``/``workflow_node_attempt`` 写进
   ``tasks`` 真列；
2. 同一 run+node+attempt 重复建任务时，唯一索引拒绝第二条插入，服务层捕获
   ``IntegrityError`` 后回查既有任务并原样返回，不新增行、不冒 500；
3. 普通提交（没有服务端上下文）即使在 params 里伪造 workflow_* 键，也不会
   写入工作流列，且这些键会从落库参数里清掉（Q-08）。
"""

from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
import pytest_asyncio
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

PROJECT_ROOT = Path(__file__).resolve().parents[1]
BACKEND_ROOT = PROJECT_ROOT / "apps" / "api"
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from app.common.task_context import WorkflowTaskContext, workflow_task_context  # noqa: E402
from app.database.base import Base  # noqa: E402
from app.models.tasks import Task, TaskInput, TaskStatus  # noqa: E402
from app.models.users import User  # noqa: E402
from app.schemas.tasks import TaskCreate  # noqa: E402
from app.services.run_preparation import PreparedRun  # noqa: E402
from app.services.workflow_task_lookup import WorkflowTaskAttributionConflict  # noqa: E402
from app.tasks import service as service_module  # noqa: E402
from app.tasks.service import create_and_schedule_tool_task  # noqa: E402

WORKFLOW_PARAMS = {
    "workflow_run_id": "run-1",
    "workflow_node_id": "node-a",
    "workflow_definition_id": "workflow-1",
}


@pytest_asyncio.fixture
async def db_session() -> AsyncSession:
    engine = create_async_engine(
        "sqlite+aiosqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    session_factory = async_sessionmaker(
        engine, class_=AsyncSession, expire_on_commit=False, autoflush=False
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    async with session_factory() as session:
        yield session
    await engine.dispose()


@pytest_asyncio.fixture
async def user(db_session: AsyncSession) -> User:
    owner = User(id="user-1", email="u@example.com", password_hash="hash")
    db_session.add(owner)
    await db_session.commit()
    return owner


async def _patch_creation_side_effects(monkeypatch: pytest.MonkeyPatch) -> None:
    tool = SimpleNamespace(id="tool-1", name="Score Tool", current_version_id="version-1")

    async def fake_prepare(**kwargs):
        prepared = PreparedRun(
            ready=True,
            project_id=None,
            params=dict(WORKFLOW_PARAMS),
            file_ids=[],
            input_bindings={},
            standard_input_uploads={},
            binding_decisions={},
        )
        return tool, SimpleNamespace(id="version-1"), "version-1", prepared, {}

    async def noop(*args, **kwargs):
        return None

    monkeypatch.setattr(service_module, "_prepare_tool_task_run", fake_prepare)
    monkeypatch.setattr(service_module, "_enforce_project_quota", noop)
    monkeypatch.setattr(service_module, "record_task_inputs", noop)
    monkeypatch.setattr(service_module, "record_tool_usage", noop)
    monkeypatch.setattr(service_module, "dispatch_tool_task", noop)
    monkeypatch.setattr(
        service_module,
        "get_audit_logger",
        lambda: SimpleNamespace(log_task_operation=lambda **kwargs: None),
    )


@pytest.mark.asyncio
async def test_workflow_node_task_creation_is_idempotent(
    db_session: AsyncSession, user: User, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _patch_creation_side_effects(monkeypatch)
    task_data = TaskCreate(tool_id="tool-1", name="node task", params=dict(WORKFLOW_PARAMS))
    context = WorkflowTaskContext(
        run_id="run-1",
        node_id="node-a",
        attempt=1,
        tool_version_id="version-1",
    )

    with workflow_task_context(context):
        first = await create_and_schedule_tool_task(
            db=db_session, current_user=user, task_data=task_data
        )
    with workflow_task_context(context):
        second = await create_and_schedule_tool_task(
            db=db_session, current_user=user, task_data=task_data
        )

    assert second.id == first.id

    stored = (
        await db_session.execute(
            select(Task).where(Task.workflow_run_id == "run-1")
        )
    ).scalars().all()
    assert len(stored) == 1
    assert stored[0].workflow_node_id == "node-a"
    assert stored[0].workflow_node_attempt == 1

    count = (
        await db_session.execute(select(func.count()).select_from(Task))
    ).scalar_one()
    assert int(count) == 1


@pytest.mark.asyncio
async def test_non_workflow_task_leaves_workflow_key_null(
    db_session: AsyncSession, user: User, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Q-08：客户端在 params 里伪造 workflow_* 键不能把普通任务并进别人的 run。"""
    await _patch_creation_side_effects(monkeypatch)
    task_data = TaskCreate(tool_id="tool-1", name="plain", params=dict(WORKFLOW_PARAMS))

    task = await create_and_schedule_tool_task(
        db=db_session, current_user=user, task_data=task_data
    )

    assert task.workflow_run_id is None
    assert task.workflow_node_id is None
    assert task.workflow_node_attempt is None

    # 伪造的 routing 键也不能留在落库参数里供历史回退查询误认领。
    stored_params = (
        await db_session.execute(
            select(TaskInput.params).where(TaskInput.task_id == task.id)
        )
    ).scalar_one()
    assert stored_params == {}


async def _add_occupying_task(
    db_session: AsyncSession,
    *,
    user: User,
    status: str,
    project_id: str | None,
) -> Task:
    occupant = Task(
        id=f"occupant-{status}",
        user_id=user.id,
        tool_id="tool-1",
        tool_version_id="version-1",
        project_id=project_id,
        name="occupying task",
        status=status,
        workflow_run_id="run-1",
        workflow_node_id="node-a",
        workflow_node_attempt=1,
    )
    db_session.add(occupant)
    await db_session.commit()
    return occupant


@pytest.mark.asyncio
async def test_workflow_node_project_mismatch_is_controlled_conflict(
    db_session: AsyncSession, user: User, monkeypatch: pytest.MonkeyPatch
) -> None:
    """三元组被另一项目的活跃任务占着：必须报受控冲突，不能冒 IntegrityError。

    Q-08 返修 P1：旧实现回查失配后 ``return None`` 让上层继续建任务，撞全量
    唯一索引再裸 ``raise``，节点每轮 reconcile 都是 500。现在服务层把占用者
    与失配维度交给调度器，由它把节点标记失败。
    """
    await _patch_creation_side_effects(monkeypatch)
    occupant = await _add_occupying_task(
        db_session,
        user=user,
        status=TaskStatus.PENDING.value,
        project_id="project-other",
    )
    task_data = TaskCreate(tool_id="tool-1", name="node task", params=dict(WORKFLOW_PARAMS))
    context = WorkflowTaskContext(
        run_id="run-1",
        node_id="node-a",
        attempt=1,
        project_id="project-1",
        tool_version_id="version-1",
    )

    with workflow_task_context(context):
        with pytest.raises(WorkflowTaskAttributionConflict) as excinfo:
            await create_and_schedule_tool_task(
                db=db_session, current_user=user, task_data=task_data
            )

    assert excinfo.value.occupied_task_id == occupant.id
    assert excinfo.value.mismatched_dimensions == ("project_id",)
    count = (
        await db_session.execute(select(func.count()).select_from(Task))
    ).scalar_one()
    assert int(count) == 1


@pytest.mark.asyncio
async def test_workflow_node_terminal_occupant_is_controlled_conflict(
    db_session: AsyncSession, user: User, monkeypatch: pytest.MonkeyPatch
) -> None:
    """占位行已终态时精确查询看不到它，仍要能识别出占用者并报受控冲突。

    唯一索引不区分状态；若只回查 ACTIVE 状态，会误以为「没人占用」而裸抛
    IntegrityError，节点再次陷入每轮 500。
    """
    await _patch_creation_side_effects(monkeypatch)
    occupant = await _add_occupying_task(
        db_session,
        user=user,
        status=TaskStatus.FAILURE.value,
        project_id="project-other",
    )
    task_data = TaskCreate(tool_id="tool-1", name="node task", params=dict(WORKFLOW_PARAMS))
    context = WorkflowTaskContext(
        run_id="run-1",
        node_id="node-a",
        attempt=1,
        project_id="project-1",
        tool_version_id="version-1",
    )

    with workflow_task_context(context):
        with pytest.raises(WorkflowTaskAttributionConflict) as excinfo:
            await create_and_schedule_tool_task(
                db=db_session, current_user=user, task_data=task_data
            )

    assert excinfo.value.occupied_task_id == occupant.id
    assert excinfo.value.mismatched_dimensions == ("project_id",)
