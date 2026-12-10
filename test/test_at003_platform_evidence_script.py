from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest


PROJECT_ROOT = Path(__file__).resolve().parents[1]
SCRIPT_PATH = PROJECT_ROOT / "apps/api/scripts/collect_at003_platform_evidence.py"


def _load_script_module():
    spec = importlib.util.spec_from_file_location("collect_at003_platform_evidence", SCRIPT_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_at003_evidence_record_is_rendered_from_platform_task_and_artifacts() -> None:
    module = _load_script_module()
    task = {
        "id": "task-molp-pc-1",
        "project_id": "project-1",
        "tool_slug": "molp-pc-property-prediction",
        "tool_version_id": "tool-version-1",
        "tool": {"current_version": {"version": "0.1.1"}},
        "status": "success",
        "dispatch": {"mode": "celery", "queue": "cpu"},
        "input_bindings": {"molecules": "artifact-version-rdkit"},
        "input_files": [
            {"filename": "rdkit_properties.csv", "sha256": "a" * 64},
        ],
        "output_files": [
            {"filename": "molp_pc_properties.csv", "sha256": "b" * 64},
        ],
    }
    artifacts = [
        {
            "name": "molp-pc-properties",
            "standard_type": "molecule_table",
            "standard_version": 1,
            "latest_version": {
                "id": "artifact-version-properties",
                "sha256": "c" * 64,
                "files": [{"role": "table_file", "sha256": "d" * 64}],
                "manifest_json": {
                    "metadata": {
                        "model_name": "MolP-PC",
                        "model_version": "0.1.1",
                        "endpoint_ref": "local_runtime:molp-pc-property-prediction@0.1.1",
                        "runtime_ref": "runtime-env",
                        "weights_ref": "weights-manifest",
                        "evidence_level": "engineering_smoke_only",
                        "applicability_domain_status": "unknown",
                    }
                },
            },
        },
        {
            "name": "molp-pc-report",
            "standard_type": "run_report",
            "standard_version": 1,
            "latest_version": {"id": "artifact-version-report", "files": []},
        },
    ]

    record = module.build_record_markdown(task, artifacts)

    assert "task-molp-pc-1" in record
    assert "molp-pc-property-prediction" in record
    assert "tool-version-1" in record
    assert "0.1.1" in record
    assert "input_sha256" in record
    assert "aaaaaaaa" in record
    assert "artifact-version-properties" in record
    assert "artifact-version-report" in record
    assert "molecule_table@1" in record
    assert "run_report@1" in record
    assert "engineering_smoke_only" in record
    assert "不得记录 `model/MolP-PC/platform_run.sh`" in record
    assert "| 验收结论 | 自动检查通过 |" in record


def test_at003_evidence_records_bound_input_artifact_hashes() -> None:
    module = _load_script_module()
    task = {
        "id": "task-molp-pc-1",
        "project_id": "project-1",
        "tool_slug": "molp-pc-property-prediction",
        "status": "success",
        "input_bindings": {"molecules": "artifact-version-rdkit"},
        "input_files": [],
    }
    output_artifacts = [
        {
            "name": "molp-pc-report",
            "standard_type": "run_report",
            "standard_version": 1,
            "latest_version": {
                "id": "artifact-version-report",
                "files": [],
                "manifest_json": {"metadata": {"evidence_level": "engineering_smoke_only"}},
            },
        },
        {
            "name": "molp-pc-properties",
            "standard_type": "molecule_table",
            "standard_version": 1,
            "latest_version": {
                "id": "artifact-version-properties",
                "files": [],
                "manifest_json": {
                    "metadata": {
                        "model_name": "MolP-PC",
                        "model_version": "0.1.1",
                    }
                },
            },
        },
    ]
    input_artifacts = [
        {
            "name": "rdkit-properties",
            "latest_version": {
                "id": "artifact-version-rdkit",
                "files": [{"role": "table_file", "sha256": "e" * 64}],
            },
        }
    ]

    record = module.build_record_markdown(task, output_artifacts, input_artifacts=input_artifacts)

    assert "input_sha256" in record
    assert "eeeeeeee" in record
    assert "| model_name | MolP-PC | MolP-PC |" in record


def test_at003_evidence_rejects_non_platform_molp_pc_task() -> None:
    module = _load_script_module()
    with pytest.raises(ValueError, match="molp-pc-property-prediction"):
        module.build_record_markdown(
            {"id": "task-1", "tool_slug": "builtin-admet-prediction"},
            [],
        )


def test_at003_evidence_resolves_task_id_from_workflow_node_state() -> None:
    module = _load_script_module()
    run = {
        "id": "workflow-run-1",
        "node_states": {
            "fetch_pubchem": {"status": "success", "task_id": "task-fetch"},
            "molp_pc_admet": {"status": "success", "task_id": "task-molp-pc"},
        },
    }

    assert module.task_id_from_workflow_run(run, "molp_pc_admet") == "task-molp-pc"


def test_at003_evidence_requires_workflow_node_task_id() -> None:
    module = _load_script_module()
    with pytest.raises(ValueError, match="workflow node"):
        module.task_id_from_workflow_run(
            {"id": "workflow-run-1", "node_states": {"molp_pc_admet": {}}},
            "molp_pc_admet",
        )


def test_at003_evidence_requires_successful_task_standard_outputs() -> None:
    module = _load_script_module()
    task = {
        "id": "task-molp-pc-1",
        "tool_slug": "molp-pc-property-prediction",
        "status": "success",
    }
    artifacts = [
        {
            "name": "molp-pc-properties",
            "standard_type": "molecule_table@1",
            "latest_version": {"id": "artifact-version-properties"},
        }
    ]

    with pytest.raises(ValueError, match="run_report@1"):
        module.build_record_markdown(task, artifacts)
