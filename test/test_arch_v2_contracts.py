"""AIDD v2.0 架构设计契约一致性守护（Wave 0）。

把「openapi ↔ API.csv 操作集合」「示例 ↔ schema」「manifest 计数」「响应字段/类型/成功
状态码 ↔ 后端模型/前端类型」做成自动测试，确保 packages/contracts/arch-v2 与 v2.0
契约、实现骨架保持一致。对应设计文档 §7 契约层。
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import re
import sys
import types
import typing
from pathlib import Path

from fastapi.routing import APIRoute
from pydantic import BaseModel

ROOT = Path(__file__).resolve().parents[1]
CONTRACTS_DIR = ROOT / "packages" / "contracts" / "arch-v2"
CHECKER = ROOT / "scripts" / "check_arch_design_consistency.py"
OFFLINE_CHECKER = ROOT / "scripts" / "check_offline_compliance.py"
FRONTEND_API = ROOT / "apps" / "web" / "src" / "api" / "campaigns.ts"
METHODS = {"get", "post", "put", "patch", "delete", "head", "options"}

#: A 阶段 11 个主干端点（方法、openapi 完整路径、router 相对路径）。
MAIN_ENDPOINTS: tuple[tuple[str, str, str], ...] = (
    ("post", "/api/v1/projects/{p}/campaigns", "/projects/{p}/campaigns"),
    ("get", "/api/v1/campaigns/{c}", "/campaigns/{c}"),
    ("post", "/api/v1/campaigns/{c}/preview", "/campaigns/{c}/preview"),
    ("post", "/api/v1/campaigns/{c}/authorize", "/campaigns/{c}/authorize"),
    ("post", "/api/v1/campaigns/{c}/threads/{t}/inputs", "/campaigns/{c}/threads/{t}/inputs"),
    ("post", "/api/v1/campaigns/{c}/branches/{b}/commands", "/campaigns/{c}/branches/{b}/commands"),
    ("post", "/api/v1/campaigns/{c}/jobs/{j}/cancel", "/campaigns/{c}/jobs/{j}/cancel"),
    ("post", "/api/v1/campaigns/{c}/revisions", "/campaigns/{c}/revisions"),
    ("get", "/api/v1/campaigns/{c}/events", "/campaigns/{c}/events"),
    ("get", "/api/v1/campaigns/{c}/recommendations/{v}", "/campaigns/{c}/recommendations/{v}"),
    ("post", "/api/v1/campaigns/{c}/handoff-drafts", "/campaigns/{c}/handoff-drafts"),
)

#: 带请求体的 8 个主干端点 ↔ 后端 Pydantic 请求模型。
REQUEST_MODEL_ENDPOINTS: tuple[tuple[str, str, str], ...] = (
    ("CampaignCreateRequest", "/api/v1/projects/{p}/campaigns", "post"),
    ("PreviewRequest", "/api/v1/campaigns/{c}/preview", "post"),
    ("AuthorizeRequest", "/api/v1/campaigns/{c}/authorize", "post"),
    ("ThreadInputRequest", "/api/v1/campaigns/{c}/threads/{t}/inputs", "post"),
    ("BranchCommandRequest", "/api/v1/campaigns/{c}/branches/{b}/commands", "post"),
    ("CancelJobRequest", "/api/v1/campaigns/{c}/jobs/{j}/cancel", "post"),
    ("RevisionRequest", "/api/v1/campaigns/{c}/revisions", "post"),
    ("HandoffDraftRequest", "/api/v1/campaigns/{c}/handoff-drafts", "post"),
)


def _load_checker():
    spec = importlib.util.spec_from_file_location("check_arch_design_consistency", CHECKER)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _load_offline_checker():
    spec = importlib.util.spec_from_file_location("check_offline_compliance", OFFLINE_CHECKER)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    # dataclass 在解析类型时需要能从 sys.modules 找到所属模块。
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _write_minimal_contract(
    root: Path,
    stem: str,
    schema: dict,
    example: dict | None = None,
) -> None:
    """构造最小契约目录（openapi/API.csv 操作一致 + 一份 schema 与可选示例）。"""
    root.mkdir(parents=True, exist_ok=True)
    openapi = {
        "openapi": "3.1.0",
        "info": {"title": "minimal", "version": "1"},
        "paths": {"/x": {"get": {"responses": {"200": {"description": "ok"}}}}},
    }
    (root / "openapi.json").write_text(json.dumps(openapi, ensure_ascii=False), encoding="utf-8")
    (root / "API.csv").write_text("方法,路径\nGET,/x\n", encoding="utf-8")
    (root / f"{stem}.schema.json").write_text(
        json.dumps(schema, ensure_ascii=False), encoding="utf-8"
    )
    if example is not None:
        (root / f"{stem}.example.json").write_text(
            json.dumps(example, ensure_ascii=False), encoding="utf-8"
        )


def _openapi_spec() -> dict:
    return json.loads((CONTRACTS_DIR / "openapi.json").read_text(encoding="utf-8"))


def _success_data_schema(spec: dict, path: str, method: str) -> dict:
    """取单成功状态码响应信封的 data schema；多状态码端点需显式比对。"""
    op = spec["paths"][path][method]
    success_codes = [code for code in op["responses"] if code.startswith("2")]
    assert len(success_codes) == 1, f"{method.upper()} {path} 成功状态码不唯一：{success_codes}"
    content = op["responses"][success_codes[0]]["content"]
    schema = next(iter(content.values()))["schema"]
    return schema["properties"]["data"]


def _schema_type(prop: dict) -> tuple[str, bool]:
    """返回 openapi 基础类型与是否允许 null。"""
    raw = prop.get("type")
    if isinstance(raw, list):
        concrete = [item for item in raw if item != "null"]
        assert len(concrete) == 1, f"无法解析契约类型：{raw}"
        return concrete[0], "null" in raw
    assert isinstance(raw, str), f"契约缺少 type：{prop}"
    return raw, False


def _split_nullable(annotation: typing.Any) -> tuple[typing.Any, bool]:
    """拆开 Optional/Union[X, None]，返回 (基础注解, 是否允许 None)。"""
    origin = typing.get_origin(annotation)
    if origin is typing.Union or origin is types.UnionType:
        args = typing.get_args(annotation)
        non_none = [arg for arg in args if arg is not type(None)]
        if len(non_none) == 1 and len(non_none) < len(args):
            return non_none[0], True
    return annotation, False


def _annotation_kind(
    annotation: typing.Any,
) -> tuple[str, list[str] | None, type[BaseModel] | None]:
    """把 Pydantic 字段基础注解映射为 (openapi 类型, 枚举值, 嵌套模型)。"""
    origin = typing.get_origin(annotation)
    if origin is typing.Literal:
        values = list(typing.get_args(annotation))
        assert all(isinstance(value, str) for value in values)
        return "string", values, None
    if annotation is str:
        return "string", None, None
    if annotation is int:
        return "integer", None, None
    if annotation is float:
        return "number", None, None
    if annotation is bool:
        return "boolean", None, None
    if origin is list or annotation is list:
        return "array", None, None
    if isinstance(annotation, type) and issubclass(annotation, BaseModel):
        return "object", None, annotation
    raise AssertionError(f"测试未支持的字段注解：{annotation!r}")


def _pydantic_constraints(field) -> dict[str, object]:
    """提取 Pydantic Field 约束并映射为 openapi 约束键。"""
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


def _assert_model_matches_schema(model: type[BaseModel], schema: dict) -> None:
    """逐字段比对 Pydantic 模型与 openapi object schema 的字段/必填/类型/约束。"""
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
        base_annotation, allows_none = _split_nullable(field.annotation)
        oa_type, oa_nullable = _schema_type(prop)
        if oa_nullable:
            assert allows_none, f"{model.__name__}.{name} 契约允许 null，但模型不接受 None"
        elif field.is_required() and allows_none:
            raise AssertionError(
                f"{model.__name__}.{name} 必填字段在契约中不可为 null，但模型接受 None"
            )
        expected_type, enum_values, nested_model = _annotation_kind(base_annotation)
        assert oa_type == expected_type, (
            f"{model.__name__}.{name} 类型不一致：模型 {expected_type}，契约 {oa_type}"
        )
        if enum_values is not None:
            assert set(prop.get("enum", [])) == set(enum_values), (
                f"{model.__name__}.{name} 枚举不一致：模型 {enum_values}，契约 {prop.get('enum')}"
            )
        else:
            assert "enum" not in prop, (
                f"{model.__name__}.{name} 契约有 enum，但模型未使用 Literal/枚举"
            )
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
                f"{model.__name__}.{name} 约束 {key} 不一致："
                f"模型 {constraints.get(key)!r}，契约 {prop.get(key)!r}"
            )
        if nested_model is not None:
            _assert_model_matches_schema(nested_model, prop)


def _interface_body(source: str, name: str) -> str:
    match = re.search(rf"export interface {name}\b[^{{]*\{{(.*?)\n\}}", source, re.S)
    assert match is not None, f"未找到前端接口 {name}"
    return match.group(1)


def _contains_key(value: typing.Any, target: str) -> bool:
    if isinstance(value, dict):
        return target in value or any(_contains_key(item, target) for item in value.values())
    if isinstance(value, list):
        return any(_contains_key(item, target) for item in value)
    return False


def test_arch_v2_contracts_dir_is_consistent():
    checker = _load_checker()
    ok, notes, errors = checker.check_dir_as_pkg(CONTRACTS_DIR)
    assert ok, f"契约一致性校验失败：{errors}"
    assert any("53 操作" in n for n in notes), notes


def test_arch_v2_manifest_matches_openapi():
    manifest = json.loads((CONTRACTS_DIR / "manifest.json").read_text(encoding="utf-8"))
    spec = _openapi_spec()
    paths = spec["paths"]
    ops = sum(1 for item in paths.values() if isinstance(item, dict) for m in item if m.lower() in METHODS)
    assert len(paths) == manifest["expected_path_count"] == 51
    assert ops == manifest["expected_operation_count"] == 53


def test_arch_v2_contracts_excludes_online_pilot():
    """联网试点（08_pilot）不得混入内网契约目录。"""
    names = {p.name for p in CONTRACTS_DIR.iterdir()}
    assert "pilot" not in names
    assert "provider.schema.json" not in names


def test_arch_v2_contracts_removed_public_schema_identifiers():
    """契约目录不得残留公网 schema 标识或 $schema 键（满足离线合规）。"""
    offenders: list[str] = []
    for path in sorted(CONTRACTS_DIR.iterdir()):
        if not path.is_file():
            continue
        text = path.read_text(encoding="utf-8", errors="ignore")
        if "json-schema.org" in text:
            offenders.append(f"{path.name} (json-schema.org)")
        if path.suffix == ".json" and _contains_key(json.loads(text), "$schema"):
            offenders.append(f"{path.name} ($schema)")
    assert not offenders, f"契约目录仍含公网 schema 标识：{offenders}"


def test_default_checker_validates_repo_contracts():
    """默认模式必须校验仓库内契约目录，不依赖外部工程包是否存在。"""
    checker = _load_checker()
    targets = checker._iter_targets(argparse.Namespace(package=None, all=False))
    assert CONTRACTS_DIR in targets


def test_checker_explicit_missing_package_fails(tmp_path: Path, monkeypatch) -> None:
    """显式 --package 指向不存在的路径时必须失败（返回非 0），不能静默 SKIP。"""
    checker = _load_checker()
    missing = tmp_path / "not-exist-package.zip"
    monkeypatch.setattr(
        sys,
        "argv",
        ["check_arch_design_consistency.py", "--package", str(missing)],
    )
    assert checker.main() != 0


def test_checker_rejects_invalid_schema_definition(tmp_path: Path):
    """非法 schema（如 minLength: -1）必须被 check_schema 元校验拦截。"""
    checker = _load_checker()
    _write_minimal_contract(
        tmp_path,
        "bad",
        {"type": "object", "properties": {"x": {"type": "string", "minLength": -1}}},
        {"x": "ok"},
    )
    ok, notes, errors = checker.check_dir_as_pkg(tmp_path)
    assert not ok
    assert any("schema" in error and "bad.schema.json" in error for error in errors), errors


def test_checker_rejects_invalid_unreferenced_schema(tmp_path: Path):
    """未被任何示例引用的 schema 同样必须做元校验。"""
    checker = _load_checker()
    _write_minimal_contract(
        tmp_path,
        "orphan",
        {"type": "object", "properties": {"x": {"type": "string", "minLength": -1}}},
    )
    ok, notes, errors = checker.check_dir_as_pkg(tmp_path)
    assert not ok
    assert any("orphan.schema.json" in error for error in errors), errors


def test_checker_accepts_valid_schema_definition(tmp_path: Path):
    """合法 schema 仍应通过一致性校验。"""
    checker = _load_checker()
    _write_minimal_contract(
        tmp_path,
        "good",
        {
            "type": "object",
            "properties": {"x": {"type": "string", "minLength": 1}},
            "required": ["x"],
        },
        {"x": "ok"},
    )
    ok, notes, errors = checker.check_dir_as_pkg(tmp_path)
    assert ok, errors


def test_offline_classifier_blocks_public_schema_declarations():
    """含 $schema 的公网标识必须判为 BLOCKER，其它文档上下文仍为 NOTICE。"""
    checker = _load_offline_checker()
    line = '"$schema": "https://json-schema.org/draft/2020-12/schema"'
    assert checker._classify(Path("parameters.schema.json"), line, "json-schema.org") == "BLOCKER"
    assert (
        checker._classify(
            Path("x.yaml"), "project_url: https://github.com/org/repo", "github.com"
        )
        == "NOTICE"
    )


def test_offline_scan_has_no_blockers():
    """当前仓库离线扫描不得出现阻断级命中。"""
    checker = _load_offline_checker()
    blockers = [finding for finding in checker.scan() if finding.level == "BLOCKER"]
    assert not blockers, [f"{item.path}:{item.lineno} [{item.host}]" for item in blockers]


def test_campaign_request_models_match_openapi_schema():
    """8 个带请求体的主干端点：字段、必填、类型与约束均与 openapi 一致。"""
    from app.schemas import campaigns as campaign_schemas

    spec = _openapi_spec()
    for model_name, path, method in REQUEST_MODEL_ENDPOINTS:
        model = getattr(campaign_schemas, model_name)
        schema = spec["paths"][path][method]["requestBody"]["content"]["application/json"]["schema"]
        _assert_model_matches_schema(model, schema)


def test_campaign_response_models_match_openapi():
    """响应模型字段/required/类型/约束与 openapi data schema 一致。"""
    from app.schemas.campaigns import (
        CampaignBudget,
        CampaignCreateResponse,
        CampaignStateResponse,
    )

    spec = _openapi_spec()
    create_data = _success_data_schema(spec, "/api/v1/projects/{p}/campaigns", "post")
    state_data = _success_data_schema(spec, "/api/v1/campaigns/{c}", "get")

    _assert_model_matches_schema(CampaignCreateResponse, create_data)
    _assert_model_matches_schema(CampaignStateResponse, state_data)

    create_props = create_data["properties"]
    assert create_props["campaign_id"]["type"] == "string"
    assert create_props["campaign_id"]["minLength"] == 1
    assert create_props["thread_id"]["type"] == "string"
    assert create_props["thread_id"]["minLength"] == 1
    assert create_props["revision"]["type"] == "integer"
    assert create_props["revision"]["minimum"] == 0
    assert "thread_id" in CampaignCreateResponse.model_fields
    assert "main_thread_id" not in CampaignCreateResponse.model_fields
    assert set(create_data["required"]) == set(CampaignCreateResponse.model_fields)

    assert "current_recommendation_ref" not in CampaignStateResponse.model_fields
    assert set(state_data["required"]) == set(CampaignStateResponse.model_fields)

    budget_schema = state_data["properties"]["budget"]
    assert _schema_type(budget_schema) == ("object", True)
    _assert_model_matches_schema(CampaignBudget, budget_schema)
    for field_name in ("limit", "reserved", "spent"):
        prop = budget_schema["properties"][field_name]
        assert prop["type"] == "integer"
        assert prop["minimum"] == 0
    assert set(budget_schema["required"]) == set(CampaignBudget.model_fields)

    recommendation_schema = state_data["properties"]["recommendation_version"]
    assert _schema_type(recommendation_schema) == ("integer", True)
    assert recommendation_schema["minimum"] == 0


def test_frontend_campaign_types_match_openapi():
    """前端关键类型与契约对齐：CreateCampaignResult / CampaignBudgetSummary / CampaignState。"""
    source = FRONTEND_API.read_text(encoding="utf-8")

    create_body = _interface_body(source, "CreateCampaignResult")
    assert re.search(r"\bthread_id\s*:\s*string\b", create_body)
    assert "main_thread_id" not in create_body

    budget_body = _interface_body(source, "CampaignBudgetSummary")
    for field_name in ("limit", "reserved", "spent"):
        assert re.search(rf"\b{field_name}\s*:\s*number\b", budget_body), (
            f"CampaignBudgetSummary 缺少 {field_name}: number"
        )

    state_body = _interface_body(source, "CampaignState")
    assert re.search(r"\brecommendation_version\s*:\s*number\s*\|\s*null\b", state_body)
    assert re.search(r"\bbudget\s*:\s*CampaignBudgetSummary\s*\|\s*null\b", state_body)
    assert "current_recommendation_ref" not in state_body
    assert "current_recommendation_ref" not in source


def test_campaign_router_status_codes_match_openapi():
    """11 个主干端点的路由成功状态码与 openapi 成功响应码对齐。"""
    from app.api.v1.campaigns import router

    spec = _openapi_spec()
    route_status: dict[tuple[str, str], int] = {}
    for route in router.routes:
        if not isinstance(route, APIRoute):
            continue
        for method in route.methods:
            route_status[(route.path, method.lower())] = route.status_code or 200

    for method, openapi_path, router_path in MAIN_ENDPOINTS:
        assert (router_path, method) in route_status, f"路由缺失：{method.upper()} {router_path}"
        success_codes = {
            int(code)
            for code in spec["paths"][openapi_path][method]["responses"]
            if code.startswith("2")
        }
        actual = route_status[(router_path, method)]
        assert actual in success_codes, (
            f"{method.upper()} {openapi_path} 状态码漂移：路由 {actual}，契约 {sorted(success_codes)}"
        )
