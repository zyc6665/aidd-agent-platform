"""记忆失效路径占位（Phase C / 设计 §4.1、§7 DD07）。

更正或撤权路径：原始记录更正/撤回 → 保存 ``supersedes`` 关系 → 读取反向依赖索引 →
失效摘要、检索缓存和派生主张 → 受影响建议标为需复核 → 研究员决定是否产生新建议。
历史快照保持原值与当时引用，读取时叠加当前有效性；清理失败时先由读路径拒绝再异步修复。
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence

from app.services.memory.retrieval import (
    CURRENT_VALIDITY_OVERLAY_AT_READ,
    REVOKED_MEMORY_LEAKS_REFERENCES,
    REVOKED_MEMORY_LEAKS_SUMMARY,
    REVOKED_MEMORY_LEAKS_TITLE,
    MemoryQuery,
    MemoryRecord,
    MemoryRevisionReceipt,
    MemoryService,
)

#: 失效传播语义常量。
INVALIDATION_PRESERVES_SNAPSHOT_VALUES = True
INVALIDATION_MARKS_RECOMMENDATIONS_FOR_REVIEW = True
INVALIDATION_READ_PATH_DENIES_BEFORE_CLEANUP = True


def collect_invalidation_chain(
    memory_id: str,
    *,
    supersedes: Mapping[str, str] | None = None,
    reverse_dependents: Mapping[str, Sequence[str]] | None = None,
) -> tuple[str, ...]:
    """收集 ``supersedes`` 链与反向依赖索引中的待失效记忆引用（占位）。"""
    raise NotImplementedError("Wave 1 skeleton: collect_invalidation_chain")


__all__ = [
    "CURRENT_VALIDITY_OVERLAY_AT_READ",
    "INVALIDATION_MARKS_RECOMMENDATIONS_FOR_REVIEW",
    "INVALIDATION_PRESERVES_SNAPSHOT_VALUES",
    "INVALIDATION_READ_PATH_DENIES_BEFORE_CLEANUP",
    "REVOKED_MEMORY_LEAKS_REFERENCES",
    "REVOKED_MEMORY_LEAKS_SUMMARY",
    "REVOKED_MEMORY_LEAKS_TITLE",
    "MemoryQuery",
    "MemoryRecord",
    "MemoryRevisionReceipt",
    "MemoryService",
    "collect_invalidation_chain",
]
