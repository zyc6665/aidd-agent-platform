"""Phase C Wave 1 后端服务/任务骨架守护测试（不连 DB、不访问网络）。"""

from __future__ import annotations

import inspect

import pytest

from app.services.analyses import checks, sandbox
from app.services.analyses import service as analysis_service
from app.services.campaigns import next_round
from app.services.feedback_sim import impacts, simulator
from app.services.inference import deployments, reconcile, routes
from app.services.memory import retrieval, revisions
from app.services.methods import releases
from app.tasks import platform as platform_tasks


def test_phase_c_skeleton_modules_export_required_symbols():
    async_services = (
        (analysis_service.AnalysisService, ("preview", "submit", "get")),
        (
            releases.MethodService,
            ("create_draft", "check", "publish", "deprecate", "revoke", "rollback"),
        ),
        (
            releases.ReleaseService,
            ("preview_release", "publish_release", "rollback_release"),
        ),
        (retrieval.MemoryService, ("retrieve", "revise", "revoke")),
        (simulator.FeedbackSimulator, ("submit_event", "get_record")),
        (impacts.ImpactService, ("list_impacts",)),
        (next_round.NextRoundService, ("propose_draft",)),
        (
            deployments.DeploymentService,
            ("list_visible", "switch", "drain", "disable"),
        ),
        (routes.ModelRouter, ("select",)),
        (reconcile.InferenceReconciler, ("reconcile_attempt",)),
    )
    for service_cls, methods in async_services:
        for method_name in methods:
            method = getattr(service_cls, method_name)
            assert callable(method), f"{service_cls.__name__}.{method_name} 不可调用"
            assert inspect.iscoroutinefunction(method), (
                f"{service_cls.__name__}.{method_name} 应为 async 服务端口"
            )

    assert callable(checks.check_output)
    assert inspect.iscoroutinefunction(checks.OutputChecker.check)
    assert callable(revisions.collect_invalidation_chain)
    assert callable(retrieval.filter_memory_records)
    for method_name in ("launch", "prepare_inputs", "collect_outputs", "query_status", "reclaim"):
        assert hasattr(sandbox.SandboxRunner, method_name), method_name
    assert issubclass(sandbox.SandboxUnavailableError, RuntimeError)
    assert issubclass(checks.OutputCheckError, RuntimeError)
    assert issubclass(releases.MethodLifecycleError, ValueError)

    assert analysis_service.AnalysisSpecDraft is not None
    assert analysis_service.AnalysisPreview is not None
    assert analysis_service.AnalysisReceipt is not None
    assert analysis_service.AttemptState is not None
    assert sandbox.SandboxIsolationReceipt is not None
    assert checks.CheckResult is not None
    assert releases.ReleasePreview is not None
    assert releases.ReleaseReceipt is not None
    assert retrieval.MemoryQuery is not None
    assert retrieval.MemoryRecord is not None
    assert retrieval.MemoryRevisionReceipt is not None
    assert simulator.FeedbackEnvelope is not None
    assert simulator.FeedbackEventReceipt is not None
    assert simulator.SimulationRecord is not None
    assert impacts.ImpactPage is not None
    assert next_round.RoundDraft is not None
    assert deployments.DeploymentView is not None
    assert routes.RouteRequest is not None
    assert routes.RouteDecision is not None
    assert reconcile.ReconciliationResult is not None


def test_method_lifecycle_and_capability_switches():
    assert releases.METHOD_STATUSES == (
        "draft",
        "checked",
        "published",
        "deprecated",
        "revoked",
    )
    assert releases.PROJECT_CAPABILITY_SWITCHES == (
        "sandbox_execute",
        "method_publish",
        "project_memory",
        "model_switch",
        "feedback_sim",
    )
    assert releases.PILOT_SWITCHES == ("external_inference",)
    assert "external_inference" not in releases.PROJECT_CAPABILITY_SWITCHES
    assert releases.INTERNAL_DEFAULT_SWITCHES == releases.PROJECT_CAPABILITY_SWITCHES

    assert releases.can_transition("draft", "checked")
    assert releases.can_transition("checked", "published")
    assert releases.can_transition("published", "deprecated")
    assert releases.can_transition("published", "revoked")
    assert not releases.can_transition("published", "draft")
    assert not releases.can_transition("revoked", "published")
    with pytest.raises(releases.MethodLifecycleError):
        releases.validate_transition("draft", "published")

    assert releases.is_content_immutable("published")
    assert releases.is_content_immutable("deprecated")
    assert releases.is_content_immutable("revoked")
    assert not releases.is_content_immutable("draft")
    with pytest.raises(releases.MethodLifecycleError):
        releases.validate_content_edit("published")
    assert releases.is_method_selectable("published")
    assert not releases.is_method_selectable("deprecated")
    assert not releases.is_method_selectable("revoked")
    assert releases.blocks_new_dispatch("revoked")
    assert not releases.blocks_new_dispatch("published")


def test_analysis_sandbox_and_output_checks_constants():
    assert analysis_service.ANALYSIS_STATES == (
        "proposed",
        "blocked",
        "reserved",
        "running",
        "quarantined",
        "verified",
        "rejected",
        "reconciling",
    )
    assert set(analysis_service.ANALYSIS_ALLOWED_NEXT_STEPS) == set(
        analysis_service.ANALYSIS_STATES
    )
    assert all(analysis_service.ANALYSIS_ALLOWED_NEXT_STEPS.values())
    assert set(analysis_service.ANALYSIS_STATE_CANNOT_INFER) == set(
        analysis_service.ANALYSIS_STATES
    )

    assert sandbox.DEFAULT_NETWORK_DISABLED is True
    assert sandbox.READ_ONLY_ROOT is True
    assert sandbox.ALLOW_NETWORK_INSTALL is False
    assert sandbox.HOST_MOUNTS_ALLOWED is False
    assert sandbox.PLATFORM_CREDENTIALS_IN_SANDBOX is False
    assert sandbox.ALLOW_HOST_PYTHON_FALLBACK is False
    assert sandbox.REQUIRE_ISOLATION_RECEIPT is True
    assert sandbox.PROPOSAL_ONLY_WITHOUT_ISOLATION is True

    assert set(checks.OUTPUT_CHECKS) == {
        "file_type",
        "file_size",
        "path",
        "output_schema",
        "row_key_coverage",
        "numeric_range",
        "known_answer",
        "unexpected_files",
    }
    assert checks.ABNORMAL_OUTPUT_ALLOWED_IN_RECOMMENDATION is False
    assert checks.PROGRAM_SELF_DECLARATION_TRUSTED is False
    assert checks.QUARANTINE_ON_FAILURE is True
    assert checks.CheckResult(passed=True).usable is True
    assert checks.CheckResult(passed=False, failures=("bad",), quarantine=True).usable is False


def test_memory_kinds_statuses_and_invalidation_constants():
    assert set(retrieval.MEMORY_KINDS) == {
        "execution_fact",
        "human_decision",
        "analysis_claim",
        "team_method",
    }
    assert retrieval.MEMORY_STATUSES == (
        "proposed",
        "active",
        "superseded",
        "revoked",
    )
    assert set(retrieval.MEMORY_VISIBILITIES) == {"private", "project", "team"}
    assert retrieval.MEMORY_RETRIEVAL_SCOPE_FILTERS == (
        "tenant_id",
        "project_id",
        "user_id",
        "authorized_refs",
        "as_of",
    )
    assert retrieval.MEMORY_DEDUPE_FIELDS == ("source_ref", "source_version")
    assert retrieval.MEMORY_VERSION_CONFLICT_DISPLAY == "side_by_side"
    assert retrieval.REVOKED_MEMORY_LEAKS_SUMMARY is False
    assert retrieval.REVOKED_MEMORY_LEAKS_TITLE is False
    assert retrieval.REVOKED_MEMORY_LEAKS_REFERENCES is False
    assert retrieval.CURRENT_VALIDITY_OVERLAY_AT_READ is True
    assert revisions.INVALIDATION_PRESERVES_SNAPSHOT_VALUES is True
    assert revisions.INVALIDATION_MARKS_RECOMMENDATIONS_FOR_REVIEW is True
    assert revisions.INVALIDATION_READ_PATH_DENIES_BEFORE_CLEANUP is True
    with pytest.raises(NotImplementedError):
        revisions.collect_invalidation_chain("M1")


def test_feedback_simulator_constants():
    assert simulator.SIM_OPERATIONS == ("record", "correct", "withdraw")
    assert simulator.SIM_RESULTS == (
        "applied",
        "pending",
        "duplicate",
        "quarantined",
        "conflict",
    )
    assert simulator.SIMULATION_SOURCE_SYSTEM == "SIMULATOR"
    assert simulator.SIMULATION_NAMESPACE == "SIMULATOR"
    assert simulator.FEEDBACK_ENVELOPE_KIND == "FeedbackEnvelope@1"
    assert simulator.MEASUREMENT_SCHEMA_KIND == "MeasurementReturned@1"
    assert simulator.SIM_IDEMPOTENCY_FIELDS == ("source_system", "event_id")
    assert simulator.SIM_REVISION_RECORD == 1
    assert simulator.SIM_REVISION_MIN_CORRECT == 2
    assert simulator.SIM_OUT_OF_ORDER_STAGED is True
    assert simulator.SIM_LATE_EVENT_OVERWRITES_NEWER is False
    assert simulator.SIM_HEAD_CONDITIONAL_UPDATE is True
    assert simulator.SIM_NEVER_WRITES_FORMAL_ACTIVITY_TABLE is True
    assert simulator.SIM_PRODUCES_ONLY_SIM_RECEIPTS is True
    assert simulator.SIM_ALLOWS_REAL_WET_LAB is False
    assert simulator.SIM_ALLOWS_REAL_TRAINING is False
    assert simulator.SIM_ALLOWS_REAL_COMPUTE is False
    assert impacts.IMPACT_OLD_RECOMMENDATIONS_MARK_REVIEW is True
    assert impacts.IMPACT_HUMAN_DECISIONS_UNCHANGED is True
    assert impacts.IMPACT_RECOMPUTES_NOTHING is True
    assert impacts.IMPACT_TRIGGERS_NO_TRAINING is True
    assert impacts.IMPACT_TRIGGERS_NO_REAL_WET_LAB is True
    assert impacts.IMPACT_NO_REAL_JOBS is True


def test_next_round_inference_and_task_constants():
    assert next_round.NEXT_ROUND_CREATES_JOBS is False
    assert next_round.NEXT_ROUND_NEW_JOBS == 0
    assert next_round.NEXT_ROUND_INHERITS_AUTHORIZATION is False
    assert next_round.NEXT_ROUND_REQUIRES_REPLAY_CONFIRMATION is True
    assert next_round.NEXT_ROUND_REQUIRES_HUMAN_CONFIRMATION is True

    assert deployments.CREDENTIALS_REF_IS_LOGICAL_ONLY is True
    assert deployments.SECRET_VALUES_RETURNED is False
    assert deployments.DATA_RESIDENCY_BOUNDARY_ENFORCED is True
    assert set(deployments.DEPLOYMENT_STATUSES) == {
        "active",
        "draining",
        "drained",
        "disabled",
    }
    assert routes.ALLOW_CROSS_BOUNDARY_FALLBACK is False
    assert routes.REQUIRES_AUTH_FOR_CROSS_RESIDENCY is True
    assert routes.NO_COMPATIBLE_EXPLICIT_BLOCK is True
    assert routes.SILENT_FALLBACK_FORBIDDEN is True
    assert routes.MODEL_ROUTING_ORDER[0] == "residency"
    assert reconcile.RECONCILE_SETTLES_ONCE is True
    assert reconcile.RECONCILE_DUPLICATE_RECEIPT_NO_DOUBLE_CHARGE is True
    assert reconcile.RECONCILE_UNKNOWN_STATUS_TRACKABLE is True

    cases = (
        (
            platform_tasks.reconcile_inference_attempts,
            platform_tasks.TASK_RECONCILE_INFERENCE_ATTEMPTS,
        ),
        (platform_tasks.purge_sandbox_temp, platform_tasks.TASK_PURGE_SANDBOX_TEMP),
        (platform_tasks.rebuild_memory_index, platform_tasks.TASK_REBUILD_MEMORY_INDEX),
    )
    for task_fn, task_name in cases:
        summary = task_fn()
        assert isinstance(summary, platform_tasks.PlatformTaskSummary)
        assert summary.task_name == task_name
        assert summary.processed == 0
        assert summary.failed == 0
