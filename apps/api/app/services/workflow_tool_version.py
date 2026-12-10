"""Resolve the tool version a workflow node should execute with.

建 run 时会把 ``tool_version`` 快照写进 run 定义/节点状态。节点后续调度必须
沿用这个快照，否则工具发新版本后，一次 run 内就会出现前后节点混用两个版本的
情况——产物契约可能不兼容，追溯也无法解释。只有确实没有快照时才回退到实时的
``Tool.current_version_id``。
"""

from __future__ import annotations

from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.common.exceptions import ValidationException
from app.models.tools import ToolVersion


def resolve_tool_version(
    state: dict[str, Any] | None,
    node: dict[str, Any] | None,
    tool: Any,
) -> tuple[Any, Any]:
    """Return ``(tool_version_id, tool_version_label)`` for a workflow node.

    优先取 run/节点状态里的 ``tool_version`` 快照，其次取显式的
    ``tool_version_id``，两者都没有时回退到工具的实时当前版本。
    """
    state = state or {}
    node = node or {}
    snapshot = state.get("tool_version") or node.get("tool_version") or {}
    version_id = (
        snapshot.get("id")
        or state.get("tool_version_id")
        or node.get("tool_version_id")
    )
    if version_id:
        return version_id, snapshot.get("version")
    current_version = getattr(tool, "current_version", None)
    return (
        getattr(tool, "current_version_id", None),
        getattr(current_version, "version", None),
    )


async def load_resolved_tool_version(
    db: AsyncSession,
    *,
    tool: Any,
    resolved_version_id: Any,
) -> Any | None:
    """Load the exact ``ToolVersion`` a workflow node will execute with.

    ``resolve_tool_version`` prefers the run snapshot; validation and input
    projection must use that same snapshot instead of the tool's live
    ``current_version``, or an old run can be checked against a newer contract.
    """
    tool_id = getattr(tool, "id", None)
    current_version = getattr(tool, "current_version", None)
    if not resolved_version_id:
        return current_version
    # Fast path only when the loaded object is the exact pinned version.  The
    # relationship can lag behind ``Tool.current_version_id``; returning it
    # blindly would validate and schedule under a different version's contract.
    if (
        current_version is not None
        and str(resolved_version_id) == str(getattr(current_version, "id", "") or "")
        and (
            tool_id is None
            or str(getattr(current_version, "tool_id", tool_id)) == str(tool_id)
        )
    ):
        return current_version
    statement = select(ToolVersion).where(ToolVersion.id == str(resolved_version_id))
    if tool_id is not None:
        # A snapshot id is only meaningful for the tool that recorded it.  A
        # run pointing at another tool's version must not silently execute
        # under that tool's contract.
        statement = statement.where(ToolVersion.tool_id == str(tool_id))
    result = await db.execute(statement)
    version = result.scalar_one_or_none()
    if version is None:
        # Falling back to the live version here would validate an old run
        # against a contract it was never pinned to.
        raise ValidationException(
            f"工具版本 {resolved_version_id} 不存在或不属于当前工具，无法校验运行参数"
        )
    return version
