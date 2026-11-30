"""Workflow dependency readiness helpers."""

from __future__ import annotations

from typing import Any

from app.services.workflow_validation import (
    is_condition_node,
    is_input_node,
    is_tool_node,
    nodes_by_id,
    workflow_dependency_map,
    workflow_edges,
)


def dependency_tool_node_ids(definition: dict[str, Any], node_id: str) -> set[str]:
    indexed_nodes = nodes_by_id(definition)
    dependencies = workflow_dependency_map(definition)
    return {
        source
        for source in dependencies.get(node_id, set())
        if is_tool_node(indexed_nodes.get(source))
    }


def workflow_downstream_dependencies(
    definition: dict[str, Any],
) -> dict[str, set[str]]:
    """Return every dependency that can feed a node's inputs or outputs.

    The schedule decision uses :func:`workflow_dependency_map` (condition
    branch edges are decided dynamically), but failure propagation and retry
    must also cover nodes connected only by such an edge: a failed condition
    node makes its branch targets unreachable too.  Keeping this union in one
    helper is what lets scheduling, skip propagation, and retry agree on the
    same graph.
    """
    dependencies = workflow_dependency_map(definition)
    node_ids = set(dependencies)
    for edge in workflow_edges(definition):
        source = str(edge.get("source") or "")
        target = str(edge.get("target") or "")
        if source in node_ids and target in node_ids:
            dependencies[target].add(source)
    return dependencies


def dependencies_satisfied(
    *,
    definition: dict[str, Any],
    node_states: dict[str, Any],
    node_id: str,
) -> bool:
    indexed_nodes = nodes_by_id(definition)

    # Every dependency must have completed successfully, not only tool nodes.
    # A plain tool node behind a map/loop/condition dependency used to be
    # considered ready while that dependency was still running, so it could be
    # submitted with inputs that did not exist yet.
    for dependency_id in workflow_dependency_map(definition).get(node_id, set()):
        if is_input_node(indexed_nodes.get(dependency_id)):
            # Virtual input nodes are satisfied by the run's validated inputs.
            continue
        if (node_states.get(dependency_id) or {}).get("status") != "success":
            return False

    for edge in workflow_edges(definition):
        source = str(edge.get("source") or "")
        target = str(edge.get("target") or "")
        if target != node_id:
            continue
        branch = edge.get("branch")
        if not branch or not is_condition_node(indexed_nodes.get(source)):
            continue
        source_state = node_states.get(source) or {}
        if source_state.get("status") != "success":
            return False
        active_branch = source_state.get("active_branch")
        if active_branch and branch != active_branch:
            return False

    return True
