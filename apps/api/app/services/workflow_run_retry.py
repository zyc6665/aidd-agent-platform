"""Workflow run retry state helpers."""

from __future__ import annotations

from app.common.exceptions import NotFoundException, ValidationException
from app.models.workflows import WorkflowRun
from app.services.workflow_dependencies import workflow_downstream_dependencies
from app.services.workflow_node_states import initial_node_states
from app.services.workflow_validation import (
    is_condition_node,
    is_loop_node,
    is_map_node,
    nodes_by_id,
    workflow_edges,
)

# Sub-tasks still occupying capacity when a composite node is retried.
_LIVE_SUB_TASK_STATUSES = frozenset({"pending", "waiting_task", "running"})


def prepare_workflow_node_retry(run: WorkflowRun, *, node_id: str) -> None:
    if run.status == "canceled":
        raise ValidationException("Cannot retry a canceled workflow run")

    definition = dict(run.definition or {})
    indexed_nodes = nodes_by_id(definition)
    if node_id not in indexed_nodes:
        raise NotFoundException("Workflow node not found")

    node_states = dict(run.node_states or {})
    current_state = dict(node_states.get(node_id) or {})
    if current_state.get("status") != "failure":
        raise ValidationException("Only failed workflow nodes can be retried")

    initial_states = initial_node_states(definition, list(run.execution_order or []))
    retry_state = dict(initial_states.get(node_id) or {"status": "pending"})
    # A retry is a new (run, node, attempt) key.  Without the increment the
    # scheduler's idempotency lookup finds the failed attempt's row (or the
    # database unique index rejects the new one), so the node never actually
    # runs again.
    retry_state["workflow_node_attempt"] = _next_attempt(current_state)
    # Runs created before version snapshots were written into the definition
    # still carry the version on the first attempt's node state.  Resetting to
    # the initial state must not drop it, or the retry would silently resolve
    # the tool's live version instead of the one the run was planned with.
    for key in ("tool_id", "tool_slug", "tool_version_id", "tool_version"):
        value = current_state.get(key)
        if value:
            retry_state[key] = value
    # A composite node may have sub-tasks from the previous attempt that are
    # still queued or running.  The new attempt has fresh idempotency keys, so
    # forgetting them would dispatch every item again while the old tasks keep
    # running.  Keep only live entries; terminal ones rerun as usual.
    _keep_live_sub_tasks(
        node=indexed_nodes[node_id],
        current_state=current_state,
        retry_state=retry_state,
    )
    node_states[node_id] = retry_state

    # Descendants skipped only because this node failed can run again once the
    # retry succeeds.  Nodes that are unreachable for another permanent reason
    # must stay skipped: a node behind a condition branch that already selected
    # the other side would otherwise be restored to ``pending`` forever
    # (scheduling rejects its inactive branch edge and nothing ever skips it
    # again).  The same applies to descendants that depend on such a node.
    retry_reason = f"Upstream node {node_id} failed"
    candidates = [
        descendant_id
        for descendant_id in _downstream_node_ids(definition, node_id)
        if (node_states.get(descendant_id) or {}).get("status") == "skipped"
        and (node_states.get(descendant_id) or {}).get("skip_reason") == retry_reason
    ]
    # Skips rooted in an upstream failure carry ``Upstream node <id> failed``
    # and become restorable when that node is retried; only skips with another
    # reason (an inactive condition branch, for example) are permanent.
    permanently_skipped = {
        candidate_id
        for candidate_id, state in node_states.items()
        if (state or {}).get("status") == "skipped"
        and not str((state or {}).get("skip_reason") or "").startswith(
            "Upstream node "
        )
    }
    blocked = {
        candidate_id
        for candidate_id in candidates
        if _inactive_branch_reason(definition, node_states, candidate_id) is not None
    }
    # Use the union that also contains condition branch edges.  A node behind a
    # skipped condition node's branch edge is unreachable even when that edge
    # is not a data dependency (``gate --true-> nested``); a data-only map
    # would restore ``nested`` to a ``pending`` state nothing can schedule.
    dependencies = workflow_downstream_dependencies(definition)
    changed = True
    while changed:
        changed = False
        for candidate_id in candidates:
            if candidate_id in blocked:
                continue
            if any(
                dependency_id in blocked or dependency_id in permanently_skipped
                for dependency_id in dependencies.get(candidate_id, set())
            ):
                blocked.add(candidate_id)
                changed = True

    for descendant_id in candidates:
        descendant_state = dict(node_states.get(descendant_id) or {})
        if descendant_id in blocked:
            inactive_reason = _inactive_branch_reason(
                definition, node_states, descendant_id
            )
            if inactive_reason is not None:
                descendant_state.update({"skip_reason": inactive_reason})
                node_states[descendant_id] = descendant_state
            continue
        node_states[descendant_id] = dict(
            initial_states.get(descendant_id) or {"status": "pending"}
        )

    artifact_lineage = dict(run.artifact_lineage or {})
    artifact_lineage.pop(node_id, None)

    run.status = "pending"
    run.error_message = None
    run.finished_at = None
    run.node_states = node_states
    run.artifact_lineage = artifact_lineage


def _keep_live_sub_tasks(
    *, node: dict, current_state: dict, retry_state: dict
) -> None:
    """Carry in-flight composite sub-tasks into the retry state.

    Map items and loop bodies are dispatched under the node's attempt key.
    When only one child failed, its siblings may still be running.  Preserving
    their ``task_id`` lets ``reconcile_*`` keep tracking them; otherwise the
    retry submits duplicates that race the original tasks.
    """
    if is_map_node(node):
        live = _live_sub_states(current_state.get("sub_tasks"))
        if not live:
            return
        retry_state["sub_tasks"] = live
        # Keep the same item expansion so live task ids stay aligned with the
        # items the retry will plan for the failed ones.
        for key in ("map_items", "map_total"):
            if key in current_state:
                retry_state[key] = current_state[key]
        return
    if is_loop_node(node):
        live = _live_sub_states(current_state.get("loop_body_states"))
        if not live:
            return
        retry_state["loop_body_states"] = live
        # Live bodies belong to a specific iteration: rerunning the failed
        # bodies must not reset the loop to iteration 1 under them.
        for key in ("loop_iteration", "loop_max_iterations", "loop_history"):
            if key in current_state:
                retry_state[key] = current_state[key]


def _live_sub_states(raw: object) -> dict[str, dict]:
    entries = raw if isinstance(raw, dict) else {}
    return {
        str(key): dict(value)
        for key, value in entries.items()
        if isinstance(value, dict)
        and value.get("status") in _LIVE_SUB_TASK_STATUSES
    }


def _next_attempt(current_state: dict) -> int:
    try:
        return max(1, int(current_state.get("workflow_node_attempt") or 1)) + 1
    except (TypeError, ValueError):
        return 2


def _inactive_branch_reason(
    definition: dict, node_states: dict, node_id: str
) -> str | None:
    """Return the branch skip reason when ``node_id`` is behind a dead branch.

    A condition node that already succeeded keeps ``active_branch`` in its
    state.  Every target of the other branch is permanently unreachable, even
    when an unrelated upstream failure previously wrote a retryable skip reason
    onto it.
    """
    indexed_nodes = nodes_by_id(definition)
    for edge in workflow_edges(definition):
        if str(edge.get("target") or "") != node_id:
            continue
        branch = edge.get("branch")
        source_id = str(edge.get("source") or "")
        if not branch or not is_condition_node(indexed_nodes.get(source_id)):
            continue
        source_state = node_states.get(source_id) or {}
        if source_state.get("status") != "success":
            continue
        active_branch = source_state.get("active_branch")
        if active_branch and branch != active_branch:
            return f"Branch '{branch}' not active"
    return None


def _downstream_node_ids(definition: dict, node_id: str) -> list[str]:
    """Return every node that depends on ``node_id``, directly or transitively.

    Uses the same dependency graph as scheduling and failure propagation
    (including semantic/artifact inputs and condition branch edges): a target
    connected only by a branch edge must be restored by a retry too.
    """
    dependencies = workflow_downstream_dependencies(definition)
    downstream: list[str] = []
    seen = {node_id}
    changed = True
    while changed:
        changed = False
        for candidate_id, dependency_ids in sorted(dependencies.items()):
            if candidate_id in seen or not (dependency_ids & seen):
                continue
            seen.add(candidate_id)
            downstream.append(candidate_id)
            changed = True
    return downstream
