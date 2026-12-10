"""Workflow loop scheduling module tests."""

from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[1]
BACKEND_ROOT = PROJECT_ROOT / "apps" / "api"
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

import app.services.workflow_loop_scheduler as loop_scheduler_module  # noqa: E402
from app.common.exceptions import (  # noqa: E402
    QuotaExceededException,
    ValidationException,
)
from app.models.workflows import WorkflowRun  # noqa: E402
from app.services.run_preparation import PreparedRun  # noqa: E402
from app.services.workflow_loop_scheduler import (  # noqa: E402
    reconcile_loop_body,
    schedule_loop_node,
)


@pytest.mark.asyncio
async def test_schedule_loop_node_marks_empty_body_failure():
    node_states = {"loop": {"status": "pending"}}

    scheduled = await schedule_loop_node(
        None,
        current_user=None,
        run=WorkflowRun(),
        node_id="loop",
        node={"id": "loop", "kind": "loop", "body": []},
        node_states=node_states,
        schedule_task_fn=None,
    )

    assert scheduled is False
    assert node_states["loop"]["status"] == "failure"
    assert node_states["loop"]["error_message"] == "Loop node has no body nodes"


@pytest.mark.asyncio
async def test_schedule_loop_node_prepares_all_body_nodes_before_scheduling(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def prepared(params):
        return PreparedRun(
            ready=True,
            project_id="project-1",
            params=params,
            file_ids=[],
            input_bindings={},
            standard_input_uploads={},
            binding_decisions={},
        )

    async def fake_load_tool(db, *, node):
        return SimpleNamespace(id="tool-1", slug=node.get("tool_slug"))

    def fake_resolve(state, node, tool):
        return "version-1", "1.0.0"

    async def fake_load_version(db, *, tool, resolved_version_id):
        return SimpleNamespace(id=resolved_version_id)

    async def fake_prepare(
        db, *, run, node_id, node, node_states, tool, current_user, params, tool_version
    ):
        if node_id.endswith("bad[1]"):
            raise ValidationException("参数校验失败：bad")
        return prepared(dict(params))

    async def fail_schedule(**kwargs):  # pragma: no cover - must never run
        raise AssertionError("no task may be scheduled before all body nodes validate")

    monkeypatch.setattr(loop_scheduler_module, "load_available_workflow_tool", fake_load_tool)
    monkeypatch.setattr(loop_scheduler_module, "resolve_tool_version", fake_resolve)
    monkeypatch.setattr(loop_scheduler_module, "load_resolved_tool_version", fake_load_version)
    monkeypatch.setattr(loop_scheduler_module, "prepare_workflow_node_run", fake_prepare)

    node_states = {"loop": {"status": "pending"}}
    with pytest.raises(ValidationException, match="参数校验失败"):
        await schedule_loop_node(
            None,
            current_user=SimpleNamespace(id="user-1"),
            run=SimpleNamespace(
                id="run-1",
                name="run",
                project_id="project-1",
                workflow_definition_id="wf-1",
            ),
            node_id="loop",
            node={
                "id": "loop",
                "kind": "loop",
                "body": [
                    {"id": "good", "tool_slug": "tool"},
                    {"id": "bad", "tool_slug": "tool"},
                ],
            },
            node_states=node_states,
            schedule_task_fn=fail_schedule,
        )

    # Nothing was persisted: the failed loop has no half-tracked sub-tasks.
    assert node_states == {"loop": {"status": "pending"}}


@pytest.mark.asyncio
async def test_schedule_loop_node_submits_each_body_node_with_its_own_tool(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def fake_load_tool(db, *, node):
        return SimpleNamespace(id=f"tool-{node.get('tool_slug')}", slug=node.get("tool_slug"))

    def fake_resolve(state, node, tool):
        return f"version-{tool.id}", "1.0.0"

    async def fake_load_version(db, *, tool, resolved_version_id):
        return SimpleNamespace(id=resolved_version_id)

    async def fake_prepare(
        db, *, run, node_id, node, node_states, tool, current_user, params, tool_version
    ):
        return PreparedRun(
            ready=True,
            project_id="project-1",
            params=dict(params),
            file_ids=[],
            input_bindings={},
            standard_input_uploads={},
            binding_decisions={},
        )

    lookups: list[tuple[str, int]] = []

    async def fake_find_existing(
        db, *, run_id, node_id, attempt, project_id=None, tool_version_id=None
    ):
        lookups.append((node_id, attempt))
        return None

    submitted = []

    async def fake_schedule(**kwargs):
        task_data = kwargs["task_data"]
        submitted.append(task_data)
        return SimpleNamespace(id=f"task-{len(submitted)}")

    monkeypatch.setattr(loop_scheduler_module, "load_available_workflow_tool", fake_load_tool)
    monkeypatch.setattr(loop_scheduler_module, "resolve_tool_version", fake_resolve)
    monkeypatch.setattr(loop_scheduler_module, "load_resolved_tool_version", fake_load_version)
    monkeypatch.setattr(loop_scheduler_module, "prepare_workflow_node_run", fake_prepare)
    monkeypatch.setattr(
        loop_scheduler_module, "find_existing_workflow_node_task", fake_find_existing
    )

    node_states = {"loop": {"status": "pending", "workflow_node_attempt": 2}}
    scheduled = await schedule_loop_node(
        None,
        current_user=SimpleNamespace(id="user-1"),
        run=SimpleNamespace(
            id="run-1",
            name="run",
            project_id="project-1",
            workflow_definition_id="wf-1",
        ),
        node_id="loop",
        node={
            "id": "loop",
            "kind": "loop",
            "body": [
                {"id": "prep", "tool_slug": "protein-prep"},
                {"id": "md", "tool_slug": "gromacs-md"},
            ],
        },
        node_states=node_states,
        schedule_task_fn=fake_schedule,
    )

    assert scheduled is True
    # Each body node must run its own tool, not the last one iterated.
    assert [task.tool_id for task in submitted] == ["tool-protein-prep", "tool-gromacs-md"]
    assert [task.params["workflow_node_id"] for task in submitted] == [
        "loop/prep[1]",
        "loop/md[1]",
    ]
    # A retried loop must use the incremented attempt for both the idempotency
    # lookup and the new task rows, otherwise it collides with the old attempt.
    assert [lookup[1] for lookup in lookups] == [2, 2]
    assert [task.params["workflow_node_attempt"] for task in submitted] == [2, 2]
    assert node_states["loop"]["status"] == "waiting_task"
    assert node_states["loop"]["loop_body_states"] == {
        "prep": {"task_id": "task-1", "status": "waiting_task"},
        "md": {"task_id": "task-2", "status": "waiting_task"},
    }


@pytest.mark.asyncio
async def test_schedule_loop_node_keeps_partial_batch_on_quota_rejection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def fake_load_tool(db, *, node):
        return SimpleNamespace(id=f"tool-{node.get('id')}", slug=node.get("tool_slug"))

    def fake_resolve(state, node, tool):
        return "version-1", "1.0.0"

    async def fake_load_version(db, *, tool, resolved_version_id):
        return SimpleNamespace(id=resolved_version_id)

    async def fake_prepare(
        db, *, run, node_id, node, node_states, tool, current_user, params, tool_version
    ):
        return PreparedRun(
            ready=True,
            project_id="project-1",
            params=dict(params),
            file_ids=[],
            input_bindings={},
            standard_input_uploads={},
            binding_decisions={},
        )

    async def fake_find_existing(
        db, *, run_id, node_id, attempt, project_id=None, tool_version_id=None
    ):
        return None

    submitted = []

    async def fake_schedule(**kwargs):
        if len(submitted) == 1:
            raise QuotaExceededException("项目配额不足，无法提交任务")
        submitted.append(kwargs["task_data"])
        return SimpleNamespace(id="task-1")

    monkeypatch.setattr(loop_scheduler_module, "load_available_workflow_tool", fake_load_tool)
    monkeypatch.setattr(loop_scheduler_module, "resolve_tool_version", fake_resolve)
    monkeypatch.setattr(loop_scheduler_module, "load_resolved_tool_version", fake_load_version)
    monkeypatch.setattr(loop_scheduler_module, "prepare_workflow_node_run", fake_prepare)
    monkeypatch.setattr(
        loop_scheduler_module, "find_existing_workflow_node_task", fake_find_existing
    )

    node_states = {"loop": {"status": "pending"}}
    scheduled = await schedule_loop_node(
        None,
        current_user=SimpleNamespace(id="user-1"),
        run=SimpleNamespace(
            id="run-1",
            name="run",
            project_id="project-1",
            workflow_definition_id="wf-1",
        ),
        node_id="loop",
        node={
            "id": "loop",
            "kind": "loop",
            "body": [
                {"id": "prep", "tool_slug": "prep"},
                {"id": "md", "tool_slug": "md"},
            ],
        },
        node_states=node_states,
        schedule_task_fn=fake_schedule,
    )

    assert scheduled is True
    assert node_states["loop"]["status"] == "waiting_task"
    assert node_states["loop"]["loop_body_states"]["prep"] == {
        "task_id": "task-1",
        "status": "waiting_task",
    }
    rejected = node_states["loop"]["loop_body_states"]["md"]
    # A REJECTED row was persisted for this (run, node, attempt) key; the body
    # cannot be resubmitted under the same attempt, so it is recorded as
    # failed and reconciliation closes the loop after the live body finishes.
    assert rejected["status"] == "failure"
    assert "task_id" not in rejected
    assert "quota rejection" in rejected["error_message"]

    # A later scheduler pass within the same attempt must not resubmit it.
    again = await schedule_loop_node(
        None,
        current_user=SimpleNamespace(id="user-1"),
        run=SimpleNamespace(
            id="run-1",
            name="run",
            project_id="project-1",
            workflow_definition_id="wf-1",
        ),
        node_id="loop",
        node={
            "id": "loop",
            "kind": "loop",
            "body": [
                {"id": "prep", "tool_slug": "prep"},
                {"id": "md", "tool_slug": "md"},
            ],
        },
        node_states=node_states,
        schedule_task_fn=fake_schedule,
    )
    assert again is False
    assert len(submitted) == 1


@pytest.mark.asyncio
async def test_reconcile_loop_body_returns_false_without_body_states():
    state = {"status": "waiting_task"}
    node_states = {"loop": state}

    changed = await reconcile_loop_body(
        None,
        node_id="loop",
        node={"id": "loop", "kind": "loop", "body": []},
        state=state,
        node_states=node_states,
        run=WorkflowRun(),
    )

    assert changed is False
    assert node_states["loop"] == {"status": "waiting_task"}
