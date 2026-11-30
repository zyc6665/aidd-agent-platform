"""Execution-hardening: blocked node termination and workflow run timeout."""

from __future__ import annotations

import sys
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

PROJECT_ROOT = Path(__file__).resolve().parents[1]
BACKEND_ROOT = PROJECT_ROOT / "backend"
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

import app.models  # noqa: F401,E402  (register every table on Base.metadata)
import app.services.workflow_reconciliation as workflow_reconciliation_module  # noqa: E402
from app.common.time import utcnow  # noqa: E402
from app.database.base import Base  # noqa: E402
from app.models.tasks import Task, TaskStatus  # noqa: E402
from app.models.users import User  # noqa: E402
from app.models.workflows import WorkflowRun  # noqa: E402
from app.services.workflow_cancellation import mark_workflow_run_canceled  # noqa: E402
from app.services.workflow_loop_scheduler import reconcile_loop_body  # noqa: E402
from app.services.workflow_reconciliation import (  # noqa: E402
    reconcile_waiting_workflow_runs,
)
from app.services.workflow_run_retry import (  # noqa: E402
    prepare_workflow_node_retry,
)
from app.services.workflow_scheduler import start_ready_workflow_nodes  # noqa: E402
from app.services.workflow_skip import mark_unreachable_nodes_skipped  # noqa: E402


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


async def _create_run(
    db: AsyncSession,
    *,
    node_states: dict,
    execution_order: list[str],
    status: str = "waiting_task",
    created_at=None,
    nodes: list[dict] | None = None,
) -> tuple[User, WorkflowRun]:
    owner = User(email="exec-hardening@example.com", password_hash="x")
    db.add(owner)
    await db.flush()
    run = WorkflowRun(
        owner_id=owner.id,
        workflow_definition_id="wf-exec-hardening",
        name="exec-hardening run",
        status=status,
        definition={
            "nodes": (
                nodes
                if nodes is not None
                else [{"id": nid} for nid in execution_order]
            ),
            "edges": [],
        },
        execution_order=execution_order,
        node_states=node_states,
    )
    if created_at is not None:
        run.created_at = created_at
    db.add(run)
    await db.commit()
    return owner, run


async def _noop_schedule(**kwargs):  # pragma: no cover - must never be called
    raise AssertionError("schedule_task_fn should not be called for terminal nodes")


@pytest.mark.asyncio
async def test_blocked_node_converges_run_to_failure(db_session: AsyncSession) -> None:
    owner, run = await _create_run(
        db_session,
        node_states={
            "prepare": {"status": "blocked", "blocked_reason": "missing prepared PDB"},
            "done": {"status": "success"},
        },
        execution_order=["prepare", "done"],
    )

    scheduled = await start_ready_workflow_nodes(
        db_session,
        current_user=owner,
        run=run,
        schedule_task_fn=_noop_schedule,
    )

    assert scheduled == 0
    assert run.status == "failure"
    assert run.finished_at is not None
    assert "prepare" in (run.error_message or "")


@pytest.mark.asyncio
async def test_run_without_blocked_converges_to_success(db_session: AsyncSession) -> None:
    owner, run = await _create_run(
        db_session,
        node_states={
            "a": {"status": "success"},
            "b": {"status": "skipped"},
        },
        execution_order=["a", "b"],
    )

    await start_ready_workflow_nodes(
        db_session,
        current_user=owner,
        run=run,
        schedule_task_fn=_noop_schedule,
    )

    assert run.status == "success"
    assert run.error_message is None


@pytest.mark.asyncio
async def test_reconcile_marks_timed_out_run_as_failure(
    db_session: AsyncSession,
) -> None:
    # Default threshold is 12h; make the run 13h old.
    _, run = await _create_run(
        db_session,
        node_states={"a": {"status": "running"}},
        execution_order=["a"],
        created_at=utcnow() - timedelta(hours=13),
    )

    processed = await reconcile_waiting_workflow_runs(
        db_session,
        batch_size=10,
        schedule_task_fn=_noop_schedule,
    )

    assert processed == 1
    assert run.status == "failure"
    assert run.finished_at is not None
    assert "timed out" in (run.error_message or "")
    assert "43200" in (run.error_message or "")


@pytest.mark.asyncio
async def test_reconcile_leaves_fresh_run_untouched(db_session: AsyncSession) -> None:
    _, run = await _create_run(
        db_session,
        node_states={"a": {"status": "running"}},
        execution_order=["a"],
        created_at=utcnow() - timedelta(hours=1),
    )

    processed = await reconcile_waiting_workflow_runs(
        db_session,
        batch_size=10,
        schedule_task_fn=_noop_schedule,
    )

    assert processed == 1
    assert run.status == "waiting_task"
    assert run.error_message is None
    assert run.finished_at is None


@pytest.mark.asyncio
async def test_invalid_node_fails_without_aborting_other_nodes(
    db_session: AsyncSession,
) -> None:
    owner, run = await _create_run(
        db_session,
        node_states={"broken": {"status": "pending"}, "branch": {"status": "pending"}},
        execution_order=["broken", "branch"],
        nodes=[
            {"id": "broken", "kind": "tool", "tool_slug": "missing-tool"},
            {
                "id": "branch",
                "kind": "condition",
                "expression": {"op": "==", "left": "a", "right": "a"},
            },
        ],
    )

    scheduled = await start_ready_workflow_nodes(
        db_session,
        current_user=owner,
        run=run,
        schedule_task_fn=_noop_schedule,
    )

    assert scheduled == 1
    assert run.node_states["broken"]["status"] == "failure"
    assert "not configured" in run.node_states["broken"]["error_message"]
    assert run.node_states["broken"]["finished_at"] is not None
    assert run.node_states["branch"]["status"] == "success"
    assert run.status == "waiting_task"
    # Another branch is still making progress; the run may not be closed while
    # that work is in flight.
    assert run.finished_at is None


@pytest.mark.asyncio
async def test_failed_branch_does_not_close_run_with_task_in_flight(
    db_session: AsyncSession,
) -> None:
    owner, run = await _create_run(
        db_session,
        node_states={
            "broken": {"status": "pending"},
            "slow": {"status": "waiting_task", "task_id": "task-1"},
        },
        execution_order=["broken", "slow"],
        nodes=[
            {"id": "broken", "kind": "tool", "tool_slug": "missing-tool"},
            {"id": "slow", "kind": "tool", "tool_slug": "slow-tool"},
        ],
    )

    scheduled = await start_ready_workflow_nodes(
        db_session,
        current_user=owner,
        run=run,
        schedule_task_fn=_noop_schedule,
    )

    # The broken branch fails, but the sibling task is still running: closing
    # the run now would strand that task's result.
    assert scheduled == 0
    assert run.node_states["broken"]["status"] == "failure"
    assert run.node_states["slow"]["status"] == "waiting_task"
    assert run.status == "waiting_task"
    assert run.finished_at is None
    assert run.error_message is None


@pytest.mark.asyncio
async def test_active_pass_clears_stale_terminal_error(
    db_session: AsyncSession,
) -> None:
    owner, run = await _create_run(
        db_session,
        status="failure",
        node_states={
            "broken": {"status": "failure", "error_message": "boom"},
            "branch": {"status": "pending"},
        },
        execution_order=["broken", "branch"],
        nodes=[
            {"id": "broken", "kind": "tool", "tool_slug": "missing-tool"},
            {
                "id": "branch",
                "kind": "condition",
                "expression": {"op": "==", "left": "a", "right": "a"},
            },
        ],
    )
    run.error_message = "boom"
    run.finished_at = utcnow()
    await db_session.commit()

    scheduled = await start_ready_workflow_nodes(
        db_session,
        current_user=owner,
        run=run,
        schedule_task_fn=_noop_schedule,
    )

    # A later branch made progress, so the run is active again; the previous
    # terminal error must not survive next to a cleared ``finished_at``.
    assert scheduled == 1
    assert run.node_states["branch"]["status"] == "success"
    assert run.status == "waiting_task"
    assert run.finished_at is None
    assert run.error_message is None


@pytest.mark.asyncio
async def test_retry_schedules_downstream_and_keeps_inactive_branch_skipped(
    db_session: AsyncSession,
) -> None:
    owner, run = await _create_run(
        db_session,
        status="failure",
        node_states={
            "prepare": {"status": "failure", "error_message": "prepare failed"},
            "branch": {"status": "success", "active_branch": "false"},
            "followup": {
                "status": "skipped",
                "skip_reason": "Upstream node prepare failed",
            },
            "optional": {
                "status": "skipped",
                "skip_reason": "Upstream node prepare failed",
            },
        },
        execution_order=["prepare", "branch", "followup", "optional"],
        nodes=[
            {"id": "prepare", "kind": "tool", "tool_slug": "missing-tool"},
            {
                "id": "branch",
                "kind": "condition",
                "expression": {"op": "==", "left": "a", "right": "a"},
            },
            {
                "id": "followup",
                "kind": "condition",
                "expression": {"op": "==", "left": "a", "right": "a"},
            },
            {"id": "optional", "kind": "tool", "tool_slug": "optional-tool"},
        ],
    )
    run.definition = {
        **run.definition,
        "edges": [
            {"source": "prepare", "target": "followup"},
            {"source": "prepare", "target": "optional"},
            {"source": "branch", "target": "optional", "branch": "true"},
        ],
    }
    await db_session.commit()

    prepare_workflow_node_retry(run, node_id="prepare")
    # The retry itself restores the ordinary downstream, but a node behind the
    # inactive branch must stay skipped instead of becoming unschedulable
    # ``pending``.
    assert run.node_states["followup"]["status"] == "pending"
    assert run.node_states["optional"]["status"] == "skipped"
    assert run.node_states["optional"]["skip_reason"] == "Branch 'true' not active"

    # Simulate the retried task finishing successfully, then sync the run.
    run.node_states = {
        **run.node_states,
        "prepare": {**run.node_states["prepare"], "status": "success"},
    }
    await db_session.commit()

    scheduled = await start_ready_workflow_nodes(
        db_session,
        current_user=owner,
        run=run,
        schedule_task_fn=_noop_schedule,
    )
    assert scheduled == 1
    assert run.node_states["followup"]["status"] == "success"
    assert run.node_states["optional"]["status"] == "skipped"

    await start_ready_workflow_nodes(
        db_session,
        current_user=owner,
        run=run,
        schedule_task_fn=_noop_schedule,
    )
    # Without keeping the inactive-branch node skipped, the run would wait
    # forever for a ``pending`` node that scheduling can never accept.
    assert run.status == "success"
    assert run.finished_at is not None


@pytest.mark.asyncio
async def test_invalid_node_converges_run_to_failure(db_session: AsyncSession) -> None:
    owner, run = await _create_run(
        db_session,
        node_states={"broken": {"status": "pending"}},
        execution_order=["broken"],
        nodes=[{"id": "broken", "kind": "tool", "tool_slug": "missing-tool"}],
    )

    scheduled = await start_ready_workflow_nodes(
        db_session,
        current_user=owner,
        run=run,
        schedule_task_fn=_noop_schedule,
    )

    assert scheduled == 0
    assert run.status == "failure"
    assert run.finished_at is not None
    assert "not configured" in (run.error_message or "")


@pytest.mark.asyncio
async def test_failed_node_skips_downstream_and_converges_run(
    db_session: AsyncSession,
) -> None:
    owner, run = await _create_run(
        db_session,
        node_states={"broken": {"status": "pending"}, "after": {"status": "pending"}},
        execution_order=["broken", "after"],
        nodes=[
            {"id": "broken", "kind": "tool", "tool_slug": "missing-tool"},
            {"id": "after", "kind": "tool", "tool_slug": "never-runs"},
        ],
    )
    run.definition = {
        **run.definition,
        "edges": [{"source": "broken", "target": "after"}],
    }

    scheduled = await start_ready_workflow_nodes(
        db_session,
        current_user=owner,
        run=run,
        schedule_task_fn=_noop_schedule,
    )

    assert scheduled == 0
    assert run.node_states["broken"]["status"] == "failure"
    # A node whose only upstream failed can never run; it must be recorded as
    # skipped so the run can converge instead of waiting for the 12h timeout.
    assert run.node_states["after"]["status"] == "skipped"
    assert "broken" in run.node_states["after"]["skip_reason"]
    assert run.status == "failure"
    assert run.finished_at is not None


@pytest.mark.asyncio
async def test_reconcile_continues_after_one_run_raises(
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, broken = await _create_run(
        db_session,
        node_states={"a": {"status": "running"}},
        execution_order=["a"],
        created_at=utcnow() - timedelta(minutes=2),
    )
    _, healthy = await _create_run(
        db_session,
        node_states={"a": {"status": "running"}},
        execution_order=["a"],
        created_at=utcnow() - timedelta(minutes=1),
    )
    broken_id = str(broken.id)
    healthy_id = str(healthy.id)
    visited: list[str] = []

    async def fake_sync(db, *, current_user, run_id, schedule_task_fn):
        visited.append(str(run_id))
        if str(run_id) == broken_id:
            # Mimic a downstream failure that rolled the session back before
            # raising: the run object is expired and reading attributes would
            # raise MissingGreenlet in the async session.
            await db.rollback()
            raise RuntimeError("invalid node contract")

    monkeypatch.setattr(workflow_reconciliation_module, "sync_workflow_run", fake_sync)

    processed = await reconcile_waiting_workflow_runs(
        db_session,
        batch_size=10,
        schedule_task_fn=_noop_schedule,
    )

    assert processed == 2
    assert visited == [broken_id, healthy_id]


def test_cancel_leaves_blocked_node_untouched() -> None:
    run = SimpleNamespace(
        status="waiting_task",
        node_states={
            "blocked_node": {"status": "blocked", "blocked_reason": "no input"},
            "running_node": {"status": "running", "task_id": "task-running"},
        },
        finished_at=None,
        error_message=None,
    )

    task_ids = mark_workflow_run_canceled(run, finished_at="2026-10-29T00:00:00")

    assert task_ids == ["task-running"]
    assert run.status == "canceled"
    assert run.node_states["blocked_node"]["status"] == "blocked"
    assert run.node_states["running_node"]["status"] == "canceled"


def test_skip_propagation_does_not_override_blocked_node() -> None:
    node_states = {"blocked_node": {"status": "blocked", "blocked_reason": "no input"}}

    mark_unreachable_nodes_skipped(node_states, "blocked_node", "unreachable branch")

    assert node_states["blocked_node"]["status"] == "blocked"


@pytest.mark.asyncio
async def test_loop_failure_waits_for_live_body_before_converging(
    db_session: AsyncSession,
) -> None:
    _, run = await _create_run(
        db_session,
        node_states={"loop": {"status": "waiting_task"}},
        execution_order=["loop"],
        nodes=[
            {
                "id": "loop",
                "kind": "loop",
                "body": [
                    {"id": "a", "tool_slug": "a"},
                    {"id": "b", "tool_slug": "b"},
                ],
            }
        ],
    )
    db_session.add_all(
        [
            Task(
                id="task-a",
                tool_id="tool-1",
                tool_version_id="version-1",
                status=TaskStatus.FAILURE.value,
                error_message="body a failed",
            ),
            Task(
                id="task-b",
                tool_id="tool-1",
                tool_version_id="version-1",
                status=TaskStatus.RUNNING.value,
            ),
        ]
    )
    await db_session.commit()

    state = {
        "status": "waiting_task",
        "loop_iteration": 1,
        "loop_body_states": {
            "a": {"task_id": "task-a", "status": "waiting_task"},
            "b": {"task_id": "task-b", "status": "waiting_task"},
        },
    }
    node_states = {"loop": state}
    node = run.definition["nodes"][0]

    changed = await reconcile_loop_body(
        db_session,
        node_id="loop",
        node=node,
        state=state,
        node_states=node_states,
        run=run,
    )

    # ``a`` already failed, but ``b`` is still running: closing the loop now
    # would let the run converge, and a retry could dispatch ``b`` a second
    # time while the original task is still alive.
    assert changed is False
    assert node_states["loop"]["status"] == "waiting_task"

    task_b = await db_session.get(Task, "task-b")
    task_b.status = TaskStatus.SUCCESS.value
    await db_session.commit()

    changed = await reconcile_loop_body(
        db_session,
        node_id="loop",
        node=node,
        state=node_states["loop"],
        node_states=node_states,
        run=run,
    )

    assert changed is True
    assert node_states["loop"]["status"] == "failure"


@pytest.mark.asyncio
async def test_loop_body_without_task_converges_to_failure(
    db_session: AsyncSession,
) -> None:
    _, run = await _create_run(
        db_session,
        node_states={"loop": {"status": "waiting_task"}},
        execution_order=["loop"],
        nodes=[
            {
                "id": "loop",
                "kind": "loop",
                "body": [{"id": "a", "tool_slug": "a"}],
            }
        ],
    )

    state = {
        "status": "waiting_task",
        "loop_body_states": {"a": {"status": "pending"}},
    }
    node_states = {"loop": state}

    changed = await reconcile_loop_body(
        db_session,
        node_id="loop",
        node=run.definition["nodes"][0],
        state=state,
        node_states=node_states,
        run=run,
    )

    # The scheduler only enters a loop while pending, so a body without a task
    # can never be dispatched; waiting for it would stall until the 12h timeout.
    assert changed is True
    assert node_states["loop"]["status"] == "failure"
    body_state = node_states["loop"]["loop_body_states"]["a"]
    assert body_state["status"] == "failure"
    assert body_state["error_message"] == "Loop body task was not scheduled"
