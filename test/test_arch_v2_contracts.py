"""AIDD v2.0 架构设计契约一致性守护（Wave 0）。

把「openapi ↔ API.csv 操作集合」「示例 ↔ schema」「manifest 计数」「响应字段与成功
状态码 ↔ 后端模型/前端类型」做成自动测试，确保 packages/contracts/arch-v2 与 v2.0
契约、实现骨架保持一致。对应设计文档 §7 契约层。
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import re
import sys
from pathlib import Path

from fastapi.routing import APIRoute

ROOT = Path(__file__).resolve().parents[1]
CONTRACTS_DIR = ROOT / "packages" / "contracts" / "arch-v2"
CHECKER = ROOT / "scripts" / "check_arch_design_consistency.py"
FRONTEND_API = ROOT / "apps" / "web" / "src" / "api" / "campaigns.ts"
METHODS = {"get", "post", "put", "patch", "delete", "head", "options"}

#: A 阶段 11 个主干端点（方法、openapi 完整路径）。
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


def _load_checker():
    spec = importlib.util.spec_from_file_location("check_arch_design_consistency", CHECKER)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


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


def test_campaign_response_fields_match_openapi():
    """后端 Pydantic 响应模型字段集合与 openapi data 字段集合一致。"""
    from app.schemas.campaigns import (
        CampaignBudget,
        CampaignCreateResponse,
        CampaignStateResponse,
    )

    spec = _openapi_spec()
    create_data = _success_data_schema(spec, "/api/v1/projects/{p}/campaigns", "post")
    state_data = _success_data_schema(spec, "/api/v1/campaigns/{c}", "get")

    assert set(CampaignCreateResponse.model_fields) == set(create_data["properties"])
    assert set(CampaignStateResponse.model_fields) == set(state_data["properties"])
    assert "thread_id" in CampaignCreateResponse.model_fields
    assert "main_thread_id" not in CampaignCreateResponse.model_fields
    assert "recommendation_version" in CampaignStateResponse.model_fields
    assert "current_recommendation_ref" not in CampaignStateResponse.model_fields

    budget_properties = state_data["properties"]["budget"]["properties"]
    assert set(CampaignBudget.model_fields) == set(budget_properties)


def test_frontend_campaign_state_matches_openapi():
    """前端 CampaignState 对齐契约：budget 对象 + recommendation_version，无旧引用字段。"""
    source = FRONTEND_API.read_text(encoding="utf-8")
    match = re.search(r"export interface CampaignState\b[^{]*\{(.*?)\n\}", source, re.S)
    assert match is not None, "未找到前端 CampaignState 接口"
    body = match.group(1)
    assert "recommendation_version" in body
    assert "budget" in body
    assert "current_recommendation_ref" not in body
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
