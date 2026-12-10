"""Workflow skip propagation tests."""

from __future__ import annotations

import sys
from pathlib import Path


PROJECT_ROOT = Path(__file__).resolve().parents[1]
BACKEND_ROOT = PROJECT_ROOT / "apps" / "api"
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from app.services.workflow_skip import (  # noqa: E402
    mark_unreachable_nodes_skipped,
    skip_dependents_of_failed_nodes,
)


def test_mark_unreachable_nodes_skipped_cascades_through_dead_branch() -> None:
    definition = {
        "edges": [
            {"source": "inactive", "target": "child"},
            {"source": "child", "target": "grandchild"},
        ]
    }
    node_states = {
        "inactive": {"status": "pending"},
        "child": {"status": "pending"},
        "grandchild": {"status": "pending"},
    }

    mark_unreachable_nodes_skipped(
        node_states,
        "inactive",
        "Branch not active",
        definition=definition,
    )

    assert node_states["inactive"]["status"] == "skipped"
    assert node_states["child"]["status"] == "skipped"
    assert node_states["grandchild"]["status"] == "skipped"


def test_mark_unreachable_nodes_skipped_preserves_reachable_merge_node() -> None:
    definition = {
        "edges": [
            {"source": "inactive", "target": "merge"},
            {"source": "active", "target": "merge"},
            {"source": "merge", "target": "downstream"},
        ]
    }
    node_states = {
        "inactive": {"status": "pending"},
        "active": {"status": "pending"},
        "merge": {"status": "pending"},
        "downstream": {"status": "pending"},
    }

    mark_unreachable_nodes_skipped(
        node_states,
        "inactive",
        "Branch not active",
        definition=definition,
    )

    assert node_states["inactive"]["status"] == "skipped"
    assert node_states["merge"]["status"] == "pending"
    assert node_states["downstream"]["status"] == "pending"


def test_skip_dependents_of_failed_nodes_skips_merge_with_failed_upstream() -> None:
    definition = {
        "nodes": [
            {"id": "failed", "kind": "tool"},
            {"id": "ok", "kind": "tool"},
            {"id": "merge", "kind": "tool"},
            {"id": "after", "kind": "tool"},
        ],
        "edges": [
            {"source": "failed", "target": "merge"},
            {"source": "ok", "target": "merge"},
            {"source": "merge", "target": "after"},
        ],
    }
    node_states = {
        "failed": {"status": "failure"},
        "ok": {"status": "success"},
        "merge": {"status": "pending"},
        "after": {"status": "pending"},
    }

    skipped = skip_dependents_of_failed_nodes(node_states, definition=definition)

    # One live upstream does not make the merge node runnable: it still needs
    # the failed node's outputs, so it must not stay pending forever.
    assert set(skipped) == {"merge", "after"}
    assert node_states["merge"]["status"] == "skipped"
    assert node_states["merge"]["skip_reason"] == "Upstream node failed failed"
    # The originating failure survives the cascade so retrying it restores the
    # whole subtree, not only direct dependents.
    assert node_states["after"]["skip_reason"] == "Upstream node failed failed"
    assert node_states["ok"]["status"] == "success"


def test_skip_dependents_of_failed_nodes_follows_semantic_dependencies() -> None:
    definition = {
        "nodes": [
            {"id": "design", "kind": "tool", "tool_slug": "molecule-generation"},
            {
                "id": "dock",
                "kind": "tool",
                "tool_slug": "docking",
                "semantic_inputs": {"ligand": "node:design:ligand"},
            },
        ],
        "edges": [],
    }
    node_states = {
        "design": {"status": "blocked", "error_message": "quota"},
        "dock": {"status": "pending"},
    }

    skipped = skip_dependents_of_failed_nodes(node_states, definition=definition)

    assert skipped == ["dock"]
    assert node_states["dock"]["status"] == "skipped"
    assert node_states["dock"]["skip_reason"] == "Upstream node design failed"


def test_skip_dependents_of_failed_nodes_follows_condition_branch_edges() -> None:
    definition = {
        "nodes": [
            {
                "id": "branch",
                "kind": "condition",
                "expression": {"op": "==", "left": 1, "right": 1},
            },
            {"id": "positive", "kind": "tool"},
            {"id": "negative", "kind": "tool"},
        ],
        "edges": [
            {"source": "branch", "target": "positive", "branch": "true"},
            {"source": "branch", "target": "negative", "branch": "false"},
        ],
    }
    node_states = {
        "branch": {"status": "failure"},
        "positive": {"status": "pending"},
        "negative": {"status": "pending"},
    }

    skipped = skip_dependents_of_failed_nodes(node_states, definition=definition)

    # Branch edges are excluded from the default dependency map, but a failed
    # condition makes every target unreachable.
    assert set(skipped) == {"positive", "negative"}


def test_skip_dependents_of_failed_nodes_ignores_branch_deactivation() -> None:
    definition = {
        "nodes": [
            {"id": "inactive", "kind": "tool"},
            {"id": "merge", "kind": "tool"},
        ],
        "edges": [
            {"source": "inactive", "target": "merge"},
        ],
    }
    node_states = {
        "inactive": {"status": "skipped", "skip_reason": "Branch not active"},
        "merge": {"status": "pending"},
    }

    skipped = skip_dependents_of_failed_nodes(node_states, definition=definition)

    # A branch that did not run must not kill a merge node another branch may
    # still feed; only failure-driven skips propagate.
    assert skipped == []
    assert node_states["merge"]["status"] == "pending"
