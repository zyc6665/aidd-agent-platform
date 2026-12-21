"""三路汇合与来源边保留纯骨架（Phase B / 设计 v2.0 §5）。

三路输入为既有库筛选、先导优化与口袋生成。合并顺序固定：

1. 先标准化并按项目身份规则分组；**身份不清先暂缓**；
2. 保留多条来源边（同一化合物/候选可有多个来源记录）；
3. 检查协议可比性：**不同协议禁止直接比较**，只能并列展示；
4. 计算指标、执行硬条件/偏好/名额与系列限制；
5. **相同化合物同一合并单元只占一个席位**，重复来源只保留来源边不重复占位。

本模块只包含纯数据结构与占位函数，不访问数据库或网络；不可比或身份未定时必须
返回明确的暂缓/不可比状态，不能伪造合并结论。
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

#: 身份判定状态。
IDENTITY_STATUS_CONFIRMED = "confirmed"
IDENTITY_STATUS_PENDING = "identity_pending"
IDENTITY_STATUS_CONFLICT = "identity_conflict"

#: 合并单元状态。
MERGE_STATUS_MERGED = "merged"
MERGE_STATUS_DEFERRED = "deferred"
MERGE_STATUS_INCOMPARABLE = "incomparable"
MERGE_STATUS_HELD = "held"

#: 协议比较结论/原因。
PROTOCOL_STATUS_COMPARABLE = "comparable"
PROTOCOL_STATUS_INCOMPARABLE = "incomparable"
INCOMPARABLE_REASON_PROTOCOL_MISMATCH = "PROTOCOL_MISMATCH"
IDENTITY_REASON_UNRESOLVED = "IDENTITY_UNRESOLVED"


@dataclass(frozen=True, slots=True)
class SourceRecord:
    """一条来源记录：来自某路线、某协议、某工具版本的原始证据行。"""

    source_ref: str
    candidate_ref: str
    protocol_ref: str | None = None
    record_ref: str | None = None
    canonical_molecule_ref: str | None = None
    identity_confirmed: bool = True
    merge_unit: str = ""
    metrics: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class MergeMember:
    """合并单元中的一条成员，保留其来源边与原始引用。"""

    candidate_ref: str
    source_ref: str
    protocol_ref: str | None = None
    record_ref: str | None = None
    metrics: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class MergedUnit:
    """合并单元：同化合物同合并单元只占一席，但成员保留全部来源边。"""

    merge_unit_key: str
    canonical_molecule_ref: str | None = None
    protocol_ref: str | None = None
    status: str = MERGE_STATUS_MERGED
    members: tuple[MergeMember, ...] = ()
    reasons: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class ProtocolComparisonResult:
    """协议可比性结论；不可比时禁止直接计算差值。"""

    comparable: bool
    left_protocol: str | None = None
    right_protocol: str | None = None
    differences: tuple[str, ...] = ()
    reason: str | None = None


@dataclass(frozen=True, slots=True)
class MergeDiff:
    """两版合并结果之间的新增/移除/变化项。"""

    added: tuple[str, ...] = ()
    removed: tuple[str, ...] = ()
    changed: tuple[str, ...] = ()


def union_sources(records: Sequence[SourceRecord | Mapping[str, Any]]) -> tuple[MergedUnit, ...]:
    """合并三路来源记录（Wave 1 骨架未实现）。

    按规范化身份与合并单元分组：同化合物同合并单元只占一席并保留全部来源边；
    身份不清返回 ``deferred`` 状态；协议不可比返回 ``incomparable`` 且禁止直接比较；
    跨来源重复与输入漏行分别对账，不得以空结果冒充全量。
    """
    raise NotImplementedError("Wave 1 skeleton: union_sources")


def compare_protocols(
    left: Mapping[str, Any],
    right: Mapping[str, Any],
) -> ProtocolComparisonResult:
    """比较两组协议的固定条件（Wave 1 骨架未实现）。

    条件包含目标/口袋或母体、指标名、单位、方向、工具与模型版本、协议、适用范围
    与时间窗口；任一关键条件不一致即返回 ``comparable=False``，禁止直接比较数值。
    """
    raise NotImplementedError("Wave 1 skeleton: compare_protocols")


def diff(
    previous: Sequence[MergedUnit],
    current: Sequence[MergedUnit],
) -> MergeDiff:
    """比较两版合并结果（Wave 1 骨架未实现）。

    只报告新增、移除与成员/协议变化，不覆盖历史不可变快照，也不推断未覆盖路线失败。
    """
    raise NotImplementedError("Wave 1 skeleton: diff")


__all__ = [
    "IDENTITY_REASON_UNRESOLVED",
    "IDENTITY_STATUS_CONFIRMED",
    "IDENTITY_STATUS_CONFLICT",
    "IDENTITY_STATUS_PENDING",
    "INCOMPARABLE_REASON_PROTOCOL_MISMATCH",
    "MERGE_STATUS_DEFERRED",
    "MERGE_STATUS_HELD",
    "MERGE_STATUS_INCOMPARABLE",
    "MERGE_STATUS_MERGED",
    "PROTOCOL_STATUS_COMPARABLE",
    "PROTOCOL_STATUS_INCOMPARABLE",
    "MergeDiff",
    "MergeMember",
    "MergedUnit",
    "ProtocolComparisonResult",
    "SourceRecord",
    "compare_protocols",
    "diff",
    "union_sources",
]
