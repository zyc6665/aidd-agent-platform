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
import importlib.util
import io
import json
import sys
import types
import typing
from pathlib import Path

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
        for key in (
            "minLength",
            "maxLength",
            "minimum",
            "maximum",
            "exclusiveMinimum",
            "exclusiveMaximum",
        ):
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
