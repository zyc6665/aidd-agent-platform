"""协议与条件比较（DD09 / 设计 §8，纯逻辑）。

可比性固定目标、口袋或母体、指标名、单位、方向、工具及模型版本、协议、
适用范围与时间；证据缺失、条件不兼容、母体未定先归「待补证」。
满足可比性且违反明确硬条件的进入「淘汰」。
"""

from __future__ import annotations

import math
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

#: 原因码。
REASON_EVIDENCE_MISSING = "EVIDENCE_MISSING"
REASON_CONDITION_MISMATCH = "CONDITION_MISMATCH"
REASON_METRIC_SKIPPED = "METRIC_SKIPPED"

#: 可比性必须固定的全部条件字段（顺序决定输出稳定）。
COMPARABILITY_FIELDS: tuple[str, ...] = (
    "target_ref",
    "pocket_or_parent_ref",
    "metric_name",
    "unit",
    "direction",
    "tool_version",
    "model_version",
    "protocol_ref",
    "applicable_scope",
    "valid_window",
)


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


def _normalize(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _as_number(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        number = float(value)
    elif isinstance(value, str):
        try:
            number = float(value.strip())
        except ValueError:
            return None
    else:
        return None
    if not math.isfinite(number):
        return None
    return number


def _extract_metric_pair(raw: Any) -> tuple[float, float] | None:
    """解析单指标的 (subject, reference) 数值对；无法解析返回 None。"""
    if isinstance(raw, Mapping):
        subject = _as_number(raw.get("subject"))
        reference = _as_number(raw.get("reference"))
    elif isinstance(raw, (list, tuple)) and len(raw) == 2:
        subject = _as_number(raw[0])
        reference = _as_number(raw[1])
    else:
        return None
    if subject is None or reference is None:
        return None
    return subject, reference


class ProtocolCompareService:
    """协议比较服务（纯逻辑实现）。"""

    def check_comparability(
        self,
        left: ProtocolConditions,
        right: ProtocolConditions,
    ) -> ComparabilityResult:
        """逐字段判定可比性；缺证或母体未定归 NEEDS_EVIDENCE，条件冲突归 INCOMPARABLE。"""
        missing: list[str] = []
        mismatched: list[str] = []
        for name in COMPARABILITY_FIELDS:
            left_value = _normalize(getattr(left, name))
            right_value = _normalize(getattr(right, name))
            if left_value is None or right_value is None:
                missing.append(name)
            elif left_value != right_value:
                mismatched.append(name)

        if mismatched:
            return ComparabilityResult(
                status=COMPARABILITY_INCOMPARABLE,
                reasons=tuple(
                    f"{REASON_CONDITION_MISMATCH}:{name}" for name in mismatched
                ),
                mismatched_fields=tuple(mismatched),
            )
        if missing:
            return ComparabilityResult(
                status=COMPARABILITY_NEEDS_EVIDENCE,
                reasons=tuple(f"{REASON_EVIDENCE_MISSING}:{name}" for name in missing),
                mismatched_fields=(),
            )
        return ComparabilityResult(status=COMPARABILITY_COMPARABLE)

    def compare_protocols(
        self,
        *,
        subject_id: str,
        reference_id: str,
        left: ProtocolConditions,
        right: ProtocolConditions,
        metrics: Mapping[str, Any] | None = None,
    ) -> ComparisonResult:
        """在相同条件下计算差异，不混用不同协议的分值。

        ``metrics``：``{metric_name: (subject_value, reference_value)}`` 或
        ``{metric_name: {"subject": x, "reference": y}}``；只对可比对象计算
        ``subject - reference``，不可比时不产出任何差值。
        """
        comparability = self.check_comparability(left, right)
        if comparability.status != COMPARABILITY_COMPARABLE:
            return ComparisonResult(
                subject_id=subject_id,
                reference_id=reference_id,
                metric_deltas={},
                comparable=False,
                notes=comparability.reasons,
            )

        deltas: dict[str, float] = {}
        notes: list[str] = []
        for metric_name, raw in (metrics or {}).items():
            pair = _extract_metric_pair(raw)
            if pair is None:
                notes.append(f"{REASON_METRIC_SKIPPED}:{metric_name}")
                continue
            subject, reference = pair
            delta = subject - reference
            deltas[str(metric_name)] = round(delta, 12) if delta != 0 else 0.0
        return ComparisonResult(
            subject_id=subject_id,
            reference_id=reference_id,
            metric_deltas=deltas,
            comparable=True,
            notes=tuple(notes),
        )
