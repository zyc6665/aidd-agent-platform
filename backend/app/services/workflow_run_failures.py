"""Workflow run failure state helpers."""

from __future__ import annotations

from typing import Any

from app.common.time import utcnow_iso
from app.models.workflows import WorkflowRun


def mark_workflow_node_failed(
    run: WorkflowRun,
    *,
    node_states: dict[str, Any],
    node_id: str,
    state: dict[str, Any],
    error_message: str,
    missing_outputs: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Mark one node failed without forcing the whole run terminal.

    The run may still have tasks in flight on independent branches; ending it
    here would stop reconciliation while those tasks keep running, and their
    outputs would never be applied.  Run-level convergence happens in
    ``start_ready_workflow_nodes`` once every node is terminal (unreachable
    descendants are marked skipped there).
    """
    state["status"] = "failure"
    state["error_message"] = error_message
    if missing_outputs is not None:
        state["missing_outputs"] = missing_outputs
    state["finished_at"] = utcnow_iso()
    node_states[node_id] = state
    return state
