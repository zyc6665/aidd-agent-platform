"""守护：工具目录（packages/tool-catalog）与后端 seeding / 迁移定义保持一致。

三件事必须同时成立，否则「目录是单一真源」只是口号：

1. 仓库源文件 ``packages/tool-catalog/catalog.yaml`` 与镜像副本
   ``apps/api/app/data/tool_catalog.yaml`` 逐字节一致；
2. seeding 暴露的 ``REQUIRED_TOOL_SLUGS`` / ``TOOL_TIMEOUT_MINUTES`` 完全由目录投影而来
   （顺序、取值都不能漂移）；
3. 目录里的展示名与迁移里的 ``name`` 一致——改名时两边都要动，否则前端会显示旧名字。
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
BACKEND_ROOT = REPO_ROOT / "apps" / "api"
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from app.services import platform_tool_seeding as seeding  # noqa: E402
from app.services.tool_catalog import (  # noqa: E402
    ENV_CATALOG_PATH,
    ToolCatalogError,
    load_tool_catalog,
)

SYNC_SCRIPT = REPO_ROOT / "packages" / "tool-catalog" / "scripts" / "sync_catalog.py"
SOURCE = REPO_ROOT / "packages" / "tool-catalog" / "catalog.yaml"
BUNDLED = BACKEND_ROOT / "app" / "data" / "tool_catalog.yaml"


def test_bundled_copy_is_up_to_date() -> None:
    result = subprocess.run(
        [sys.executable, str(SYNC_SCRIPT), "--check"],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr or result.stdout


def test_seeding_constants_are_projected_from_catalog() -> None:
    entries = load_tool_catalog(SOURCE)

    assert seeding.REQUIRED_TOOL_SLUGS == tuple(entry.slug for entry in entries)
    assert seeding.TOOL_TIMEOUT_MINUTES == {
        entry.slug: entry.timeout_minutes for entry in entries
    }


def test_catalog_names_match_migration_specs() -> None:
    entries = load_tool_catalog(SOURCE)
    specs = {spec.slug: spec for spec in seeding.build_platform_tool_specs()}

    assert set(specs) == {entry.slug for entry in entries}
    for entry in entries:
        assert specs[entry.slug].name == entry.name, (
            f"{entry.slug} 的展示名在 catalog.yaml 与迁移里不一致："
            f"{entry.name!r} != {specs[entry.slug].name!r}"
        )
        assert seeding.timeout_minutes_for(entry.slug) == entry.timeout_minutes


def test_env_var_overrides_catalog_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    custom = tmp_path / "catalog.yaml"
    custom.write_text(
        yaml.safe_dump(
            {
                "version": 1,
                "tools": [
                    {
                        "slug": "custom-tool",
                        "name": "自定义工具",
                        "timeout_minutes": 15,
                    }
                ],
            },
            allow_unicode=True,
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv(ENV_CATALOG_PATH, str(custom))

    entries = load_tool_catalog()
    assert [entry.slug for entry in entries] == ["custom-tool"]
    assert entries[0].timeout_minutes == 15
    assert entries[0].category == "model"
    assert entries[0].gpu_required is True


@pytest.mark.parametrize(
    "payload, message",
    [
        ({"tools": []}, "非空"),
        ({"tools": [{"slug": "a", "name": "A"}]}, "缺少字段"),
        (
            {"tools": [{"slug": "a", "name": "A", "timeout_minutes": 0}]},
            "正整数",
        ),
        (
            {
                "tools": [
                    {"slug": "a", "name": "A", "timeout_minutes": 1},
                    {"slug": "a", "name": "B", "timeout_minutes": 1},
                ]
            },
            "重复",
        ),
    ],
)
def test_invalid_catalog_is_rejected(
    tmp_path: Path, payload: dict, message: str
) -> None:
    bad = tmp_path / "bad.yaml"
    bad.write_text(yaml.safe_dump(payload, allow_unicode=True), encoding="utf-8")

    with pytest.raises(ToolCatalogError, match=message):
        load_tool_catalog(bad)
