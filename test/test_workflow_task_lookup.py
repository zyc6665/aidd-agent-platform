"""Workflow task lookup tests."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest
import pytest_asyncio
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

PROJECT_ROOT = Path(__file__).resolve().parents[1]
BACKEND_ROOT = PROJECT_ROOT / "apps" / "api"
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from app.database.base import Base  # noqa: E402
from app.models.tasks import Task, TaskInput, TaskStatus  # noqa: E402
from app.models.users import User  # noqa: E402
from app.services.workflow_task_lookup import (  # noqa: E402
    MISMATCH_PROJECT,
    MISMATCH_TOOL_VERSION,
    WorkflowTaskAttributionConflict,
    _claim_snapshot_columns,
    find_existing_workflow_node_task,
    find_task_occupying_workflow_node,
)


@pytest_asyncio.fixture
async def db_session() -> AsyncSession:
    engine = create_async_engine(
        "sqlite+aiosqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    session_factory = async_sessionmaker(
        engine,
        class_=AsyncSession,
        expire_on_commit=False,
        autoflush=False,
    )

    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    async with session_factory() as session:
        yield session

    await engine.dispose()


def _task(
    *,
    task_id: str,
    status: str,
    run_id: str = "run-1",
    node_id: str = "node-a",
    attempt: int = 1,
    project_id: str | None = None,
    tool_version_id: str = "version-1",
) -> Task:
    return Task(
        id=task_id,
        user_id="user-1",
        tool_id="tool-1",
        tool_version_id=tool_version_id,
        project_id=project_id,
        name="workflow node task",
        status=status,
        workflow_run_id=run_id,
        workflow_node_id=node_id,
        workflow_node_attempt=attempt,
    )


@pytest.mark.asyncio
async def test_find_existing_workflow_node_task_returns_matching_active_task(
    db_session: AsyncSession,
) -> None:
    user = User(id="user-1", email="u@example.com", password_hash="hash")
    task = _task(task_id="task-1", status=TaskStatus.PENDING.value)
    db_session.add_all([
        user,
        task,
        TaskInput(
            task_id=task.id,
            params={"workflow_run_id": "run-1", "workflow_node_id": "node-a"},
            file_ids=[],
        ),
    ])
    await db_session.flush()

    found = await find_existing_workflow_node_task(
        db_session,
        run_id="run-1",
        node_id="node-a",
    )

    assert found is not None
    assert found.id == task.id


@pytest.mark.asyncio
async def test_find_existing_workflow_node_task_ignores_failed_tasks(
    db_session: AsyncSession,
) -> None:
    user = User(id="user-1", email="u@example.com", password_hash="hash")
    task = _task(task_id="task-1", status=TaskStatus.FAILURE.value)
    db_session.add_all([
        user,
        task,
        TaskInput(
            task_id=task.id,
            params={"workflow_run_id": "run-1", "workflow_node_id": "node-a"},
            file_ids=[],
        ),
    ])
    await db_session.flush()

    found = await find_existing_workflow_node_task(
        db_session,
        run_id="run-1",
        node_id="node-a",
    )

    assert found is None


@pytest.mark.asyncio
async def test_duplicate_workflow_node_attempt_is_rejected_by_unique_index(
    db_session: AsyncSession,
) -> None:
    """同一 run+node+attempt 的第二条任务必须被数据库唯一索引拒绝。"""
    user = User(id="user-1", email="u@example.com", password_hash="hash")
    db_session.add(user)
    db_session.add(_task(task_id="task-1", status=TaskStatus.PENDING.value))
    await db_session.flush()

    db_session.add(_task(task_id="task-2", status=TaskStatus.PENDING.value))
    with pytest.raises(IntegrityError):
        await db_session.flush()

    await db_session.rollback()


@pytest.mark.asyncio
async def test_lookup_claims_legacy_task_without_snapshot_columns(
    db_session: AsyncSession,
) -> None:
    """三列为 NULL 的历史任务要能被按 params 找回并就地认领。

    迁移 20261030_06 只给每组 (run, node) 里的一条行回填；同组若有多条非终态重复行，
    落选者三列留 NULL，没有回退查询它们就成了查不到但仍会继续跑的僵尸任务。
    """
    user = User(id="user-1", email="u@example.com", password_hash="hash")
    legacy = _task(
        task_id="legacy-1",
        status=TaskStatus.RUNNING.value,
        run_id=None,
        node_id=None,
        attempt=None,
    )
    db_session.add_all([
        user,
        legacy,
        TaskInput(
            task_id=legacy.id,
            params={"workflow_run_id": "run-1", "workflow_node_id": "node-a"},
            file_ids=[],
        ),
    ])
    await db_session.flush()

    found = await find_existing_workflow_node_task(db_session, run_id="run-1", node_id="node-a")
    assert found is not None
    assert found.id == legacy.id
    claimed = await db_session.get(Task, legacy.id, populate_existing=True)
    assert claimed.workflow_run_id == "run-1"
    assert claimed.workflow_node_id == "node-a"
    assert claimed.workflow_node_attempt == 1

    # 第二次走精确三列查询，仍返回同一条
    again = await find_existing_workflow_node_task(db_session, run_id="run-1", node_id="node-a")
    assert again is not None and again.id == legacy.id


@pytest.mark.asyncio
async def test_lookup_ignores_legacy_task_with_mismatched_params(
    db_session: AsyncSession,
) -> None:
    user = User(id="user-1", email="u@example.com", password_hash="hash")
    legacy = _task(
        task_id="legacy-2",
        status=TaskStatus.RUNNING.value,
        run_id=None,
        node_id=None,
        attempt=None,
    )
    db_session.add_all([
        user,
        legacy,
        TaskInput(
            task_id=legacy.id,
            params={"workflow_run_id": "run-9", "workflow_node_id": "node-a"},
            file_ids=[],
        ),
    ])
    await db_session.flush()

    found = await find_existing_workflow_node_task(db_session, run_id="run-1", node_id="node-a")
    assert found is None


@pytest.mark.asyncio
async def test_legacy_lookup_rejects_attempt_mismatch(
    db_session: AsyncSession,
) -> None:
    """历史行 attempt=1，用 attempt=2 查询必须查不到（Q-08b）。

    改前历史回退只看 run/node，随后把请求里的 attempt 写回，于是 attempt=2
    会认领 attempt=1 的任务，同一节点的不同执行轮次互相覆盖。
    """
    user = User(id="user-1", email="u@example.com", password_hash="hash")
    legacy = _task(
        task_id="legacy-attempt-1",
        status=TaskStatus.RUNNING.value,
        run_id=None,
        node_id=None,
        attempt=None,
    )
    db_session.add_all([
        user,
        legacy,
        TaskInput(
            task_id=legacy.id,
            params={
                "workflow_run_id": "run-1",
                "workflow_node_id": "node-a",
                "workflow_node_attempt": 1,
            },
            file_ids=[],
        ),
    ])
    await db_session.flush()

    found = await find_existing_workflow_node_task(
        db_session, run_id="run-1", node_id="node-a", attempt=2
    )

    assert found is None
    refreshed = await db_session.get(Task, legacy.id, populate_existing=True)
    assert refreshed.workflow_run_id is None
    assert refreshed.workflow_node_attempt is None


@pytest.mark.asyncio
async def test_legacy_lookup_ignores_non_canonical_param_spellings(
    db_session: AsyncSession,
) -> None:
    """认领只接受服务端上下文写入的规范键名，旧驼峰拼写不再可认领。"""
    user = User(id="user-1", email="u@example.com", password_hash="hash")
    legacy = _task(
        task_id="legacy-camel",
        status=TaskStatus.RUNNING.value,
        run_id=None,
        node_id=None,
        attempt=None,
    )
    db_session.add_all([
        user,
        legacy,
        TaskInput(
            task_id=legacy.id,
            params={"workflowRunId": "run-1", "workflowNodeId": "node-a"},
            file_ids=[],
        ),
    ])
    await db_session.flush()

    found = await find_existing_workflow_node_task(db_session, run_id="run-1", node_id="node-a")

    assert found is None
    refreshed = await db_session.get(Task, legacy.id, populate_existing=True)
    assert refreshed.workflow_run_id is None


@pytest.mark.asyncio
async def test_legacy_conflict_recheck_reapplies_project_and_tool_version(
    db_session: AsyncSession,
) -> None:
    """认领撞唯一索引后回查到的行，仍要重新校验 project/tool_version（Q-08b）。

    并发下另一个调度器先认领了同一条历史行；若回查只按 run/node/attempt
    返回，会把别的项目/工具版本的任务当成自己的。
    """
    user = User(id="user-1", email="u@example.com", password_hash="hash")
    legacy = _task(
        task_id="legacy-conflict",
        status=TaskStatus.RUNNING.value,
        run_id=None,
        node_id=None,
        attempt=None,
        project_id="project-1",
    )
    winner_project = _task(
        task_id="winner-project",
        status=TaskStatus.RUNNING.value,
        project_id="project-2",
    )
    winner_version = _task(
        task_id="winner-version",
        status=TaskStatus.RUNNING.value,
        project_id="project-1",
        tool_version_id="version-2",
    )
    db_session.add_all([user, legacy, winner_project])
    await db_session.flush()

    claimed = await _claim_snapshot_columns(
        db_session,
        legacy,
        run_id="run-1",
        node_id="node-a",
        attempt=1,
        project_id="project-1",
        tool_version_id="version-1",
    )
    assert claimed is None

    # 清掉项目不符的冲突行，换成工具版本不符的冲突行，同样不得认领。
    await db_session.delete(winner_project)
    await db_session.flush()
    db_session.add(winner_version)
    await db_session.flush()

    legacy = await db_session.get(Task, "legacy-conflict")
    assert legacy is not None
    claimed = await _claim_snapshot_columns(
        db_session,
        legacy,
        run_id="run-1",
        node_id="node-a",
        attempt=1,
        project_id="project-1",
        tool_version_id="version-1",
    )
    assert claimed is None


@pytest.mark.asyncio
async def test_exact_lookup_returns_task_when_all_five_dimensions_match(
    db_session: AsyncSession,
) -> None:
    """五元组完全一致时精确查询正常认领（负向用例的对照组）。"""
    user = User(id="user-1", email="u@example.com", password_hash="hash")
    task = _task(
        task_id="task-match",
        status=TaskStatus.RUNNING.value,
        project_id="project-1",
        tool_version_id="version-1",
    )
    db_session.add_all([user, task])
    await db_session.flush()

    found = await find_existing_workflow_node_task(
        db_session,
        run_id="run-1",
        node_id="node-a",
        attempt=1,
        project_id="project-1",
        tool_version_id="version-1",
    )

    assert found is not None
    assert found.id == task.id


@pytest.mark.asyncio
async def test_exact_lookup_raises_conflict_on_project_mismatch(
    db_session: AsyncSession,
) -> None:
    """三元组被占、project 失配：必须抛受控冲突，不能 return None（Q-08 返修 P1）。

    返回 None 会让调度器继续新建任务 → 撞全量唯一索引 → IntegrityError →
    回查仍失配 → 裸 raise，节点每轮 reconcile 都冒 500。这里断言异常携带
    占位任务与失配维度，调度器才能把节点标记失败。
    """
    user = User(id="user-1", email="u@example.com", password_hash="hash")
    occupant = _task(
        task_id="occupied-project",
        status=TaskStatus.PENDING.value,
        project_id="project-2",
        tool_version_id="version-1",
    )
    db_session.add_all([user, occupant])
    await db_session.flush()

    with pytest.raises(WorkflowTaskAttributionConflict) as excinfo:
        await find_existing_workflow_node_task(
            db_session,
            run_id="run-1",
            node_id="node-a",
            attempt=1,
            project_id="project-1",
            tool_version_id="version-1",
        )

    conflict = excinfo.value
    assert conflict.occupied_task_id == occupant.id
    assert conflict.mismatched_dimensions == (MISMATCH_PROJECT,)
    assert conflict.code == 409
    assert conflict.detail["reason"] == "workflow_task_attribution_conflict"
    assert conflict.detail["occupied_task_id"] == occupant.id


@pytest.mark.asyncio
async def test_exact_lookup_raises_conflict_on_tool_version_mismatch(
    db_session: AsyncSession,
) -> None:
    user = User(id="user-1", email="u@example.com", password_hash="hash")
    occupant = _task(
        task_id="occupied-version",
        status=TaskStatus.RUNNING.value,
        project_id="project-1",
        tool_version_id="version-2",
    )
    db_session.add_all([user, occupant])
    await db_session.flush()

    with pytest.raises(WorkflowTaskAttributionConflict) as excinfo:
        await find_existing_workflow_node_task(
            db_session,
            run_id="run-1",
            node_id="node-a",
            attempt=1,
            project_id="project-1",
            tool_version_id="version-1",
        )

    assert excinfo.value.occupied_task_id == occupant.id
    assert excinfo.value.mismatched_dimensions == (MISMATCH_TOOL_VERSION,)


@pytest.mark.asyncio
async def test_occupying_lookup_sees_terminal_rows(
    db_session: AsyncSession,
) -> None:
    """唯一索引不区分状态：精确查询看不到的终态占位行，占用查询必须能看到。

    建任务撞唯一键后若只按 ACTIVE 回查，会误以为「没人占用」而裸抛
    IntegrityError；这条路径是受控冲突的兜底（Q-08 返修 P1）。
    """
    user = User(id="user-1", email="u@example.com", password_hash="hash")
    terminal = _task(
        task_id="terminal-occupant",
        status=TaskStatus.FAILURE.value,
        project_id="project-2",
    )
    db_session.add_all([user, terminal])
    await db_session.flush()

    assert (
        await find_existing_workflow_node_task(
            db_session,
            run_id="run-1",
            node_id="node-a",
            attempt=1,
            project_id="project-1",
        )
    ) is None
    occupant = await find_task_occupying_workflow_node(
        db_session,
        run_id="run-1",
        node_id="node-a",
        attempt=1,
    )
    assert occupant is not None
    assert occupant.id == terminal.id
