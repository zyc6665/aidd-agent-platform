"""协议与条件比较占位（DD09，Wave 1 骨架）。

可比性固定目标、口袋或母体、指标名、单位、方向、工具及模型版本、协议、
适用范围与时间；证据缺失、条件不兼容、母体未定先归「待补证」。
满足可比性且违反明确硬条件的进入「淘汰」。
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

#: 可比性结论。
COMPARABILITY_COMPARABLE = "comparable"
COMPARABILITY_INCOMPARABLE = "incomparable"
COMPARABILITY_NEEDS_EVIDENCE = "needs_evidence"

#: 差异方向。
DIRECTION_HIGHER_BETTER = "higher_better"
DIRECTION_LOWER_BETTER = "lower_better"


@dataclass(frozen=True)
class ProtocolConditions:
    """一组用于可比性判定的固定条件。"""

    target_ref: str | None = None
    pocket_or_parent_ref: str | None = None
    metric_name: str | None = None
    unit: str | None = None
    direction: str | None = None
    tool_version: str | None = None
    model_version: str | None = None
    protocol_ref: str | None = None
    applicable_scope: str | None = None
    valid_window: str | None = None


@dataclass(frozen=True)
class ComparabilityResult:
    """两个对象之间的可比性判定结果。"""

    status: str = COMPARABILITY_NEEDS_EVIDENCE
    reasons: tuple[str, ...] = ()
    mismatched_fields: tuple[str, ...] = ()


@dataclass(frozen=True)
class ComparisonResult:
    """母子或候选之间的逐项差异；数值与变化由程序生成。"""

    subject_id: str
    reference_id: str
    metric_deltas: Mapping[str, Any] = field(default_factory=dict)
    comparable: bool = False
    notes: tuple[str, ...] = ()


class ProtocolCompareService:
    """协议比较服务端口（占位，实现留待后续 Wave）。"""

    def check_comparability(
        self,
        left: ProtocolConditions,
        right: ProtocolConditions,
    ) -> ComparabilityResult:
        """逐字段判定可比性；缺证或母体未定归 NEEDS_EVIDENCE。"""
        raise NotImplementedError("Wave 1 skeleton: check_comparability")

    def compare_protocols(
        self,
        *,
        subject_id: str,
        reference_id: str,
        left: ProtocolConditions,
        right: ProtocolConditions,
        metrics: Mapping[str, float] | None = None,
    ) -> ComparisonResult:
        """在相同条件下计算差异，不混用不同协议的分值。"""
        raise NotImplementedError("Wave 1 skeleton: compare_protocols")
