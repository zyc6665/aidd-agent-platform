"""Workflow run retry state helper tests."""

from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace

PROJECT_ROOT = Path(__file__).resolve().parents[1]
BACKEND_ROOT = PROJECT_ROOT / "backend"
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from app.services.workflow_run_retry import prepare_workflow_node_retry  # noqa: E402


def test_prepare_workflow_node_retry_resets_failed_node_and_lineage():
    definition = {
        "nodes": [
            {"id": "prepare", "kind": "tool", "tool_slug": "protein-prep", "params": {"ph": 7.4}},
            {"id": "dock", "kind": "tool", "tool_slug": "docking"},
        ],
        "edges": [{"source": "prepare", "target": "dock"}],
    }
    run = SimpleNamespace(
        status="failure",
        error_message="temporary failure",
        finished_at="2026-09-14T00:00:00Z",
        definition=definition,
        execution_order=["prepare", "dock"],
        node_states={
            "prepare": {"status": "failure", "task_id": "old-task", "error_message": "temporary failure"},
            "dock": {"status": "pending"},
        },
        artifact_lineage={"prepare": {"protein_pdb": {"file_id": "old-file"}}},
    )

    prepare_workflow_node_retry(run, node_id="prepare")

    retried_state = run.node_states["prepare"]
    assert run.status == "pending"
    assert run.error_message is None
    assert run.finished_at is None
    assert retried_state == {
        "status": "pending",
        "workflow_node_attempt": 2,
        "tool_slug": "protein-prep",
        "tool_id": None,
        "tool_version_id": None,
        "tool_version": None,
        "semantic_inputs": {},
        "artifact_inputs": {},
        "artifact_input_slots": [],
        "artifact_outputs": [],
        "params": {"ph": 7.4},
    }
    assert run.node_states["dock"] == {"status": "pending"}
    assert run.artifact_lineage == {}


def test_prepare_workflow_node_retry_increments_attempt_from_previous_attempt():
    definition = {
        "nodes": [{"id": "dock", "kind": "tool", "tool_slug": "docking"}],
        "edges": [],
    }
    run = SimpleNamespace(
        status="failure",
        error_message="second failure",
        finished_at="2026-11-30T00:00:00Z",
        definition=definition,
        execution_order=["dock"],
        node_states={
            "dock": {
                "status": "failure",
                "workflow_node_attempt": 2,
                "task_id": "attempt-two-task",
            }
        },
        artifact_lineage={},
    )

    prepare_workflow_node_retry(run, node_id="dock")

    # The retry must get a fresh (run, node, attempt) key; reusing attempt 2
    # would collide with the failed task row and the node would never rerun.
    assert run.node_states["dock"]["workflow_node_attempt"] == 3
    assert "task_id" not in run.node_states["dock"]


def test_prepare_workflow_node_retry_restores_downstream_skipped_by_failure():
    definition = {
        "nodes": [
            {"id": "prepare", "kind": "tool", "tool_slug": "protein-prep"},
            {"id": "dock", "kind": "tool", "tool_slug": "docking"},
            {"id": "score", "kind": "tool", "tool_slug": "scoring"},
            {"id": "other_branch", "kind": "tool", "tool_slug": "other"},
        ],
        "edges": [
            {"source": "prepare", "target": "dock"},
            {"source": "dock", "target": "score"},
        ],
    }
    run = SimpleNamespace(
        status="failure",
        error_message="prepare failed",
        finished_at="2026-11-30T00:00:00Z",
        definition=definition,
        execution_order=["prepare", "dock", "score", "other_branch"],
        node_states={
            "prepare": {"status": "failure", "error_message": "prepare failed"},
            "dock": {
                "status": "skipped",
                "skip_reason": "Upstream node prepare failed",
            },
            "score": {
                "status": "skipped",
                "skip_reason": "Upstream node prepare failed",
            },
            "other_branch": {
                "status": "skipped",
                "skip_reason": "Condition branch not selected",
            },
        },
        artifact_lineage={},
    )

    prepare_workflow_node_retry(run, node_id="prepare")

    # Everything skipped solely because ``prepare`` failed can run again.
    assert run.node_states["dock"]["status"] == "pending"
    assert run.node_states["score"]["status"] == "pending"
    # A branch skipped by a condition stays unreachable after the retry.
    assert run.node_states["other_branch"] == {
        "status": "skipped",
        "skip_reason": "Condition branch not selected",
    }


def test_prepare_workflow_node_retry_keeps_inactive_branch_unreachable():
    definition = {
        "nodes": [
            {"id": "prepare", "kind": "tool", "tool_slug": "protein-prep"},
            {"id": "dock", "kind": "tool", "tool_slug": "docking"},
            {"id": "branch", "kind": "condition"},
            {"id": "optional", "kind": "tool", "tool_slug": "optional"},
        ],
        "edges": [
            {"source": "prepare", "target": "dock"},
            {"source": "prepare", "target": "optional"},
            {"source": "branch", "target": "optional", "branch": "true"},
        ],
    }
    run = SimpleNamespace(
        status="failure",
        error_message="prepare failed",
        finished_at="2026-11-30T00:00:00Z",
        definition=definition,
        execution_order=["prepare", "dock", "branch", "optional"],
        node_states={
            "prepare": {"status": "failure", "error_message": "prepare failed"},
            "dock": {
                "status": "skipped",
                "skip_reason": "Upstream node prepare failed",
            },
            # The condition already chose the other side, but ``optional`` had
            # been skipped earlier by the ``prepare`` failure, so the branch
            # skip pass left the retryable reason in place.
            "branch": {"status": "success", "active_branch": "false"},
            "optional": {
                "status": "skipped",
                "skip_reason": "Upstream node prepare failed",
            },
        },
        artifact_lineage={},
    )

    prepare_workflow_node_retry(run, node_id="prepare")

    # ``dock`` can run again, but ``optional`` is behind the inactive branch and
    # must not be restored to a ``pending`` state nothing can ever schedule.
    assert run.node_states["dock"]["status"] == "pending"
    assert run.node_states["optional"]["status"] == "skipped"
    assert run.node_states["optional"]["skip_reason"] == "Branch 'true' not active"


def test_prepare_workflow_node_retry_keeps_descendants_of_inactive_branch_skipped():
    definition = {
        "nodes": [
            {"id": "prepare", "kind": "tool", "tool_slug": "protein-prep"},
            {"id": "branch", "kind": "condition"},
            {"id": "optional", "kind": "tool", "tool_slug": "optional"},
            {"id": "tail", "kind": "tool", "tool_slug": "tail"},
        ],
        "edges": [
            {"source": "prepare", "target": "optional"},
            {"source": "branch", "target": "optional", "branch": "true"},
            {"source": "optional", "target": "tail"},
        ],
    }
    run = SimpleNamespace(
        status="failure",
        error_message="prepare failed",
        finished_at="2026-11-30T00:00:00Z",
        definition=definition,
        execution_order=["prepare", "branch", "optional", "tail"],
        node_states={
            "prepare": {"status": "failure", "error_message": "prepare failed"},
            "branch": {"status": "success", "active_branch": "false"},
            "optional": {
                "status": "skipped",
                "skip_reason": "Upstream node prepare failed",
            },
            "tail": {
                "status": "skipped",
                "skip_reason": "Upstream node prepare failed",
            },
        },
        artifact_lineage={},
    )

    prepare_workflow_node_retry(run, node_id="prepare")

    # Restoring ``tail`` would leave it waiting on an unreachable ``optional``.
    assert run.node_states["optional"]["skip_reason"] == "Branch 'true' not active"
    assert run.node_states["tail"]["status"] == "skipped"


def test_prepare_workflow_node_retry_preserves_pinned_tool_version():
    definition = {
        "nodes": [{"id": "md", "kind": "tool", "tool_slug": "gromacs-md"}],
        "edges": [],
    }
    snapshot = {"id": "version-pinned", "version": "1.0.0"}
    run = SimpleNamespace(
        status="failure",
        error_message="temporary failure",
        finished_at="2026-11-30T00:00:00Z",
        definition=definition,
        execution_order=["md"],
        node_states={
            "md": {
                "status": "failure",
                "task_id": "old-task",
                "tool_id": "tool-1",
                "tool_slug": "gromacs-md",
                "tool_version_id": "version-pinned",
                "tool_version": snapshot,
            }
        },
        artifact_lineage={},
    )

    prepare_workflow_node_retry(run, node_id="md")

    retried_state = run.node_states["md"]
    assert retried_state["status"] == "pending"
    assert retried_state["tool_id"] == "tool-1"
    assert retried_state["tool_slug"] == "gromacs-md"
    assert retried_state["tool_version_id"] == "version-pinned"
    assert retried_state["tool_version"] == snapshot
    # The previous attempt's task id must not leak into the retry.
    assert "task_id" not in retried_state
