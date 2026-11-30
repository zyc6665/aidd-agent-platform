"""Workflow node skip propagation helpers."""

from __future__ import annotations

from typing import Any

from app.common.time import utcnow_iso
from app.services.workflow_dependencies import workflow_downstream_dependencies
from app.services.workflow_validation import workflow_edges


_NON_SKIPPABLE_STATUSES = {"success", "failure", "skipped", "blocked", "waiting_task", "running"}
_FAILED_STATUSES = {"failure", "blocked"}


def mark_unreachable_nodes_skipped(
    node_states: dict[str, Any],
    node_id: str,
    reason: str,
    *,
    definition: dict[str, Any] | None = None,
    force: bool = True,
    visited: set[str] | None = None,
) -> None:
    """Mark a dead branch and descendants that have no remaining live upstream."""
    if visited is None:
        visited = set()
    if node_id in visited:
        return
    visited.add(node_id)

    state = dict(node_states.get(node_id) or {})
    if state.get("status") in _NON_SKIPPABLE_STATUSES:
        return
    if not force and definition is not None and not _all_upstream_nodes_skipped(
        node_states,
        definition=definition,
        node_id=node_id,
    ):
        return

    state.update({
        "status": "skipped",
        "skip_reason": reason,
        "finished_at": utcnow_iso(),
    })
    node_states[node_id] = state

    if definition is None:
        return
    for edge in workflow_edges(definition):
        if str(edge.get("source") or "") != node_id:
            continue
        target = str(edge.get("target") or "")
        if not target:
            continue
        mark_unreachable_nodes_skipped(
            node_states,
            target,
            reason,
            definition=definition,
            force=False,
            visited=visited,
        )


def skip_dependents_of_failed_nodes(
    node_states: dict[str, Any],
    *,
    definition: dict[str, Any],
) -> list[str]:
    """Skip every node that can never run because a dependency died.

    Failure propagation follows the same dependency graph as scheduling
    (including semantic/artifact inputs and condition branch edges).  A merge
    node with one failed upstream and one successful upstream used to stay
    ``pending`` forever, because the old rule only skipped a node when *all*
    of its upstreams had been skipped.

    A node is dead when any dependency is ``failure``/``blocked`` or was itself
    skipped because of an upstream failure.  Skipping is transitive and keeps
    the originating failure in ``skip_reason`` (``Upstream node <root>
    failed``), so retrying the root restores the whole recovered subtree.
    Branch-deactivation skips keep their own reason and do not propagate here:
    an inactive branch must not kill a merge node that another branch feeds.

    Returns the ids that became skipped in this call.
    """
    dependencies = workflow_downstream_dependencies(definition)
    skipped: list[str] = []
    changed = True
    while changed:
        changed = False
        for node_id in sorted(dependencies):
            state = dict(node_states.get(node_id) or {})
            if state.get("status") in _NON_SKIPPABLE_STATUSES:
                continue
            reason = _dead_dependency_reason(
                dependencies.get(node_id, set()),
                node_states=node_states,
            )
            if reason is None:
                continue
            state.update({
                "status": "skipped",
                "skip_reason": reason,
                "finished_at": utcnow_iso(),
            })
            node_states[node_id] = state
            skipped.append(node_id)
            changed = True
    return skipped


def _dead_dependency_reason(
    dependency_ids: set[str],
    *,
    node_states: dict[str, Any],
) -> str | None:
    for dependency_id in sorted(dependency_ids):
        dependency_state = node_states.get(dependency_id) or {}
        status = dependency_state.get("status")
        if status in _FAILED_STATUSES:
            return f"Upstream node {dependency_id} failed"
        if status == "skipped":
            skip_reason = dependency_state.get("skip_reason")
            if isinstance(skip_reason, str) and skip_reason.startswith("Upstream node "):
                # Reuse the originating failure so a retry of the failing root
                # matches every node it killed, not only its direct dependents.
                return skip_reason
    return None


def _all_upstream_nodes_skipped(
    node_states: dict[str, Any],
    *,
    definition: dict[str, Any],
    node_id: str,
) -> bool:
    upstream_ids = [
        str(edge.get("source") or "")
        for edge in workflow_edges(definition)
        if str(edge.get("target") or "") == node_id
    ]
    return bool(upstream_ids) and all(
        (node_states.get(upstream_id) or {}).get("status") == "skipped"
        for upstream_id in upstream_ids
    )
