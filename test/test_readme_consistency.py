"""README 是仓库门面，必须一直与实际结构保持一致。

这些断言锁的不是文案风格，而是几条关键事实：品牌定位、可复制的命令、
真实的目录结构、分支模型与有效文档链接。
"""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
README = ROOT / "README.md"

LINK_PATTERN = re.compile(r"\[[^\]]*\]\(\s*([^)\s]+)(?:\s+\"[^\"]*\")?\s*\)")


def _readme_text() -> str:
    return README.read_text(encoding="utf-8")


def test_readme_declares_platform_scope() -> None:
    """平台仓的定位必须写清楚，避免被当成交付仓或产品线副本。"""
    text = _readme_text()

    assert "AIPhaMedX" in text
    assert "独立仓" in text


def test_readme_has_no_legacy_client_references() -> None:
    """自有独立仓门面不应残留历史客户/交付仓标识。"""
    text = _readme_text()

    for legacy in ("cnpharm-aidd", "中国医药", "先声"):
        assert legacy not in text, f"README 仍残留历史标识：{legacy}"


def test_readme_quickstart_commands_stay_runnable() -> None:
    """新成员按 README 敲命令必须能跑通，命令改动要同步。"""
    text = _readme_text()

    for command in (
        "pip install -r requirements-dev.txt",
        "python -m flake8 apps/api/app --select F401",
        "python -m pytest test/ -v",
        "docker compose -f deploy/compose/docker-compose.dev.yml up -d",
    ):
        assert command in text, f"README 缺少可直接复制的基础命令：{command}"


def test_readme_directory_tree_matches_repository_layout() -> None:
    """目录树不能写成想象的样子——提到的目录必须真实存在。"""
    text = _readme_text()

    for directory in ("apps", "deploy", "docs", "test", "example"):
        assert f"{directory}/" in text, f"README 目录树缺少 {directory}/"
        assert (ROOT / directory).is_dir(), f"README 提到的 {directory}/ 在仓库中不存在"

    for app_dir in ("apps/api", "apps/web"):
        assert app_dir in text, f"README 目录树缺少 {app_dir}"
        assert (ROOT / app_dir).is_dir(), f"README 提到的 {app_dir} 在仓库中不存在"


def test_readme_documents_branch_model() -> None:
    """分支模型是协作前提，主干名与提交规范要在门面上出现。"""
    text = _readme_text()

    assert "`main`" in text
    assert "`feature/*`" in text
    assert "Conventional Commits" in text


def test_readme_links_all_exist() -> None:
    """README 里的相对链接必须指向真实文件，避免新成员点开是 404。"""
    missing: list[str] = []

    for target in LINK_PATTERN.findall(_readme_text()):
        target = target.strip("<>")
        if target.startswith(("http://", "https://", "mailto:", "tel:", "#")):
            continue
        path_part = target.split("#", 1)[0]
        if not path_part:
            continue
        if not (ROOT / path_part).exists():
            missing.append(target)

    assert missing == []


def test_readme_does_not_regress_into_product_line_copy() -> None:
    """README 一旦被产品线版本覆盖，交付约束就会静默消失，这里拦住它。"""
    text = _readme_text()

    for forbidden in ("游客模式", "科学计算工具管理平台", "2026-07-29"):
        assert forbidden not in text, f"README 混入了产品线残留内容：{forbidden}"
