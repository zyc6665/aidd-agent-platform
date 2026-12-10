# apps/api/app/services/tool_catalog.py
"""平台工具目录（``packages/tool-catalog/catalog.yaml``）的运行时读取器。

为什么需要这个模块
==================
平台必备工具的清单原先硬编码在 :mod:`app.services.platform_tool_seeding` 的
``REQUIRED_TOOL_SLUGS`` 与 ``TOOL_TIMEOUT_MINUTES`` 两个常量里。P2 把清单抽到
``packages/tool-catalog/catalog.yaml``，让「有哪些工具、叫什么、用什么时限」成为
可被前端、文档、运维脚本共同消费的声明式数据；工具 manifest（镜像 digest、参数
schema、版本）仍由 alembic 迁移定义，**不在目录里复制**，避免两处漂移。

镜像内副本
==========
后端镜像的构建上下文是 ``apps/api``（见 ``deploy/compose/*.yml``），读不到仓库根
的 ``packages/``。因此目录有一份生成副本 ``app/data/tool_catalog.yaml`` 随镜像打包，
由 ``packages/tool-catalog/scripts/sync_catalog.py`` 同步，``test/test_tool_catalog_parity.py``
守护两者一致。

解析顺序
========
1. 环境变量 ``TOOL_CATALOG_PATH``（部署时可指向挂载的目录文件）；
2. 仓库根的 ``packages/tool-catalog/catalog.yaml``（本地开发 / 测试）；
3. ``app/data/tool_catalog.yaml``（镜像内副本）。

三者都找不到时抛 :class:`ToolCatalogError`，而不是回退到硬编码清单——静默回退会
让「改了目录却没生效」变成难以察觉的线上问题。
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any

import yaml

# apps/api/app/services/tool_catalog.py -> parents[0]=services, [1]=app, [2]=api, [3]=apps, [4]=仓库根
_REPO_ROOT = Path(__file__).resolve().parents[4]
_REPO_CATALOG = _REPO_ROOT / "packages" / "tool-catalog" / "catalog.yaml"
_BUNDLED_CATALOG = Path(__file__).resolve().parents[1] / "data" / "tool_catalog.yaml"

ENV_CATALOG_PATH = "TOOL_CATALOG_PATH"

_REQUIRED_KEYS = ("slug", "name", "timeout_minutes")

class ToolCatalogError(RuntimeError):
    """目录缺失或格式非法。"""


@dataclass(frozen=True)
class ToolCatalogEntry:
    """目录中的一条工具记录。"""

    slug: str
    name: str
    timeout_minutes: int
    category: str = "model"
    gpu_required: bool = True


def resolve_catalog_path() -> Path:
    """按「环境变量 → 仓库源文件 → 镜像副本」的顺序定位目录文件。"""
    env_path = os.environ.get(ENV_CATALOG_PATH)
    candidates = [Path(env_path)] if env_path else []
    candidates.extend([_REPO_CATALOG, _BUNDLED_CATALOG])
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    searched = ", ".join(str(item) for item in candidates)
    raise ToolCatalogError(f"找不到工具目录文件，已尝试: {searched}")


def _parse_entry(raw: Any, index: int) -> ToolCatalogEntry:
    if not isinstance(raw, dict):
        raise ToolCatalogError(f"tools[{index}] 必须是映射，实际是 {type(raw).__name__}")
    missing = [
        key
        for key in _REQUIRED_KEYS
        if key not in raw or (key != "timeout_minutes" and not raw.get(key))
    ]
    if missing:
        raise ToolCatalogError(f"tools[{index}] 缺少字段: {missing}")

    timeout = raw["timeout_minutes"]
    if isinstance(timeout, bool) or not isinstance(timeout, int) or timeout <= 0:
        raise ToolCatalogError(
            f"tools[{index}].timeout_minutes 必须是正整数，实际是 {timeout!r}"
        )

    return ToolCatalogEntry(
        slug=str(raw["slug"]),
        name=str(raw["name"]),
        timeout_minutes=timeout,
        category=str(raw.get("category", "model")),
        gpu_required=bool(raw.get("gpu_required", True)),
    )


def load_tool_catalog(path: Path | str | None = None) -> tuple[ToolCatalogEntry, ...]:
    """读取并校验工具目录，返回按文件顺序排列的条目。"""
    catalog_path = Path(path) if path is not None else resolve_catalog_path()
    try:
        payload = yaml.safe_load(catalog_path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:  # pragma: no cover - resolve 已先判存在
        raise ToolCatalogError(f"工具目录不存在: {catalog_path}") from exc

    if not isinstance(payload, dict):
        raise ToolCatalogError(f"工具目录根节点必须是映射: {catalog_path}")
    raw_tools = payload.get("tools")
    if not isinstance(raw_tools, list) or not raw_tools:
        raise ToolCatalogError(f"工具目录缺少非空的 tools 列表: {catalog_path}")

    entries = tuple(_parse_entry(raw, index) for index, raw in enumerate(raw_tools))
    slugs = [entry.slug for entry in entries]
    duplicates = sorted({slug for slug in slugs if slugs.count(slug) > 1})
    if duplicates:
        raise ToolCatalogError(f"工具目录存在重复 slug: {duplicates}")

    return entries


@lru_cache(maxsize=1)
def catalog_entries() -> tuple[ToolCatalogEntry, ...]:
    """进程内缓存的目录条目。"""
    return load_tool_catalog()
