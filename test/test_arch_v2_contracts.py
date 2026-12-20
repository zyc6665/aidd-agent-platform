"""AIDD v2.0 架构设计契约一致性守护（Wave 0）。

把「openapi ↔ API.csv 操作集合」「示例 ↔ schema」「manifest 计数」做成自动测试，
确保 packages/contracts/arch-v2 与 v2.0 工程包保持一致。对应设计文档 §7 契约层。
"""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CONTRACTS_DIR = ROOT / "packages" / "contracts" / "arch-v2"
CHECKER = ROOT / "scripts" / "check_arch_design_consistency.py"
METHODS = {"get", "post", "put", "patch", "delete", "head", "options"}


def _load_checker():
    spec = importlib.util.spec_from_file_location("check_arch_design_consistency", CHECKER)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_arch_v2_contracts_dir_is_consistent():
    checker = _load_checker()
    ok, notes, errors = checker.check_dir_as_pkg(CONTRACTS_DIR)
    assert ok, f"契约一致性校验失败：{errors}"
    assert any("53 操作" in n for n in notes), notes


def test_arch_v2_manifest_matches_openapi():
    manifest = json.loads((CONTRACTS_DIR / "manifest.json").read_text(encoding="utf-8"))
    spec = json.loads((CONTRACTS_DIR / "openapi.json").read_text(encoding="utf-8"))
    paths = spec["paths"]
    ops = sum(1 for item in paths.values() if isinstance(item, dict) for m in item if m.lower() in METHODS)
    assert len(paths) == manifest["expected_path_count"] == 51
    assert ops == manifest["expected_operation_count"] == 53


def test_arch_v2_contracts_excludes_online_pilot():
    """联网试点（08_pilot）不得混入内网契约目录。"""
    names = {p.name for p in CONTRACTS_DIR.iterdir()}
    assert "pilot" not in names
    assert "provider.schema.json" not in names
