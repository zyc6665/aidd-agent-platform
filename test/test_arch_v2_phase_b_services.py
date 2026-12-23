"""Phase B Wave 1 后端服务/智能体/任务骨架守护测试（不连 DB、不访问网络）。"""

from __future__ import annotations

import inspect

import pytest

from app.agent.research import team
from app.services.campaigns import controls, delegations, iteration, waitpoints
from app.services.evidence import merge, reviews
from app.tasks import collaboration


def test_phase_b_skeleton_modules_export_required_symbols():
    assert callable(team.choose_roles)
    assert callable(team.split)
    assert callable(team.summarize)
    assert team.RoleAssignment is not None
    assert team.TeamPlan is not None
    assert team.DeliverySummary is not None

    async_services = (
        (delegations.DelegationService, ("create", "claim", "deliver", "expire")),
        (waitpoints.WaitpointService, ("register", "resolve", "consume")),
        (controls.ControlService, ("apply_command", "return_control")),
        (iteration.IterationService, ("propose_delta", "validate_delta", "close_cycle")),
    )
    for service_cls, methods in async_services:
        for method_name in methods:
            method = getattr(service_cls, method_name)
            assert callable(method), f"{service_cls.__name__}.{method_name} 不可调用"
            assert inspect.iscoroutinefunction(method), (
                f"{service_cls.__name__}.{method_name} 应为 async 服务端口"
            )

    assert callable(merge.union_sources)
    assert callable(merge.compare_protocols)
    assert callable(merge.diff)
    assert callable(reviews.file_issue)
    assert callable(reviews.resolve_issue)

    assert callable(collaboration.expire_waitpoints)
    assert callable(collaboration.reap_stale_delegations)
    assert callable(collaboration.close_stale_cycles)


def test_team_organization_defaults_match_design():
    assert team.DEFAULT_LEAD_ONLY is True
    assert team.MAX_DELEGATION_DEPTH == 2
    assert team.MAX_ACTIVE_SUBTASKS == 4
    assert team.DEFAULT_INFERENCE_CONCURRENCY == 1
    assert team.PERMISSION_EXPANSION_ALLOWED is False
    assert team.TEMPORARY_ROLE_READ_ONLY_FIRST_TURN is True

    policy = team.TeamPolicy()
    assert policy.default_lead_only is True
    assert policy.max_delegation_depth == 2
    assert policy.max_active_subtasks == 4
    assert policy.max_inference_concurrency == 1
    assert policy.allow_permission_expansion is False
    assert policy.temporary_role_read_only_first_turn is True

    reasons = set(team.DELEGATION_REASONS)
    assert {"independent_deliverable", "conflict", "required_review"}.issubset(reasons)
    assert {reason.value for reason in team.DelegationReason} == reasons


def test_delegation_dedupe_fields_and_states():
    assert delegations.DELEGATION_DEDUPE_FIELDS == (
        "parent_turn",
        "question_digest",
        "input_digest",
        "role",
        "role_version",
    )
    assert {
        "pending",
        "claimed",
        "delivered",
        "blocked",
        "failed",
        "timeout",
        "expired",
    }.issubset(set(delegations.DELEGATION_STATES))
    assert {state.value for state in delegations.DelegationState} == set(
        delegations.DELEGATION_STATES
    )
    assert delegations.DELEGATION_CONFLICT != delegations.DELIVERY_CONFLICT


def test_wait_policies_and_control_commands_match_design():
    assert set(waitpoints.WAIT_POLICIES) == {"all", "any", "quorum", "deadline"}
    assert {policy.value for policy in waitpoints.WaitPolicy} == set(
        waitpoints.WAIT_POLICIES
    )
    assert set(waitpoints.WAIT_STATES) >= {"waiting", "woken", "consumed", "expired"}

    assert set(controls.CONTROL_COMMANDS) == {
        "takeover",
        "return_control",
        "pause",
        "resume",
        "stop_agent",
    }
    assert {command.value for command in controls.BranchCommand} == set(
        controls.CONTROL_COMMANDS
    )

    order = controls.INTERVENTION_PRIORITY_ORDER
    assert order.index(controls.CONTROL_PRIORITY_REVOKE_OR_STOP) == 0
    assert order.index(controls.CONTROL_PRIORITY_REVOKE_OR_STOP) < order.index(
        controls.CONTROL_PRIORITY_TAKEOVER_OR_PAUSE
    )
    assert order.index(controls.CONTROL_PRIORITY_TAKEOVER_OR_PAUSE) < order.index(
        controls.CONTROL_PRIORITY_STEER
    )
    assert order.index(controls.CONTROL_PRIORITY_STEER) < order.index(
        controls.CONTROL_PRIORITY_DISPATCH
    )
    assert order.index(controls.CONTROL_PRIORITY_DISPATCH) < order.index(
        controls.CONTROL_PRIORITY_FOLLOW_UP
    )

    assert controls.IF_MATCH_HEADER == "If-Match"
    assert controls.HTTP_PRECONDITION_REQUIRED == 428
    assert controls.HTTP_PRECONDITION_FAILED == 412
    assert controls.PreconditionRequiredError("missing").status_code == 428
    assert controls.PreconditionFailedError("stale").status_code == 412


def test_iteration_merge_and_review_constants():
    assert {
        "budget_exhausted",
        "incomparable",
        "no_new_info",
        "user_stopped",
    }.issubset(set(iteration.CYCLE_STOP_REASONS))
    assert iteration.DELTA_DECISION_PROPOSED == "proposed"
    delta = iteration.PlanDeltaDraft(campaign_id="C1", base_revision=1, cycle=1)
    assert delta.decision == iteration.DELTA_DECISION_PROPOSED
    assert delta.cost_bound == 0

    assert merge.MERGE_STATUS_DEFERRED == "deferred"
    assert merge.MERGE_STATUS_INCOMPARABLE == "incomparable"
    assert merge.IDENTITY_STATUS_PENDING == "identity_pending"
    assert merge.INCOMPARABLE_REASON_PROTOCOL_MISMATCH == "PROTOCOL_MISMATCH"

    assert reviews.VOTE_RESOLUTION_ALLOWED is False
    assert "recalculate" in reviews.RESOLUTION_ACTIONS
    assert "request_evidence" in reviews.RESOLUTION_ACTIONS
    assert "open" in reviews.ISSUE_STATUSES
    assert "value_conflict" in reviews.ISSUE_KINDS


def test_collaboration_maintenance_tasks_return_summaries():
    cases = (
        (collaboration.expire_waitpoints, collaboration.TASK_EXPIRE_WAITPOINTS),
        (
            collaboration.reap_stale_delegations,
            collaboration.TASK_REAP_STALE_DELEGATIONS,
        ),
        (collaboration.close_stale_cycles, collaboration.TASK_CLOSE_STALE_CYCLES),
    )
    for task_fn, task_name in cases:
        summary = task_fn()
        assert isinstance(summary, collaboration.CollaborationTaskSummary)
        assert summary.task_name == task_name
        assert summary.processed == 0
        assert summary.expired == 0
        assert summary.skipped == 0
        assert summary.failed == 0


def test_skeleton_entry_points_raise_not_implemented():
    import asyncio

    from app.services.evidence.snapshot import EvidenceSnapshotService

    with pytest.raises(NotImplementedError):
        team.split("补齐证据缺口")
    with pytest.raises(NotImplementedError):
        asyncio.run(
            EvidenceSnapshotService().freeze_snapshot(campaign_id="C1", revision=1)
        )
