"""AIDD v2.0 Phase C 契约与模型守护（Wave 0）。"""

from __future__ import annotations

import csv
import importlib.util
import io
import json
import sys
import typing
from datetime import datetime
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.routing import APIRoute
from pydantic import ValidationError

ROOT = Path(__file__).resolve().parents[1]
CONTRACTS_DIR = ROOT / "packages" / "contracts" / "arch-v2"
PHASE_C_MIGRATION = (
    ROOT
    / "apps"
    / "api"
    / "alembic"
    / "versions"
    / "20261220_03_phase_c_platform.py"
)


def _openapi_spec() -> dict:
    return json.loads((CONTRACTS_DIR / "openapi.json").read_text(encoding="utf-8"))


def _api_rows() -> list[dict]:
    raw = (CONTRACTS_DIR / "API.csv").read_text(encoding="utf-8-sig")
    return list(csv.DictReader(io.StringIO(raw)))


def _phase_c_endpoints() -> list[tuple[str, str]]:
    endpoints: list[tuple[str, str]] = []
    for row in _api_rows():
        if row.get("首次阶段", "").strip() != "C":
            continue
        method = (row.get("方法") or row.get("method") or "").strip().lower()
        path = (row.get("路径") or row.get("path") or "").strip()
        endpoints.append((method, path))
    return endpoints


def _load_phase_c_migration():
    spec = importlib.util.spec_from_file_location("phase_c_platform_migration", PHASE_C_MIGRATION)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _generated_phase_c_openapi() -> dict:
    from app.api.v1.platform import router

    app = FastAPI()
    app.include_router(router, prefix="/api/v1")
    return app.openapi()


def _resolve_ref(spec: dict, schema: typing.Any) -> typing.Any:
    resolved = schema
    seen: set[str] = set()
    while isinstance(resolved, dict) and "$ref" in resolved:
        ref = resolved["$ref"]
        assert ref.startswith("#/"), ref
        assert ref not in seen, f"循环 $ref：{ref}"
        seen.add(ref)
        node: typing.Any = spec
        for part in ref[2:].split("/"):
            node = node[part]
        resolved = node
    if isinstance(resolved, dict) and "allOf" in resolved and len(resolved["allOf"]) == 1:
        base = _resolve_ref(spec, resolved["allOf"][0])
        merged = dict(base)
        merged.update({key: value for key, value in resolved.items() if key != "allOf"})
        return merged
    return resolved


def _normalize_bound(value: typing.Any) -> typing.Any:
    if isinstance(value, float) and value.is_integer():
        return int(value)
    return value


def _canonical_schema(spec: dict, schema: typing.Any) -> typing.Any:
    resolved = _resolve_ref(spec, schema)
    if not isinstance(resolved, dict):
        return resolved
    if "properties" in resolved:
        return {
            "type": "object",
            "properties": {
                name: _canonical_schema(spec, prop)
                for name, prop in resolved["properties"].items()
            },
            "required": sorted(resolved.get("required", [])),
        }
    if "const" in resolved:
        return {"const": _normalize_bound(resolved["const"])}
    if "enum" in resolved:
        values = list(resolved["enum"])
        enum_type = resolved.get("type")
        if enum_type is None:
            if all(isinstance(value, str) for value in values):
                enum_type = "string"
            elif all(
                isinstance(value, int) and not isinstance(value, bool)
                for value in values
            ):
                enum_type = "integer"
            elif all(isinstance(value, (int, float)) for value in values):
                enum_type = "number"
        return {"type": enum_type, "enum": values}
    if "oneOf" in resolved or "anyOf" in resolved:
        branches = resolved.get("oneOf") or resolved.get("anyOf") or []
        return {
            "anyOf": sorted(
                (_canonical_schema(spec, branch) for branch in branches),
                key=lambda item: json.dumps(item, sort_keys=True),
            )
        }
    if resolved.get("type") == "array":
        item = _canonical_schema(spec, resolved.get("items", {}))
        if isinstance(item, dict) and item.get("type") == "string":
            item = {
                key: value
                for key, value in item.items()
                if key not in {"minLength", "maxLength", "pattern"}
            }
        return {"type": "array", "items": item}
    canonical: dict[str, typing.Any] = {}
    for key in (
        "type",
        "format",
        "minimum",
        "maximum",
        "minLength",
        "maxLength",
        "pattern",
    ):
        if key in resolved:
            value = resolved[key]
            if key in {"minimum", "maximum"}:
                value = _normalize_bound(value)
            canonical[key] = value
    return canonical


def test_phase_c_api_csv_matches_openapi():
    spec = _openapi_spec()
    endpoints = _phase_c_endpoints()
    assert len(endpoints) == 13, endpoints
    assert len(set(endpoints)) == 13
    for method, path in endpoints:
        assert path in spec["paths"], f"openapi 缺少路径：{path}"
        assert method in spec["paths"][path], f"openapi 缺少操作：{method.upper()} {path}"
        op = spec["paths"][path][method]
        assert op.get("x-phase") == "C", f"{method.upper()} {path} x-phase 不是 C"
        success_codes = [code for code in op["responses"] if code.startswith("2")]
        assert len(success_codes) == 1, (method, path, success_codes)


def test_generated_openapi_matches_contract_for_phase_c():
    contract = _openapi_spec()
    generated = _generated_phase_c_openapi()
    for method, path in _phase_c_endpoints():
        g_op = generated["paths"][path][method]
        c_op = contract["paths"][path][method]

        c_success = sorted(code for code in c_op["responses"] if code.startswith("2"))
        g_success = sorted(code for code in g_op["responses"] if code.startswith("2"))
        assert len(c_success) == 1
        assert g_success == c_success, (method, path, g_success, c_success)

        c_params = c_op.get("parameters", [])
        g_params = g_op.get("parameters", [])
        for location in ("path", "header", "query"):
            c_set = {
                (param["name"], bool(param.get("required", False)))
                for param in c_params
                if param["in"] == location
            }
            g_set = {
                (param["name"], bool(param.get("required", False)))
                for param in g_params
                if param["in"] == location
            }
            assert g_set == c_set, (method, path, location, g_set, c_set)

        g_by_location = {
            location: {param["name"]: param for param in g_params if param["in"] == location}
            for location in ("header", "query")
        }
        for param in c_params:
            if param["in"] == "header":
                schema = g_by_location["header"][param["name"]]["schema"]
                assert _canonical_schema(generated, schema) == _canonical_schema(
                    contract, param["schema"]
                ), (method, path, param["name"])
            elif param["in"] == "query":
                schema = g_by_location["query"][param["name"]]["schema"]
                assert _canonical_schema(generated, schema) == _canonical_schema(
                    contract, param["schema"]
                ), (method, path, param["name"])

        c_body = c_op.get("requestBody")
        if c_body is not None:
            assert g_op.get("requestBody", {}).get("required") is True
            c_schema = c_body["content"]["application/json"]["schema"]
            g_schema = g_op["requestBody"]["content"]["application/json"]["schema"]
            assert _canonical_schema(generated, g_schema) == _canonical_schema(
                contract, c_schema
            ), (method, path)
            assert _resolve_ref(generated, g_schema).get("additionalProperties") is False, (
                method,
                path,
            )

        c_response = c_op["responses"][c_success[0]]["content"]["application/json"]["schema"]
        g_response = g_op["responses"][g_success[0]]["content"]["application/json"]["schema"]
        assert _canonical_schema(generated, g_response) == _canonical_schema(
            contract, c_response
        ), (method, path)


def test_phase_c_router_matches_openapi():
    from app.api.v1.platform import router

    spec = _openapi_spec()
    routes: dict[tuple[str, str], int] = {}
    for route in router.routes:
        if not isinstance(route, APIRoute):
            continue
        for method in route.methods:
            routes[(method.lower(), route.path)] = route.status_code or 200

    endpoints = _phase_c_endpoints()
    assert len(routes) == len(endpoints) == 13
    for method, full_path in endpoints:
        router_path = full_path.removeprefix("/api/v1")
        assert (method, router_path) in routes, f"路由缺失：{method.upper()} {router_path}"
        success_codes = {
            int(code)
            for code in spec["paths"][full_path][method]["responses"]
            if code.startswith("2")
        }
        actual = routes[(method, router_path)]
        assert actual in success_codes, (
            f"{method.upper()} {full_path} 状态码漂移：路由 {actual}，契约 {sorted(success_codes)}"
        )


def _valid_measurement_payload() -> dict:
    return {
        "schema": "MeasurementReturned@1",
        "source_system": "SIMULATOR",
        "event_id": "E1",
        "revision": 1,
        "project_id": "P1",
        "handoff_line_id": "H1",
        "sample_id": "S1",
        "batch_id": "B1",
        "structure_version": "v1",
        "target_context": "T1",
        "endpoint": "E1",
        "protocol_version": "P1",
        "value": 1.5,
        "unit": "uM",
        "relation": "=",
        "replicate": 1,
        "qc": "PASS",
        "measured_at": "2026-12-31T00:00:00Z",
        "source_sha256": "0" * 64,
    }


def _valid_sim_event_payload() -> dict:
    return {
        "kind": "FeedbackEnvelope@1",
        "op": "record",
        "source_system": "SIMULATOR",
        "project_id": "P1",
        "record_id": "R1",
        "event_id": "E1",
        "revision": 1,
        "previous_event_id": None,
        "reason": "initial record",
        "measurement": _valid_measurement_payload(),
    }


def test_phase_c_request_models_forbid_unknown_fields():
    from app.schemas.platform import (
        AnalysisRequest,
        InferenceReconcileRequest,
        MemoryRevisionRequest,
        PreviewAnalysisRequest,
        PreviewReleaseRequest,
        ReleaseRequest,
        RoundDraftRequest,
        SimEventRequest,
        SimMeasurement,
    )

    cases = (
        (PreviewAnalysisRequest, {"expected_revision": 1, "spec_ref": "S1"}),
        (
            AnalysisRequest,
            {"expected_revision": 1, "preview_ref": "PV1", "digest": "D1"},
        ),
        (
            MemoryRevisionRequest,
            {"supersedes": "M1", "source_ref": "SRC1", "reason": "理由"},
        ),
        (PreviewReleaseRequest, {"manifest_ref": "REL1"}),
        (ReleaseRequest, {"manifest_ref": "REL1", "digest": "D1"}),
        (SimEventRequest, _valid_sim_event_payload()),
        (InferenceReconcileRequest, {"receipt_ref": "RC1"}),
        (
            RoundDraftRequest,
            {
                "expected_revision": 1,
                "source_ref": "SRC1",
                "watermark": 2,
                "diff_ref": "DIFF1",
            },
        ),
    )
    assert len(cases) == 8
    for model, payload in cases:
        assert model.model_config.get("extra") == "forbid"
        assert model(**payload) is not None
        with pytest.raises(ValidationError):
            model(**payload, unexpected_field="x")

    assert SimMeasurement.model_config.get("extra") == "forbid"
    measurement = _valid_measurement_payload()
    assert SimMeasurement(**measurement) is not None
    with pytest.raises(ValidationError):
        SimMeasurement(**measurement, unexpected_field="x")
    nested_invalid = _valid_sim_event_payload()
    nested_invalid["measurement"] = {**measurement, "unexpected_field": "x"}
    with pytest.raises(ValidationError):
        SimEventRequest(**nested_invalid)


def test_phase_c_sim_measurement_strict_rfc3339():
    from app.schemas.platform import SimMeasurement

    payload = _valid_measurement_payload()
    for valid in (
        "2026-12-31T00:00:00Z",
        "2026-12-31T08:00:00+08:00",
        "2026-12-31T08:00:00.123Z",
    ):
        model = SimMeasurement(**{**payload, "measured_at": valid})
        assert isinstance(model.measured_at, datetime)
        assert model.measured_at.tzinfo is not None
    for invalid in (
        "not-a-date",
        "",
        "2026-12-31T00:00:00",
        1767225600,
        1767225600.0,
        "2026-13-40T00:00:00Z",
        "2026-12-31T00:00:00+00:60",
        "2026-12-31T00:00:00+01:99",
        "2026-12-31T00:00:00+24:00",
        "2026-12-31T00:00:00+0000",
    ):
        with pytest.raises(ValidationError):
            SimMeasurement(**{**payload, "measured_at": invalid})


def test_phase_c_sim_event_validation_before_route():
    from fastapi.testclient import TestClient

    from app.api.v1.platform import router

    app = FastAPI()
    app.include_router(router, prefix="/api/v1")
    client = TestClient(app)
    url = "/api/v1/projects/P1/feedback-sim/events"
    headers = {"X-Idempotency-Key": "idem-sim"}

    assert client.post(url, json=_valid_sim_event_payload()).status_code == 422
    assert (
        client.post(
            url,
            json=_valid_sim_event_payload(),
            headers=headers,
        ).status_code
        == 501
    )

    for bad_offset in (
        "2026-12-31T00:00:00+00:60",
        "2026-12-31T00:00:00+01:99",
        "2026-12-31T00:00:00+24:00",
        "2026-12-31T00:00:00+0000",
    ):
        payload = _valid_sim_event_payload()
        payload["measurement"]["measured_at"] = bad_offset
        response = client.post(url, json=payload, headers=headers)
        assert response.status_code == 422, (bad_offset, response.text)

    payload = _valid_sim_event_payload()
    payload["measurement"]["measured_at"] = "2026-12-31T08:00:00+08:00"
    assert client.post(url, json=payload, headers=headers).status_code == 501

    # 非法 op 组合（record revision=2）在进入路由前 422
    bad_payload = _valid_sim_event_payload()
    bad_payload["revision"] = 2
    assert client.post(url, json=bad_payload, headers=headers).status_code == 422

    # memory-revisions 缺少 If-Match 时 422，带齐后 501
    memory_url = "/api/v1/projects/P1/memory-revisions"
    memory_body = {
        "supersedes": "M1",
        "source_ref": "SRC1",
        "reason": "correct",
    }
    assert client.post(memory_url, json=memory_body, headers=headers).status_code == 422
    assert (
        client.post(
            memory_url,
            json=memory_body,
            headers={**headers, "If-Match": '"etag-1"'},
        ).status_code
        == 501
    )


def test_phase_c_models_columns_and_required_fields():
    from app.models import platform as models

    module = _load_phase_c_migration()
    mapping = {
        models.AnalysisSpec: "analysis_specs",
        models.AnalysisAttempt: "analysis_attempts",
        models.MethodVersion: "method_versions",
        models.ReleaseManifest: "release_manifests",
        models.ProjectMemory: "project_memories",
        models.MemoryEdge: "memory_edges",
        models.ModelDeployment: "model_deployments",
        models.ModelRoute: "model_routes",
        models.SimEvent: "sim_events",
        models.SimHead: "sim_heads",
        models.SimImpact: "sim_impacts",
    }
    assert set(module.TABLE_NAMES) == set(mapping.values())
    for model, table_name in mapping.items():
        model_columns = {column.name for column in model.__table__.columns}
        expected_columns = set(module.EXPECTED_COLUMNS[table_name])
        assert model_columns == expected_columns, (
            f"{table_name} 列集合不一致：模型 {sorted(model_columns)}，"
            f"迁移 {sorted(expected_columns)}"
        )

    required_fields = {
        "analysis_specs": {
            "campaign_id", "revision", "branch_id", "grant_ref", "input_refs",
            "code_ref", "code_digest", "image_digest", "entrypoint_id",
            "cpu_seconds", "memory_mib", "wall_seconds", "output_mib", "pids",
            "network", "input_mode", "output_slot", "output_schema_ref",
            "checks", "purpose", "parent_analysis_ref",
        },
        "analysis_attempts": {
            "campaign_id", "spec_id", "attempt", "state", "execution_intent_id",
            "preview_ref", "digest", "cost_units", "output_status",
            "verified_artifact_ref", "failure_reason",
        },
        "method_versions": {
            "project_id", "name", "version", "status", "content_digest",
            "manifest_ref", "dependencies", "owner",
        },
        "release_manifests": {
            "project_id", "manifest_ref", "version", "digest", "status",
            "model_version", "template_version", "role_version",
            "tool_signatures", "method_versions", "policy_version",
            "data_residency", "runtime_config_digest", "previous_id", "created_by",
        },
        "project_memories": {
            "project_id", "kind", "subject_ref", "claim", "source_ref",
            "source_version", "visibility", "valid_from", "valid_to",
            "recorded_at", "supersedes", "status", "confirmed_by",
        },
        "memory_edges": {
            "project_id", "memory_id", "source_ref", "source_version", "edge_kind",
        },
        "model_deployments": {
            "project_id", "deployment_id", "provider_ref", "model_id",
            "model_version", "quantization", "endpoint_ref", "residency",
            "interfaces", "concurrency", "queue_limit", "status",
            "credentials_ref", "policy_version",
        },
        "model_routes": {
            "project_id", "subject_ref", "preference", "fallback",
            "policy_version", "active_from",
        },
        "sim_events": {
            "project_id", "kind", "op", "source_system", "record_id", "event_id",
            "revision", "previous_event_id", "reason", "measurement", "status",
            "received_at",
        },
        "sim_heads": {
            "project_id", "source_system", "record_id", "current_event_id",
            "current_revision", "status",
        },
        "sim_impacts": {
            "project_id", "campaign_id", "sim_event_id", "impact_type",
            "affected_ref", "detail",
        },
    }
    assert set(required_fields) == set(mapping.values())
    for table_name, fields in required_fields.items():
        assert fields <= set(module.EXPECTED_COLUMNS[table_name])
