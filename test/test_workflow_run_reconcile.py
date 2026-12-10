"""Workflow run reconciliation tests for composite nodes."""

from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[1]
BACKEND_ROOT = PROJECT_ROOT / "apps" / "api"
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

import app.services.workflow_runs as workflow_runs_module  # noqa: E402
from app.services.workflow_runs import sync_workflow_run  # noqa: E402


def _fake_loader(run):
    async def fake_load_run(db, *, run_id, current_user):
        return run

    return fake_load_run


@pytest.mark.asyncio
async def test_sync_workflow_run_keeps_running_map_parent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    definition = {
        "nodes": [{"id": "map", "kind": "map", "over": "upstream.items"}],
        "edges": [],
    }
    run = SimpleNamespace(
        id="run-1",
        status="running",
        definition=definition,
        execution_order=["map"],
        node_states={
            "map": {
                "status": "waiting_task",
                "sub_tasks": {"map[0]": {"status": "running", "task_id": "task-1"}},
            }
        },
        artifact_lineage={},
    )

    async def fake_reconcile_map(db, *, node_id, state, node_states, run):
        node_states[node_id]["status"] = "waiting_task"

    async def fail_load_finished(*args, **kwargs):
        raise AssertionError(
            "a composite node must not fall through to the single-task loader"
        )

    async def fake_start_ready(db, *, current_user, run, schedule_task_fn):
        return 0

    monkeypatch.setattr(workflow_runs_module, "load_run_for_user", _fake_loader(run))
    monkeypatch.setattr(
        workflow_runs_module, "reconcile_map_sub_tasks", fake_reconcile_map
    )
    monkeypatch.setattr(
        workflow_runs_module, "load_finished_workflow_node_task", fail_load_finished
    )
    monkeypatch.setattr(
        workflow_runs_module, "start_ready_workflow_nodes", fake_start_ready
    )

    synced = await sync_workflow_run(
        None,
        current_user=SimpleNamespace(id="user-1"),
        run_id="run-1",
        schedule_task_fn=None,
    )

    assert synced is run
    assert run.node_states["map"]["status"] == "waiting_task"


@pytest.mark.asyncio
async def test_sync_workflow_run_keeps_running_loop_parent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    definition = {
        "nodes": [
            {
                "id": "loop",
                "kind": "loop",
                "body": [{"id": "body", "tool_slug": "tool"}],
            }
        ],
        "edges": [],
    }
    run = SimpleNamespace(
        id="run-1",
        status="running",
        definition=definition,
        execution_order=["loop"],
        node_states={
            "loop": {
                "status": "waiting_task",
                "loop_body_states": {
                    "body": {"status": "running", "task_id": "task-1"}
                },
            }
        },
        artifact_lineage={},
    )

    async def fake_reconcile_loop(db, *, node_id, node, state, node_states, run):
        node_states[node_id]["status"] = "waiting_task"

    async def fail_load_finished(*args, **kwargs):
        raise AssertionError(
            "a composite node must not fall through to the single-task loader"
        )

    async def fake_start_ready(db, *, current_user, run, schedule_task_fn):
        return 0

    monkeypatch.setattr(workflow_runs_module, "load_run_for_user", _fake_loader(run))
    monkeypatch.setattr(
        workflow_runs_module, "reconcile_loop_body", fake_reconcile_loop
    )
    monkeypatch.setattr(
        workflow_runs_module, "load_finished_workflow_node_task", fail_load_finished
    )
    monkeypatch.setattr(
        workflow_runs_module, "start_ready_workflow_nodes", fake_start_ready
    )

    synced = await sync_workflow_run(
        None,
        current_user=SimpleNamespace(id="user-1"),
        run_id="run-1",
        schedule_task_fn=None,
    )

    assert synced is run
    assert run.node_states["loop"]["status"] == "waiting_task"
