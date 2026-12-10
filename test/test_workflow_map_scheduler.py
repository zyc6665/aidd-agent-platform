"""Workflow map scheduling module tests."""

from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[1]
BACKEND_ROOT = PROJECT_ROOT / "apps" / "api"
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

import app.services.workflow_map_scheduler as map_scheduler_module  # noqa: E402
from app.common.exceptions import (  # noqa: E402
    QuotaExceededException,
    ValidationException,
)
from app.models.workflows import WorkflowRun  # noqa: E402
from app.services.run_preparation import PreparedRun  # noqa: E402
from app.services.workflow_map_scheduler import (  # noqa: E402
    reconcile_map_sub_tasks,
    schedule_map_node,
)


@pytest.mark.asyncio
async def test_schedule_map_node_rejects_missing_over():
    node_states = {"map": {"status": "pending"}}

    with pytest.raises(ValidationException, match="missing 'over'"):
        await schedule_map_node(
            None,
            current_user=None,
            run=WorkflowRun(),
            node_id="map",
            node={"id": "map", "kind": "map"},
            node_states=node_states,
            schedule_task_fn=None,
        )


@pytest.mark.asyncio
async def test_schedule_map_node_converges_empty_item_list(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def fake_resolve_items(db, *, over, run, node_states):
        return []

    async def fail_load_tool(db, *, node):  # pragma: no cover - must never run
        raise AssertionError("tool must not be loaded for an empty map")

    monkeypatch.setattr(map_scheduler_module, "resolve_map_items", fake_resolve_items)
    monkeypatch.setattr(map_scheduler_module, "load_available_workflow_tool", fail_load_tool)

    node_states = {"map": {"status": "pending"}}
    scheduled = await schedule_map_node(
        None,
        current_user=None,
        run=SimpleNamespace(
            id="run-1",
            name="run",
            project_id="project-1",
            workflow_definition_id="wf-1",
        ),
        node_id="map",
        node={"id": "map", "kind": "map", "over": "upstream.items"},
        node_states=node_states,
        schedule_task_fn=None,
    )

    assert scheduled is False
    assert node_states["map"]["status"] == "success"
    assert node_states["map"]["map_total"] == 0
    assert node_states["map"]["finished_at"] is not None


@pytest.mark.asyncio
async def test_schedule_map_node_validates_every_item_before_scheduling(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    items = [{"ligand": "a"}, {"ligand": "b"}]

    async def fake_resolve_items(db, *, over, run, node_states):
        return items

    async def fake_load_tool(db, *, node):
        return SimpleNamespace(id="tool-1", slug="map-tool")

    def fake_resolve(state, node, tool):
        return "version-1", "1.0.0"

    async def fake_load_version(db, *, tool, resolved_version_id):
        return SimpleNamespace(id=resolved_version_id)

    async def fake_prepare(
        db, *, run, node_id, node, node_states, tool, current_user, params, tool_version
    ):
        # The shared pass must validate a concrete placeholder instance.
        assert params["map_item"] == items[0]
        assert params["map_index"] == 0
        return PreparedRun(
            ready=True,
            project_id="project-1",
            params=dict(params),
            file_ids=[],
            input_bindings={},
            standard_input_uploads={},
            binding_decisions={},
        )

    def fake_validate(version, params):
        if params["map_index"] == 1:
            raise ValidationException("参数校验失败：bad item")

    async def fail_schedule(**kwargs):  # pragma: no cover - must never run
        raise AssertionError("no task may be scheduled before every item validates")

    monkeypatch.setattr(map_scheduler_module, "resolve_map_items", fake_resolve_items)
    monkeypatch.setattr(map_scheduler_module, "load_available_workflow_tool", fake_load_tool)
    monkeypatch.setattr(map_scheduler_module, "resolve_tool_version", fake_resolve)
    monkeypatch.setattr(map_scheduler_module, "load_resolved_tool_version", fake_load_version)
    monkeypatch.setattr(map_scheduler_module, "prepare_workflow_node_run", fake_prepare)
    monkeypatch.setattr(map_scheduler_module, "validate_parameters_schema", fake_validate)

    node_states = {"map": {"status": "pending"}}
    with pytest.raises(ValidationException, match="参数校验失败"):
        await schedule_map_node(
            None,
            current_user=SimpleNamespace(id="user-1"),
            run=SimpleNamespace(
                id="run-1",
                name="run",
                project_id="project-1",
                workflow_definition_id="wf-1",
            ),
            node_id="map",
            node={"id": "map", "kind": "map", "over": "upstream.items"},
            node_states=node_states,
            schedule_task_fn=fail_schedule,
        )

    assert node_states == {"map": {"status": "pending"}}


@pytest.mark.asyncio
async def test_schedule_map_node_adopts_pending_tasks_against_parallelism(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    items = [{"ligand": "a"}, {"ligand": "b"}, {"ligand": "c"}]

    async def fake_load_tool(db, *, node):
        return SimpleNamespace(id="tool-1", slug="map-tool")

    def fake_resolve(state, node, tool):
        return "version-1", "1.0.0"

    async def fake_load_version(db, *, tool, resolved_version_id):
        return SimpleNamespace(id=resolved_version_id)

    async def fake_prepare(
        db, *, run, node_id, node, node_states, tool, current_user, params, tool_version
    ):
        # The shared pass uses the first item with the matching placeholder id.
        assert params["workflow_node_id"] == "map[0]"
        assert params["map_item"] == items[0]
        return PreparedRun(
            ready=True,
            project_id="project-1",
            params=dict(params),
            file_ids=[],
            input_bindings={},
            standard_input_uploads={},
            binding_decisions={},
        )

    validated_indexes: list[int] = []

    def fake_validate(version, params):
        validated_indexes.append(params["map_index"])

    lookups: list[tuple[str, int]] = []

    async def fake_find_existing(
        db, *, run_id, node_id, attempt, project_id=None, tool_version_id=None
    ):
        lookups.append((node_id, attempt))
        if node_id == "map[0]":
            return SimpleNamespace(id="existing-task", status="pending")
        return None

    submitted = []

    async def fake_schedule(**kwargs):
        submitted.append(kwargs["task_data"])
        return SimpleNamespace(id="new-task")

    monkeypatch.setattr(map_scheduler_module, "load_available_workflow_tool", fake_load_tool)
    monkeypatch.setattr(map_scheduler_module, "resolve_tool_version", fake_resolve)
    monkeypatch.setattr(map_scheduler_module, "load_resolved_tool_version", fake_load_version)
    monkeypatch.setattr(map_scheduler_module, "prepare_workflow_node_run", fake_prepare)
    monkeypatch.setattr(map_scheduler_module, "validate_parameters_schema", fake_validate)
    monkeypatch.setattr(
        map_scheduler_module, "find_existing_workflow_node_task", fake_find_existing
    )

    node_states = {
        "map": {
            "status": "pending",
            "workflow_node_attempt": 2,
            "map_items": items,
            "map_total": 3,
        }
    }
    scheduled = await schedule_map_node(
        None,
        current_user=SimpleNamespace(id="user-1"),
        run=SimpleNamespace(
            id="run-1",
            name="run",
            project_id="project-1",
            workflow_definition_id="wf-1",
        ),
        node_id="map",
        node={"id": "map", "kind": "map", "over": "upstream.items", "max_parallelism": 2},
        node_states=node_states,
        schedule_task_fn=fake_schedule,
    )

    assert scheduled is True
    # Every item is validated before any submission, even the ones beyond the
    # current parallelism window.
    assert validated_indexes == [0, 1, 2]
    assert [lookup[1] for lookup in lookups] == [2, 2, 2]
    # The adopted pending task occupies one of two slots; only one new task may
    # be queued and the third item waits for the next pass.
    assert len(submitted) == 1
    new_task = submitted[0]
    assert new_task.tool_id == "tool-1"
    assert new_task.params["workflow_node_id"] == "map[1]"
    assert new_task.params["workflow_node_attempt"] == 2
    sub_tasks = node_states["map"]["sub_tasks"]
    assert sub_tasks["map[0]"]["task_id"] == "existing-task"
    assert sub_tasks["map[0]"]["status"] == "pending"
    assert sub_tasks["map[1]"]["task_id"] == "new-task"
    assert "map[2]" not in sub_tasks
    assert node_states["map"]["status"] == "waiting_task"


@pytest.mark.asyncio
async def test_schedule_map_node_keeps_partial_batch_on_quota_rejection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    items = [{"ligand": "a"}, {"ligand": "b"}]

    async def fake_load_tool(db, *, node):
        return SimpleNamespace(id="tool-1", slug="map-tool")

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

    def fake_validate(version, params):
        return None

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

    monkeypatch.setattr(map_scheduler_module, "load_available_workflow_tool", fake_load_tool)
    monkeypatch.setattr(map_scheduler_module, "resolve_tool_version", fake_resolve)
    monkeypatch.setattr(map_scheduler_module, "load_resolved_tool_version", fake_load_version)
    monkeypatch.setattr(map_scheduler_module, "prepare_workflow_node_run", fake_prepare)
    monkeypatch.setattr(map_scheduler_module, "validate_parameters_schema", fake_validate)
    monkeypatch.setattr(
        map_scheduler_module, "find_existing_workflow_node_task", fake_find_existing
    )

    node_states = {"map": {"status": "pending", "map_items": items, "map_total": 2}}
    scheduled = await schedule_map_node(
        None,
        current_user=SimpleNamespace(id="user-1"),
        run=SimpleNamespace(
            id="run-1",
            name="run",
            project_id="project-1",
            workflow_definition_id="wf-1",
        ),
        node_id="map",
        node={"id": "map", "kind": "map", "over": "upstream.items", "max_parallelism": 2},
        node_states=node_states,
        schedule_task_fn=fake_schedule,
    )

    # The second item hit the quota, but the first task is already queued: the
    # map node must keep tracking it and stay open for the rest.
    assert scheduled is True
    state = node_states["map"]
    assert state["status"] == "waiting_task"
    assert state["sub_tasks"]["map[0]"]["task_id"] == "task-1"
    rejected = state["sub_tasks"]["map[1]"]
    # The submission service already persisted a REJECTED row for this
    # (run, node, attempt) key.  Resubmitting the item under the same attempt
    # would hit the unique index, so it is recorded as failed; reconciliation
    # closes the node after the live sub-task finishes.
    assert rejected["status"] == "failure"
    assert "task_id" not in rejected
    assert "quota rejection" in rejected["error_message"]

    # A later scheduler pass within the same attempt must not resubmit it.
    await schedule_map_node(
        None,
        current_user=SimpleNamespace(id="user-1"),
        run=SimpleNamespace(
            id="run-1",
            name="run",
            project_id="project-1",
            workflow_definition_id="wf-1",
        ),
        node_id="map",
        node={"id": "map", "kind": "map", "over": "upstream.items", "max_parallelism": 2},
        node_states=node_states,
        schedule_task_fn=fake_schedule,
    )
    assert len(submitted) == 1
    assert node_states["map"]["sub_tasks"]["map[1]"]["status"] == "failure"


@pytest.mark.asyncio
async def test_schedule_map_node_reraises_quota_rejection_without_progress(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def fake_load_tool(db, *, node):
        return SimpleNamespace(id="tool-1", slug="map-tool")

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

    async def fake_schedule(**kwargs):
        raise QuotaExceededException("项目配额不足，无法提交任务")

    monkeypatch.setattr(map_scheduler_module, "load_available_workflow_tool", fake_load_tool)
    monkeypatch.setattr(map_scheduler_module, "resolve_tool_version", fake_resolve)
    monkeypatch.setattr(map_scheduler_module, "load_resolved_tool_version", fake_load_version)
    monkeypatch.setattr(map_scheduler_module, "prepare_workflow_node_run", fake_prepare)
    monkeypatch.setattr(map_scheduler_module, "validate_parameters_schema", lambda v, p: None)
    monkeypatch.setattr(
        map_scheduler_module, "find_existing_workflow_node_task", fake_find_existing
    )

    node_states = {
        "map": {"status": "pending", "map_items": [{"ligand": "a"}], "map_total": 1}
    }
    with pytest.raises(QuotaExceededException):
        await schedule_map_node(
            None,
            current_user=SimpleNamespace(id="user-1"),
            run=SimpleNamespace(
                id="run-1",
                name="run",
                project_id="project-1",
                workflow_definition_id="wf-1",
            ),
            node_id="map",
            node={"id": "map", "kind": "map", "over": "upstream.items"},
            node_states=node_states,
            schedule_task_fn=fake_schedule,
        )

    # Nothing was submitted, so the scheduler still fails the node and skips
    # its dependents (deterministic rejection).
    assert node_states["map"]["status"] == "pending"
    assert "sub_tasks" not in node_states["map"]


@pytest.mark.asyncio
async def test_reconcile_map_sub_tasks_returns_false_without_sub_tasks():
    state = {"status": "waiting_task"}
    node_states = {"map": state}

    changed = await reconcile_map_sub_tasks(
        None,
        node_id="map",
        state=state,
        node_states=node_states,
        run=WorkflowRun(),
    )

    assert changed is False
    assert node_states["map"] == {"status": "waiting_task"}
