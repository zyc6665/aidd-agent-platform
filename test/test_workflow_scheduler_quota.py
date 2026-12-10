"""Workflow scheduler quota rejection tests."""

from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[1]
BACKEND_ROOT = PROJECT_ROOT / "apps" / "api"
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

import app.services.workflow_scheduler as workflow_scheduler_module  # noqa: E402
from app.common.exceptions import QuotaExceededException  # noqa: E402
from app.services.workflow_scheduler import start_ready_workflow_nodes  # noqa: E402


@pytest.mark.asyncio
async def test_quota_rejection_fails_node_and_skips_dependents(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    definition = {
        "nodes": [
            {"id": "blocked", "kind": "tool", "tool_slug": "blocked-tool"},
            {"id": "downstream", "kind": "tool", "tool_slug": "downstream-tool"},
        ],
        "edges": [{"source": "blocked", "target": "downstream"}],
    }
    run = SimpleNamespace(
        id="run-1",
        status="pending",
        definition=definition,
        execution_order=["blocked", "downstream"],
        node_states={},
        error_message=None,
        finished_at=None,
        started_at=None,
    )

    async def raise_quota(*args, **kwargs):
        raise QuotaExceededException("项目配额不足，无法提交任务")

    monkeypatch.setattr(workflow_scheduler_module, "schedule_workflow_node", raise_quota)

    db = SimpleNamespace(commit=AsyncMock(), refresh=AsyncMock())
    scheduled = await start_ready_workflow_nodes(
        db,
        current_user=SimpleNamespace(id="user-1"),
        run=run,
        schedule_task_fn=None,
    )

    assert scheduled == 0
    # A deterministic quota rejection must terminate the node instead of
    # leaving it pending so every sync retries the same doomed submission.
    assert run.node_states["blocked"]["status"] == "failure"
    assert "配额不足" in run.node_states["blocked"]["error_message"]
    # The dependent can never receive the failed node's outputs.
    assert run.node_states["downstream"]["status"] == "skipped"
    assert (
        run.node_states["downstream"]["skip_reason"]
        == "Upstream node blocked failed"
    )
    assert run.status == "failure"
    assert "配额不足" in run.error_message
