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

import json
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


_CONDITION_ALIASES: dict[str, tuple[str, ...]] = {
    "target_ref": ("target_ref", "target"),
    "pocket_or_parent_ref": (
        "pocket_or_parent_ref",
        "pocket_ref",
        "parent_ref",
        "pocket_or_parent",
    ),
    "metric_name": ("metric_name", "metric"),
    "unit": ("unit",),
    "direction": ("direction",),
    "tool_version": ("tool_version",),
    "model_version": ("model_version",),
    "protocol_ref": ("protocol_ref", "protocol"),
    "applicable_scope": ("applicable_scope", "scope"),
    "valid_window": ("valid_window", "window"),
}


def _norm_text(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _first_present(mapping: Mapping[str, Any], aliases: tuple[str, ...]) -> Any:
    for alias in aliases:
        if alias in mapping:
            return mapping.get(alias)
    return None


def _coerce_source_record(item: SourceRecord | Mapping[str, Any]) -> SourceRecord:
    if isinstance(item, SourceRecord):
        return item
    if isinstance(item, Mapping):
        raw_metrics = item.get("metrics")
        metrics = dict(raw_metrics) if isinstance(raw_metrics, Mapping) else {}
        return SourceRecord(
            source_ref=str(item.get("source_ref") or ""),
            candidate_ref=str(item.get("candidate_ref") or ""),
            protocol_ref=_norm_text(item.get("protocol_ref")),
            record_ref=_norm_text(item.get("record_ref")),
            canonical_molecule_ref=_norm_text(item.get("canonical_molecule_ref")),
            identity_confirmed=bool(item.get("identity_confirmed", True)),
            merge_unit=str(item.get("merge_unit") or ""),
            metrics=metrics,
        )
    raise TypeError(f"不支持的来源记录类型: {type(item).__name__}")


def _stable_metrics(metrics: Mapping[str, Any]) -> str:
    return json.dumps(
        metrics,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    )


def _unit_fingerprint(unit: MergedUnit) -> tuple[Any, ...]:
    return (
        unit.status,
        unit.canonical_molecule_ref,
        unit.protocol_ref,
        tuple(
            (
                member.candidate_ref,
                member.source_ref,
                member.protocol_ref,
                member.record_ref,
                _stable_metrics(member.metrics),
            )
            for member in unit.members
        ),
        unit.reasons,
    )


def union_sources(records: Sequence[SourceRecord | Mapping[str, Any]]) -> tuple[MergedUnit, ...]:
    """合并三路来源记录。

    按规范化身份与合并单元分组：同化合物同合并单元只占一席并保留全部来源边；
    身份不清返回 ``deferred`` 状态；协议不可比返回 ``incomparable`` 且禁止直接比较；
    跨来源重复与输入漏行分别对账，不得以空结果冒充全量。
    """
    groups: dict[str, list[tuple[SourceRecord, bool]]] = {}
    for item in records:
        record = _coerce_source_record(item)
        identity = _norm_text(record.canonical_molecule_ref)
        confirmed = record.identity_confirmed and identity is not None
        merge_unit = _norm_text(record.merge_unit) or ""
        if confirmed:
            key = f"{merge_unit}::{identity}" if merge_unit else str(identity)
        else:
            anchor = _norm_text(record.candidate_ref) or _norm_text(record.source_ref) or ""
            key = f"deferred::{merge_unit}::{anchor}"
        groups.setdefault(key, []).append((record, not confirmed))

    units: list[MergedUnit] = []
    for key in sorted(groups):
        entries = groups[key]
        group_records = [record for record, _ in entries]
        unresolved = any(flag for _, flag in entries)
        protocols = {_norm_text(record.protocol_ref) for record in group_records}
        members = tuple(
            MergeMember(
                candidate_ref=record.candidate_ref,
                source_ref=record.source_ref,
                protocol_ref=_norm_text(record.protocol_ref),
                record_ref=_norm_text(record.record_ref),
                metrics=dict(record.metrics),
            )
            for record in sorted(
                group_records,
                key=lambda rec: (
                    rec.source_ref or "",
                    rec.candidate_ref or "",
                    rec.record_ref or "",
                ),
            )
        )

        reasons: list[str] = []
        identity = _norm_text(group_records[0].canonical_molecule_ref)
        if unresolved:
            status = MERGE_STATUS_DEFERRED
            reasons.append(IDENTITY_REASON_UNRESOLVED)
            canonical = None
        elif len(protocols) > 1:
            status = MERGE_STATUS_INCOMPARABLE
            reasons.append(INCOMPARABLE_REASON_PROTOCOL_MISMATCH)
            canonical = identity
        else:
            status = MERGE_STATUS_MERGED
            canonical = identity

        single_protocol = next(iter(protocols)) if len(protocols) == 1 else None
        units.append(
            MergedUnit(
                merge_unit_key=key,
                canonical_molecule_ref=canonical,
                protocol_ref=single_protocol,
                status=status,
                members=members,
                reasons=tuple(reasons),
            )
        )
    return tuple(units)


def compare_protocols(
    left: Mapping[str, Any],
    right: Mapping[str, Any],
) -> ProtocolComparisonResult:
    """比较两组协议的固定条件；任一关键条件不一致即 ``comparable=False``。"""
    differences: list[str] = []
    consumed: set[str] = set()
    for field, aliases in _CONDITION_ALIASES.items():
        consumed.update(aliases)
        left_value = _norm_text(_first_present(left, aliases))
        right_value = _norm_text(_first_present(right, aliases))
        if left_value != right_value:
            differences.append(field)
    for extra in sorted((set(left) | set(right)) - consumed):
        if _norm_text(left.get(extra)) != _norm_text(right.get(extra)):
            differences.append(str(extra))

    left_protocol = _norm_text(_first_present(left, _CONDITION_ALIASES["protocol_ref"]))
    right_protocol = _norm_text(_first_present(right, _CONDITION_ALIASES["protocol_ref"]))
    if differences:
        return ProtocolComparisonResult(
            comparable=False,
            left_protocol=left_protocol,
            right_protocol=right_protocol,
            differences=tuple(differences),
            reason=INCOMPARABLE_REASON_PROTOCOL_MISMATCH,
        )
    return ProtocolComparisonResult(
        comparable=True,
        left_protocol=left_protocol,
        right_protocol=right_protocol,
        differences=(),
        reason=None,
    )


def diff(
    previous: Sequence[MergedUnit],
    current: Sequence[MergedUnit],
) -> MergeDiff:
    """比较两版合并结果：只报告新增、移除与成员/协议变化，不推断未覆盖路线失败。"""
    previous_map = {unit.merge_unit_key: unit for unit in previous}
    current_map = {unit.merge_unit_key: unit for unit in current}
    added = tuple(sorted(set(current_map) - set(previous_map)))
    removed = tuple(sorted(set(previous_map) - set(current_map)))
    changed = tuple(
        sorted(
            key
            for key in (set(previous_map) & set(current_map))
            if _unit_fingerprint(previous_map[key]) != _unit_fingerprint(current_map[key])
        )
    )
    return MergeDiff(added=added, removed=removed, changed=changed)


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
