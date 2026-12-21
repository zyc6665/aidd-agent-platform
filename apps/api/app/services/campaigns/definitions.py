"""获准专家目录（DEV01 ``GET /projects/{p}/agent-definitions``）。

目录直接由 ``app.agent.research.roles.ROLE_SPECS`` 派生，只暴露 Phase A
允许实例化的角色（当前为 ``lead`` 与 ``reviewer``），避免在服务层维护第二份
角色清单。输出按角色标识排序，保证 ``cursor``（简单 offset 游标）分页在
不同请求与不同实现之间确定一致。
"""

from __future__ import annotations

from typing import Any

from app.agent.research.roles import ROLE_SPECS

#: 单页条数；当前目录只有 2 个角色，默认一页即可取全。
DEFAULT_DEFINITIONS_PAGE_SIZE = 50


def available_definition_items() -> list[dict[str, str]]:
    """返回 Phase A 获准角色的目录条目（字段与契约一致，顺序确定）。"""
    specs = [spec for spec in ROLE_SPECS.values() if spec.phase_a_available]
    specs.sort(key=lambda spec: str(spec.role.value))
    return [
        {
            "definition_ref": f"{spec.role.value}@{spec.version}",
            "name": spec.display_name,
            "base_role": spec.role.value,
        }
        for spec in specs
    ]


def filter_definition_items(
    items: list[dict[str, str]], q: str | None
) -> list[dict[str, str]]:
    """按 ``q`` 对 ``name`` / ``definition_ref`` / ``base_role`` 做不区分大小写子串过滤。"""
    if not q:
        return list(items)
    needle = q.strip().lower()
    if not needle:
        return list(items)
    return [
        item
        for item in items
        if needle in item["name"].lower()
        or needle in item["definition_ref"].lower()
        or needle in item["base_role"].lower()
    ]


def parse_cursor(cursor: str | None) -> int:
    """解析 offset 游标；缺失或非法值按 0 处理，负数钳到 0。"""
    if cursor is None:
        return 0
    try:
        value = int(str(cursor).strip())
    except (TypeError, ValueError):
        return 0
    return max(value, 0)


def list_agent_definitions(
    *,
    q: str | None = None,
    cursor: str | None = None,
    page_size: int = DEFAULT_DEFINITIONS_PAGE_SIZE,
) -> dict[str, Any]:
    """返回 ``{"items": [...]}`` 形态的分页专家目录。"""
    items = filter_definition_items(available_definition_items(), q)
    offset = parse_cursor(cursor)
    size = max(int(page_size), 1)
    return {"items": items[offset : offset + size]}


__all__ = [
    "DEFAULT_DEFINITIONS_PAGE_SIZE",
    "available_definition_items",
    "filter_definition_items",
    "list_agent_definitions",
    "parse_cursor",
]
