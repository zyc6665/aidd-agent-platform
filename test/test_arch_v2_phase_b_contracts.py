"""AIDD v2.0 Phase B 契约与模型守护（Wave 0）。

覆盖：
- API.csv 中首次阶段为 B 的 12 个操作与 openapi 一一对应且成功状态码唯一；
- 7 个 B POST 端点请求模型与 openapi requestBody schema 的字段/必填/类型/约束一致；
- 5 个 B GET 端点响应 data 模型与 openapi 200 data schema 一致；
- collaboration.router 的 12 条路由 (method, path, status_code) 与契约一致；
- 7 张新表模型列集合与迁移 EXPECTED_COLUMNS 一致，ResearchBranch 含扩展列。
"""

from __future__ import annotations

import csv
import dataclasses
import importlib.util
import io
import json
import sys
import types
import typing
from datetime import datetime
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.routing import APIRoute
from pydantic import BaseModel

ROOT = Path(__file__).resolve().parents[1]
CONTRACTS_DIR = ROOT / "packages" / "contracts" / "arch-v2"
PHASE_B_MIGRATION = (
    ROOT
    / "apps"
    / "api"
    / "alembic"
    / "versions"
    / "20261220_02_phase_b_collaboration.py"
)
PLAN_DELTA_CARD = (
    ROOT / "apps" / "web" / "src" / "views" / "agent" / "research" / "PlanDeltaCard.vue"
)


def _openapi_spec() -> dict:
    return json.loads((CONTRACTS_DIR / "openapi.json").read_text(encoding="utf-8"))


def _api_rows() -> list[dict]:
    raw = (CONTRACTS_DIR / "API.csv").read_text(encoding="utf-8-sig")
    return list(csv.DictReader(io.StringIO(raw)))


def _phase_b_endpoints() -> list[tuple[str, str]]:
    endpoints: list[tuple[str, str]] = []
    for row in _api_rows():
        if row.get("首次阶段", "").strip() != "B":
            continue
        method = (row.get("方法") or row.get("method") or "").strip().lower()
        path = (row.get("路径") or row.get("path") or "").strip()
        endpoints.append((method, path))
    return endpoints


def _load_phase_b_migration():
    spec = importlib.util.spec_from_file_location("phase_b_collaboration", PHASE_B_MIGRATION)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _schema_type(prop: dict) -> tuple[str, bool]:
    raw = prop.get("type")
    if isinstance(raw, list):
        concrete = [item for item in raw if item != "null"]
        assert len(concrete) == 1, f"无法解析契约类型：{raw}"
        return concrete[0], "null" in raw
    assert isinstance(raw, str), f"契约缺少 type：{prop}"
    return raw, False


def _split_nullable(annotation: typing.Any) -> tuple[typing.Any, bool]:
    origin = typing.get_origin(annotation)
    if origin is typing.Union or origin is types.UnionType:
        args = typing.get_args(annotation)
        non_none = [arg for arg in args if arg is not type(None)]
        if len(non_none) == 1 and len(non_none) < len(args):
            return non_none[0], True
    return annotation, False


def _pydantic_constraints(field) -> dict[str, object]:
    mapping = (
        ("min_length", "minLength"),
        ("max_length", "maxLength"),
        ("ge", "minimum"),
        ("gt", "exclusiveMinimum"),
        ("le", "maximum"),
        ("lt", "exclusiveMaximum"),
    )
    constraints: dict[str, object] = {}
    for meta in field.metadata:
        for attr, key in mapping:
            value = getattr(meta, attr, None)
            if value is not None:
                constraints[key] = value
    return constraints


def _assert_annotation_matches(annotation: typing.Any, schema: dict, context: str) -> None:
    base, allows_none = _split_nullable(annotation)
    oa_type, oa_nullable = _schema_type(schema)
    assert allows_none == oa_nullable, (
        f"{context} 可空性不一致：模型 {allows_none}，契约 {oa_nullable}"
    )
    origin = typing.get_origin(base)
    if origin is typing.Literal:
        expected_type = "string"
        values = list(typing.get_args(base))
        assert set(schema.get("enum", [])) == set(values), (
            f"{context} 枚举不一致：模型 {values}，契约 {schema.get('enum')}"
        )
    elif base is str:
        expected_type = "string"
    elif base is datetime:
        expected_type = "string"
        assert schema.get("format") == "date-time", f"{context} 缺少 format date-time"
    elif base is int:
        expected_type = "integer"
    elif base is float:
        expected_type = "number"
    elif base is bool:
        expected_type = "boolean"
    elif origin is list or base is list:
        expected_type = "array"
        item_args = typing.get_args(base)
        if item_args and "items" in schema:
            _assert_annotation_matches(item_args[0], schema["items"], f"{context}[]")
    elif isinstance(base, type) and issubclass(base, BaseModel):
        expected_type = "object"
        _assert_model_matches_schema(base, schema)
    else:
        raise AssertionError(f"{context} 使用了测试未支持的注解：{annotation!r}")
    if origin is not typing.Literal:
        assert "enum" not in schema, f"{context} 契约有 enum，但模型未使用 Literal"
    assert oa_type == expected_type, (
        f"{context} 类型不一致：模型 {expected_type}，契约 {oa_type}"
    )


def _assert_model_matches_schema(model: type[BaseModel], schema: dict) -> None:
    properties = schema.get("properties", {})
    assert set(model.model_fields) == set(properties), (
        f"{model.__name__} 字段集合与契约不一致："
        f"模型 {sorted(model.model_fields)}，契约 {sorted(properties)}"
    )
    required = set(schema.get("required", []))
    for name, field in model.model_fields.items():
        prop = properties[name]
        assert field.is_required() == (name in required), (
            f"{model.__name__}.{name} 必填性不一致："
            f"模型 {field.is_required()}，契约 {name in required}"
        )
        context = f"{model.__name__}.{name}"
        _assert_annotation_matches(field.annotation, prop, context)
        constraints = _pydantic_constraints(field)
        base_annotation, _ = _split_nullable(field.annotation)
        for key in (
            "minLength",
            "maxLength",
            "minimum",
            "maximum",
            "exclusiveMinimum",
            "exclusiveMaximum",
        ):
            if base_annotation is datetime and key == "minLength":
                continue
            assert constraints.get(key) == prop.get(key), (
                f"{context} 约束 {key} 不一致："
                f"模型 {constraints.get(key)!r}，契约 {prop.get(key)!r}"
            )


def _request_schema(spec: dict, path: str, method: str) -> dict:
    return spec["paths"][path][method]["requestBody"]["content"]["application/json"]["schema"]


def _response_data_schema(spec: dict, path: str, method: str) -> dict:
    op = spec["paths"][path][method]
    success_codes = [code for code in op["responses"] if code.startswith("2")]
    assert len(success_codes) == 1, f"{method.upper()} {path} 成功状态码不唯一：{success_codes}"
    content = op["responses"][success_codes[0]]["content"]
    schema = next(iter(content.values()))["schema"]
    return schema["properties"]["data"]


def test_phase_b_api_csv_matches_openapi():
    """API.csv 中首次阶段=B 的 12 个操作都在 openapi 中存在且成功状态码唯一。"""
    spec = _openapi_spec()
    endpoints = _phase_b_endpoints()
    assert len(endpoints) == 12, endpoints
    assert len(set(endpoints)) == 12
    for method, path in endpoints:
        assert path in spec["paths"], f"openapi 缺少路径：{path}"
        assert method in spec["paths"][path], f"openapi 缺少操作：{method.upper()} {path}"
        op = spec["paths"][path][method]
        assert op.get("x-phase") == "B", f"{method.upper()} {path} x-phase 不是 B"
        success_codes = [code for code in op["responses"] if code.startswith("2")]
        assert len(success_codes) == 1, (method, path, success_codes)


def test_phase_b_request_models_match_openapi_schema():
    from app.schemas.collaboration import (
        ActionReviewRequest,
        CapacitySnapshotRequest,
        DefinitionDraftRequest,
        DefinitionVersionRequest,
        ModelBindingRequest,
        ResolveIssueRequest,
        SaveTemplateRequest,
    )

    specs = (
        (DefinitionDraftRequest, "/api/v1/projects/{p}/agent-definitions/drafts", "post"),
        (DefinitionVersionRequest, "/api/v1/projects/{p}/agent-definitions/{d}/versions", "post"),
        (SaveTemplateRequest, "/api/v1/campaigns/{c}/members/{m}/save-template", "post"),
        (ResolveIssueRequest, "/api/v1/campaigns/{c}/issues/{i}/resolutions", "post"),
        (ModelBindingRequest, "/api/v1/projects/{p}/model-bindings", "post"),
        (CapacitySnapshotRequest, "/api/v1/campaigns/{c}/capacity-snapshots", "post"),
        (ActionReviewRequest, "/api/v1/campaigns/{c}/action-reviews", "post"),
    )
    assert len(specs) == 7
    spec = _openapi_spec()
    for model, path, method in specs:
        _assert_model_matches_schema(model, _request_schema(spec, path, method))


def test_phase_b_get_response_models_match_openapi_schema():
    from app.schemas.collaboration import (
        BranchesResponse,
        ModelUsageResponse,
        PlanDeltaResponse,
        ReviewsResponse,
        TurnResponse,
    )

    specs = (
        (BranchesResponse, "/api/v1/campaigns/{c}/branches", "get"),
        (TurnResponse, "/api/v1/campaigns/{c}/threads/{t}/turns/{turn}", "get"),
        (ReviewsResponse, "/api/v1/campaigns/{c}/reviews/{v}", "get"),
        (PlanDeltaResponse, "/api/v1/campaigns/{c}/plan-deltas/{id}", "get"),
        (ModelUsageResponse, "/api/v1/projects/{p}/model-usage", "get"),
    )
    assert len(specs) == 5
    spec = _openapi_spec()
    for model, path, method in specs:
        _assert_model_matches_schema(model, _response_data_schema(spec, path, method))


def test_phase_b_router_matches_openapi():
    """collaboration.router 的 12 条路由路径/方法/成功状态码与 openapi 一致。"""
    from app.api.v1.collaboration import router

    spec = _openapi_spec()
    routes: dict[tuple[str, str], int] = {}
    for route in router.routes:
        if not isinstance(route, APIRoute):
            continue
        for method in route.methods:
            routes[(method.lower(), route.path)] = route.status_code or 200

    endpoints = _phase_b_endpoints()
    assert len(routes) == len(endpoints) == 12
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


def test_phase_b_models_match_migration_columns():
    from app.models.collaboration import (
        AgentDelegation,
        AgentDelivery,
        AgentWaitpoint,
        BranchDependency,
        PlanDelta,
        ReviewIssue,
        WaitMember,
    )

    module = _load_phase_b_migration()
    mapping = {
        BranchDependency: "branch_dependencies",
        AgentDelegation: "agent_delegations",
        AgentDelivery: "agent_deliveries",
        AgentWaitpoint: "agent_waitpoints",
        WaitMember: "wait_members",
        ReviewIssue: "review_issues",
        PlanDelta: "plan_deltas",
    }
    assert set(module.TABLE_NAMES) == set(mapping.values())
    for model, table_name in mapping.items():
        model_columns = {column.name for column in model.__table__.columns}
        expected_columns = set(module.EXPECTED_COLUMNS[table_name])
        assert model_columns == expected_columns, (
            f"{table_name} 列集合不一致：模型 {sorted(model_columns)}，"
            f"迁移 {sorted(expected_columns)}"
        )


def test_research_branch_has_phase_b_extension_columns():
    from app.models.campaigns import ResearchBranch

    module = _load_phase_b_migration()
    columns = {column.name for column in ResearchBranch.__table__.columns}
    expected_extensions = {"controller", "paused", "required", "input_digest", "route_state"}
    assert set(module.BRANCH_EXTENSION_COLUMNS) == expected_extensions
    assert expected_extensions <= columns
    assert "control_epoch" in columns


def _generated_phase_b_openapi() -> dict:
    from app.api.v1.collaboration import router

    app = FastAPI()
    app.include_router(router, prefix="/api/v1")
    return app.openapi()


def _resolve_ref(spec: dict, schema: dict) -> dict:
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


def _canonical_schema(spec: dict, schema: dict) -> dict:
    resolved = _resolve_ref(spec, schema)
    canonical: dict[str, typing.Any] = {}
    for key in ("type", "format", "enum", "minimum", "maximum", "minLength", "maxLength"):
        if key in resolved:
            value = resolved[key]
            if key in {"minimum", "maximum"}:
                value = _normalize_bound(value)
            canonical[key] = value
    if "properties" in resolved:
        canonical["properties"] = {
            name: _canonical_schema(spec, prop)
            for name, prop in resolved["properties"].items()
        }
    if "required" in resolved:
        canonical["required"] = sorted(resolved["required"])
    if "items" in resolved:
        item = _canonical_schema(spec, resolved["items"])
        if item.get("type") == "string":
            item.pop("minLength", None)
            item.pop("maxLength", None)
        canonical["items"] = item
    return canonical


def test_generated_openapi_matches_contract_for_phase_b():
    """用 FastAPI 实际生成的 OpenAPI 与契约逐项比对 12 个 B 端点。"""
    contract = _openapi_spec()
    generated = _generated_phase_b_openapi()
    for method, path in _phase_b_endpoints():
        assert path in generated["paths"], f"生成 OpenAPI 缺少路径：{path}"
        assert method in generated["paths"][path], f"生成 OpenAPI 缺少操作：{method} {path}"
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

        g_header_params = {param["name"]: param for param in g_params if param["in"] == "header"}
        for param in c_params:
            if param["in"] != "header":
                continue
            generated_schema = g_header_params[param["name"]]["schema"]
            assert generated_schema.get("type") == "string"
            assert generated_schema.get("minLength") == 1

        g_query_params = {param["name"]: param for param in g_params if param["in"] == "query"}
        for param in c_params:
            if param["in"] != "query":
                continue
            schema = g_query_params[param["name"]]["schema"]
            types_ = [schema.get("type")] + [
                branch.get("type") for branch in schema.get("anyOf", [])
            ]
            assert "string" in types_, schema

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


def test_phase_b_required_headers_are_enforced():
    from fastapi.testclient import TestClient

    from app.api.v1.collaboration import router

    app = FastAPI()
    app.include_router(router, prefix="/api/v1")
    client = TestClient(app)
    drafts_url = "/api/v1/projects/P1/agent-definitions/drafts"
    draft_body = {"instructions": "整理证据", "base_role": "lead"}
    assert client.post(drafts_url, json=draft_body).status_code == 422
    assert (
        client.post(
            drafts_url,
            json=draft_body,
            headers={"X-Idempotency-Key": "idem-1"},
        ).status_code
        == 501
    )

    versions_url = "/api/v1/projects/P1/agent-definitions/D1/versions"
    version_body = {"draft_ref": "D1", "scope": "temporary"}
    assert (
        client.post(
            versions_url,
            json=version_body,
            headers={"X-Idempotency-Key": "idem-2"},
        ).status_code
        == 422
    )
    assert (
        client.post(
            versions_url,
            json=version_body,
            headers={"X-Idempotency-Key": "idem-2", "If-Match": '"etag-1"'},
        ).status_code
        == 501
    )

    binding_url = "/api/v1/projects/P1/model-bindings"
    binding_body = {
        "subject_ref": "role:lead",
        "preference": "deployment-1",
        "fallback": ["deployment-2"],
        "policy_version": 1,
    }
    assert (
        client.post(
            binding_url,
            json=binding_body,
            headers={"X-Idempotency-Key": "idem-3"},
        ).status_code
        == 422
    )


def test_capacity_snapshot_expires_at_rfc3339_validation():
    from pydantic import ValidationError

    from app.schemas.collaboration import CapacitySnapshotRequest

    payload = {"expected_revision": 1, "source_ref": "S1", "slots": 2}
    for valid in (
        "2026-12-31T00:00:00Z",
        "2026-12-31T08:00:00+08:00",
        "2026-12-31T08:00:00.123Z",
    ):
        model = CapacitySnapshotRequest(**payload, expires_at=valid)
        assert isinstance(model.expires_at, datetime)
        assert model.expires_at.tzinfo is not None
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
        "2026-12-31T00:00:00-24:00",
        "2026-12-31T00:00:00+0000",
    ):
        with pytest.raises(ValidationError):
            CapacitySnapshotRequest(**payload, expires_at=invalid)


def test_phase_b_request_models_forbid_unknown_fields():
    from pydantic import ValidationError

    from app.schemas.collaboration import (
        ActionReviewRequest,
        CapacitySnapshotRequest,
        DefinitionDraftRequest,
        DefinitionVersionRequest,
        ModelBindingRequest,
        ResolveIssueRequest,
        SaveTemplateRequest,
    )

    cases = (
        (DefinitionDraftRequest, {"instructions": "x", "base_role": "lead"}),
        (DefinitionVersionRequest, {"draft_ref": "D1", "scope": "temporary"}),
        (
            SaveTemplateRequest,
            {"expected_revision": 1, "expected_roster_version": 0, "name": "tpl"},
        ),
        (
            ResolveIssueRequest,
            {"expected_revision": 1, "evidence_refs": ["e1"], "reason": "理由"},
        ),
        (
            ModelBindingRequest,
            {
                "subject_ref": "role:lead",
                "preference": "d1",
                "fallback": ["d2"],
                "policy_version": 1,
            },
        ),
        (
            CapacitySnapshotRequest,
            {
                "expected_revision": 1,
                "source_ref": "S1",
                "slots": 2,
                "expires_at": "2026-12-31T00:00:00Z",
            },
        ),
        (
            ActionReviewRequest,
            {
                "expected_revision": 1,
                "options": ["a"],
                "selected": "a",
                "cost_bound_ref": "c1",
                "impact_refs": ["e1"],
                "reason": "理由",
            },
        ),
    )
    assert len(cases) == 7
    for model, payload in cases:
        assert model.model_config.get("extra") == "forbid"
        assert model(**payload) is not None
        with pytest.raises(ValidationError):
            model(**payload, unexpected_field="x")


def test_phase_b_request_validation_rejects_bad_body_before_route():
    from fastapi.testclient import TestClient

    from app.api.v1.collaboration import router

    app = FastAPI()
    app.include_router(router, prefix="/api/v1")
    client = TestClient(app)
    drafts_url = "/api/v1/projects/P1/agent-definitions/drafts"
    draft_body = {"instructions": "整理证据", "base_role": "lead"}
    response = client.post(
        drafts_url,
        json={**draft_body, "extra_field": True},
        headers={"X-Idempotency-Key": "k-extra"},
    )
    assert response.status_code == 422
    response = client.post(
        drafts_url,
        json=draft_body,
        headers={"X-Idempotency-Key": "k-valid"},
    )
    assert response.status_code == 501

    capacity_url = "/api/v1/campaigns/C1/capacity-snapshots"
    for bad_expires in (
        1767225600,
        1767225600.0,
        "2026-12-31T00:00:00",
        "bad-time",
        "2026-12-31T00:00:00+00:60",
        "2026-12-31T00:00:00+01:99",
        "2026-12-31T00:00:00+24:00",
        "2026-12-31T00:00:00+0000",
    ):
        response = client.post(
            capacity_url,
            json={
                "expected_revision": 1,
                "source_ref": "S1",
                "slots": 2,
                "expires_at": bad_expires,
            },
            headers={"X-Idempotency-Key": "k-bad-time"},
        )
        assert response.status_code == 422, (bad_expires, response.text)
    for good_expires in (
        "2026-12-31T00:00:00Z",
        "2026-12-31T08:00:00+08:00",
        "2026-12-31T09:30:00-05:30",
    ):
        response = client.post(
            capacity_url,
            json={
                "expected_revision": 1,
                "source_ref": "S1",
                "slots": 2,
                "expires_at": good_expires,
            },
            headers={"X-Idempotency-Key": "k-good-time"},
        )
        assert response.status_code == 501, response.text


def test_dto_fields_cover_collaboration_model_columns():
    from app.models.collaboration import (
        AgentDelegation,
        AgentWaitpoint,
        PlanDelta,
        ReviewIssue,
        WaitMember,
    )
    from app.services.campaigns.delegations import DelegationInput
    from app.services.campaigns.iteration import PlanDeltaDraft
    from app.services.campaigns.waitpoints import WaitRegistration
    from app.services.evidence.reviews import ReviewIssueDraft, ReviewIssueRecord

    def _columns(model: type) -> set[str]:
        return {column.name for column in model.__table__.columns}

    delegation_map = {
        "campaign_id": "campaign_id",
        "parent_turn": "source_turn",
        "role": "role",
        "role_version": "role_version",
        "question": "question",
        "question_digest": "question_digest",
        "input_digest": "input_digest",
        "input_refs": "input_refs",
        "allowed_actions": "allowed_actions",
        "scope_ref": "scope_ref",
        "deliverable": "deliverable",
        "revision": "revision",
        "cycle": "cycle",
        "branch_id": "branch_id",
        "control_epoch": "control_epoch",
        "target_thread": "target_thread",
        "deadline": "deadline",
        "grant_ref": "grant_ref",
        "attempt": "attempt",
    }
    dto_fields = {field.name for field in dataclasses.fields(DelegationInput)}
    assert set(delegation_map) == dto_fields
    assert set(delegation_map.values()) <= _columns(AgentDelegation)
    assert AgentDelegation.__table__.columns["target_thread"].nullable is True

    waitpoint_map = {
        "thread_id": ("agent_waitpoints", "thread_id"),
        "turn": ("agent_waitpoints", "turn"),
        "generation": ("agent_waitpoints", "generation"),
        "policy": ("agent_waitpoints", "policy"),
        "quorum": ("agent_waitpoints", "quorum"),
        "deadline": ("agent_waitpoints", "deadline"),
        "members": ("wait_members", "task"),
    }
    wait_dto_fields = {field.name for field in dataclasses.fields(WaitRegistration)}
    assert set(waitpoint_map) == wait_dto_fields
    assert {column for table_name, column in waitpoint_map.values() if table_name == "agent_waitpoints"} <= _columns(AgentWaitpoint)
    assert waitpoint_map["members"][1] in _columns(WaitMember)

    delta_map = {field.name: field.name for field in dataclasses.fields(PlanDeltaDraft)}
    assert set(delta_map.values()) <= _columns(PlanDelta)

    issue_draft_map = {field.name: field.name for field in dataclasses.fields(ReviewIssueDraft)}
    assert set(issue_draft_map.values()) <= _columns(ReviewIssue)

    record_map = {
        "issue_id": "id",
        "campaign_id": "campaign_id",
        "recommendation_version": "recommendation_version",
        "evidence_snapshot_id": "evidence_snapshot_id",
        "candidate_ref": "candidate_ref",
        "kind": "kind",
        "blocking_scope": "blocking_scope",
        "refs": "refs",
        "resolution": "resolution_ref",
        "resolution_ref": "resolution_ref",
        "status": "status",
    }
    record_fields = {field.name for field in dataclasses.fields(ReviewIssueRecord)}
    assert set(record_map) == record_fields
    assert set(record_map.values()) <= _columns(ReviewIssue)


def test_phase_b_ownership_model_matches_migration_columns():
    from app.models.collaboration import ArchV2TableOwnership

    module = _load_phase_b_migration()
    assert module.OWNERSHIP_TABLE == ArchV2TableOwnership.__tablename__
    assert {column.name for column in ArchV2TableOwnership.__table__.columns} == set(
        module.OWNERSHIP_EXPECTED_COLUMNS
    )


def test_plan_delta_card_distinguishes_unavailable_from_empty():
    source = PLAN_DELTA_CARD.read_text(encoding="utf-8")
    assert "gaps: () => []" not in source
    assert "invalidatedRefs: () => []" not in source
    assert "暂无缺口" not in source
    assert "未提供" in source
    assert "gaps === undefined || gaps === null" in source
    assert "invalidatedRefs === undefined || invalidatedRefs === null" in source
    assert "gaps.length === 0" in source
    assert "invalidatedRefs.length === 0" in source
