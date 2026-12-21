"""行级证据映射与对账（DD09 / 设计 §8 候选与证据链，纯逻辑）。

本模块不依赖数据库与网络，只做行级证据的纯内存计算：

- 以 ``(partition, row_key)`` 为键对账冻结输入行清单与观测到的行级证据；
- 每条预期输入行恰好一个处理状态（missing / duplicate / processed /
  identity_pending / failed / incomparable / evidence_conflict 等）；
- **漏行与重复各自独立计数，绝不互抵**；任何异常只交付部分结果，
  禁止宣称全库结论；
- 总量未知时明确标记 ``total_unknown``，同样不得宣称完整；
- 未映射/异常记录保留完整原始行定位（分区、行键、来源引用、记录引用、
  结构版本、身份规则版本），可通过 :func:`trace_unmapped_record` 追回；
- 外部已回填数据只校验引用存在与版本/身份/归属一致，**不虚构 Task**。
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from app.services.evidence.coverage import (
    GAP_DUPLICATE_ROWS,
    GAP_MISSING_PARTITION,
    GAP_MISSING_ROWS,
    GAP_UNKNOWN_TOTAL,
)
from app.services.evidence.snapshot import (
    ROW_DUPLICATE,
    ROW_FAILED,
    ROW_IDENTITY_PENDING,
    ROW_INCOMPARABLE,
    ROW_MISSING,
    ROW_PROCESSED,
)

__all__ = [
    "REASON_ARTIFACT_REF_MISSING",
    "REASON_ARTIFACT_REF_MISMATCH",
    "REASON_ARTIFACT_REF_NOT_FOUND",
    "REASON_ARTIFACT_VERSION_MISMATCH",
    "REASON_BATCH_REF_MISSING",
    "REASON_DUPLICATE_OBSERVATIONS",
    "REASON_EVIDENCE_CONFLICT",
    "REASON_EXPECTED_DUPLICATE_ROWS",
    "REASON_FAILED_ROWS",
    "REASON_IDENTITY_PENDING_ROWS",
    "REASON_IDENTITY_RULE_VERSION_MISMATCH",
    "REASON_INCOMPARABLE_ROWS",
    "REASON_METRIC_MISMATCH",
    "REASON_PARTITION_SET_MISMATCH",
    "REASON_RAW_ROW_AMBIGUOUS",
    "REASON_RAW_ROW_KEY_MISSING",
    "REASON_RAW_ROW_LOCATION_MISMATCH",
    "REASON_RAW_ROW_NOT_FOUND",
    "REASON_RECORD_REF_MISMATCH",
    "REASON_SOURCE_REF_MISMATCH",
    "REASON_SOURCE_REF_MISSING",
    "REASON_STRUCTURE_VERSION_MISMATCH",
    "REASON_TASK_REF_MISSING",
    "REASON_TASK_REF_MISMATCH",
    "REASON_TASK_REF_NOT_FOUND",
    "REASON_TASK_VERSION_MISMATCH",
    "REASON_TOTAL_MISMATCH",
    "REASON_TRACE_AMBIGUOUS",
    "REASON_TRACE_INCOMPLETE_LOCATION",
    "REASON_TRACE_QUERY_REQUIRED",
    "REASON_TRACE_RECORD_NOT_FOUND",
    "REASON_UNATTRIBUTED_DUPLICATE_OBSERVATIONS",
    "REASON_UNATTRIBUTED_OBSERVATIONS",
    "REASON_UNMAPPED_ROWS",
    "REASON_UNPROCESSED_ROWS",
    "ROW_EVIDENCE_CONFLICT",
    "ROW_EXPECTED_DUPLICATE",
    "ExternalReferenceValidation",
    "ExternalRowReference",
    "RawRowRef",
    "RowEvidenceRecord",
    "RowMappingEntry",
    "RowMappingResult",
    "UnmappedTrace",
    "reconcile_row_mapping",
    "trace_unmapped_record",
    "validate_external_row_reference",
]

#: 对账异常/原因码（补充 coverage.GAP_* 未覆盖的口径）。
REASON_UNMAPPED_ROWS = "UNMAPPED_ROWS"
REASON_TOTAL_MISMATCH = "TOTAL_MISMATCH"
REASON_EXPECTED_DUPLICATE_ROWS = "EXPECTED_DUPLICATE_ROWS"
REASON_IDENTITY_PENDING_ROWS = "IDENTITY_PENDING_ROWS"
REASON_FAILED_ROWS = "FAILED_ROWS"
REASON_INCOMPARABLE_ROWS = "INCOMPARABLE_ROWS"
REASON_UNPROCESSED_ROWS = "UNPROCESSED_ROWS"
REASON_EVIDENCE_CONFLICT = "EVIDENCE_CONFLICT"
REASON_METRIC_MISMATCH = "METRIC_MISMATCH"
REASON_PARTITION_SET_MISMATCH = "PARTITION_SET_MISMATCH"
REASON_UNATTRIBUTED_OBSERVATIONS = "UNATTRIBUTED_OBSERVATIONS"
REASON_UNATTRIBUTED_DUPLICATE_OBSERVATIONS = "UNATTRIBUTED_DUPLICATE_OBSERVATIONS"
REASON_DUPLICATE_OBSERVATIONS = "DUPLICATE_OBSERVATIONS"

#: 预期输入行本身重复（同一 ``(partition, row_key)`` 出现多次）时的行状态。
ROW_EXPECTED_DUPLICATE = "expected_duplicate"
#: 单条观测与预期原始行在来源/记录/版本/指标上冲突时的独立行状态。
ROW_EVIDENCE_CONFLICT = "evidence_conflict"

#: 追溯失败原因码。
REASON_TRACE_QUERY_REQUIRED = "TRACE_QUERY_REQUIRED"
REASON_TRACE_RECORD_NOT_FOUND = "TRACE_RECORD_NOT_FOUND"
REASON_TRACE_AMBIGUOUS = "TRACE_AMBIGUOUS_MATCH"
REASON_TRACE_INCOMPLETE_LOCATION = "TRACE_INCOMPLETE_LOCATION"

#: 外部引用校验原因码。
REASON_RAW_ROW_KEY_MISSING = "RAW_ROW_KEY_MISSING"
REASON_RAW_ROW_NOT_FOUND = "RAW_ROW_NOT_FOUND"
REASON_RAW_ROW_AMBIGUOUS = "RAW_ROW_AMBIGUOUS"
REASON_RAW_ROW_LOCATION_MISMATCH = "RAW_ROW_LOCATION_MISMATCH"
REASON_SOURCE_REF_MISMATCH = "SOURCE_REF_MISMATCH"
REASON_RECORD_REF_MISMATCH = "RECORD_REF_MISMATCH"
REASON_STRUCTURE_VERSION_MISMATCH = "STRUCTURE_VERSION_MISMATCH"
REASON_IDENTITY_RULE_VERSION_MISMATCH = "IDENTITY_RULE_VERSION_MISMATCH"
REASON_ARTIFACT_REF_MISSING = "ARTIFACT_REF_MISSING"
REASON_ARTIFACT_REF_NOT_FOUND = "ARTIFACT_REF_NOT_FOUND"
REASON_ARTIFACT_REF_MISMATCH = "ARTIFACT_REF_MISMATCH"
REASON_ARTIFACT_VERSION_MISMATCH = "ARTIFACT_VERSION_MISMATCH"
REASON_TASK_REF_MISSING = "TASK_REF_MISSING"
REASON_TASK_REF_NOT_FOUND = "TASK_REF_NOT_FOUND"
REASON_TASK_REF_MISMATCH = "TASK_REF_MISMATCH"
REASON_TASK_VERSION_MISMATCH = "TASK_VERSION_MISMATCH"
REASON_BATCH_REF_MISSING = "BATCH_REF_MISSING"
REASON_SOURCE_REF_MISSING = "SOURCE_REF_MISSING"


@dataclass(frozen=True, slots=True)
class RawRowRef:
    """冻结输入清单中的原始行定位。

    原始行定位必须完整：分区、行键、来源引用、记录引用、结构版本与身份规则
    版本共同保证证据可追到原行。``expected_metric`` / ``metric_name`` 等字段
    用于核对预期指标口径，可按需扩展。
    """

    partition: str
    row_key: str
    source_ref: str | None = None
    record_ref: str | None = None
    structure_version: str | None = None
    identity_rule_version: str | None = None
    expected_metric: str | None = None
    metric_name: str | None = None
    metadata: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class RowEvidenceRecord:
    """观测到的行级映射记录（每条观测对应一条原始行/来源记录）。"""

    partition: str
    row_key: str
    candidate_ref: str | None = None
    metric_code: str | None = None
    metric_value: float | str | None = None
    source_ref: str | None = None
    record_ref: str | None = None
    status: str = ROW_PROCESSED
    structure_version: str | None = None
    identity_rule_version: str | None = None
    raw_row: RawRowRef | None = None
    metadata: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class RowMappingEntry:
    """单条预期输入行的对账结果：每条输入行恰好一个处理状态。"""

    raw_row: RawRowRef
    status: str
    observed_count: int = 0
    candidate_refs: tuple[str, ...] = ()
    source_refs: tuple[str, ...] = ()
    record_refs: tuple[str, ...] = ()
    conflict_reasons: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class RowMappingResult:
    """行级映射对账结果（各口径独立计数，漏行与重复不互抵）。

    ``conflict_rows`` / ``conflict_row_refs`` 的登记口径（两种分支互斥，
    同一观测不会在两处重复计数）：

    - 单行预期行分支：每条与观测在来源/记录/版本/指标上冲突的预期行计 1，
      ``conflict_row_refs`` 登记该预期行；
    - 重复预期行分支：每条顶层字段与 ``raw_row`` 自相矛盾的观测计 1，
      ``conflict_row_refs`` 登记该冲突观测的原始定位（顶层优先、缺失字段
      由 ``raw_row`` 补全）；冲突观测不归属到任何预期输入项，也不计入
      ``unattributed_observations`` / 重复观测统计，避免双计数或把冲突
      掩盖为普通未归属；该分支的预期输入行仍各自保留一条
      ``expected_duplicate`` 结果。

    因此 ``conflict_rows == len(conflict_row_refs)`` 恒成立；在重复预期行
    分支中 ``conflict_rows`` 统计的是冲突观测条数，而非行状态计数。
    """

    input_rows: int = 0
    observed_rows: int = 0
    unique_candidates: int = 0
    duplicate_sources: int = 0
    duplicate_extra_records: int = 0
    identity_pending_rows: int = 0
    processed_rows: int = 0
    failed_rows: int = 0
    incomparable_rows: int = 0
    conflict_rows: int = 0
    missing_rows: int = 0
    duplicate_rows: int = 0
    expected_duplicate_rows: int = 0
    expected_duplicate_extra_records: int = 0
    unattributed_observations: int = 0
    unattributed_duplicate_rows: int = 0
    unattributed_duplicate_extra_records: int = 0
    unattributed_duplicate_keys: tuple[tuple[str, str], ...] = ()
    unmapped_rows: int = 0
    missing_partitions: tuple[str, ...] = ()
    unexpected_partitions: tuple[str, ...] = ()
    conflict_row_refs: tuple[RawRowRef, ...] = ()
    missing_row_refs: tuple[RawRowRef, ...] = ()
    expected_duplicate_keys: tuple[tuple[str, str], ...] = ()
    expected_duplicate_row_refs: tuple[RawRowRef, ...] = ()
    rows: tuple[RowMappingEntry, ...] = ()
    unmapped_records: tuple[RowEvidenceRecord, ...] = ()
    unattributed_records: tuple[RowEvidenceRecord, ...] = ()
    observed_records: tuple[RowEvidenceRecord, ...] = ()
    expected_total: int | None = None
    expected_partitions: tuple[str, ...] = ()
    partial: bool = False
    can_claim_full_scan: bool = False
    total_unknown: bool = False
    reasons: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class UnmappedTrace:
    """未映射/异常记录的原始行追溯结果。"""

    raw_row: RawRowRef | None = None
    record: RowEvidenceRecord | None = None
    reason: str | None = None
    matched_count: int = 0
    candidates: tuple[RowEvidenceRecord, ...] = ()

    @property
    def found(self) -> bool:
        """是否成功追回原始行定位。"""
        return self.raw_row is not None


@dataclass(frozen=True, slots=True)
class ExternalRowReference:
    """外部已回填数据携带的引用（用于只校验引用，不虚构 Task）。

    外部导入数据的 ``task_ref`` 允许为 ``None``，但必须保留 ``batch_ref`` 与
    ``source_ref`` 以展示批次和来源。``artifact_version`` / ``task_version``
    为可选的引用版本，当 ``artifact_refs`` / ``task_refs`` 以映射形式提供
    版本元数据时用于核对一致性。
    """

    partition: str
    row_key: str
    source_ref: str | None = None
    record_ref: str | None = None
    structure_version: str | None = None
    identity_rule_version: str | None = None
    artifact_ref: str | None = None
    artifact_version: str | None = None
    task_ref: str | None = None
    task_version: str | None = None
    batch_ref: str | None = None
    external: bool = True
    metadata: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class ExternalReferenceValidation:
    """外部行引用校验结果；``task_ref`` 只回显输入，绝不凭空生成。"""

    valid: bool = False
    reasons: tuple[str, ...] = ()
    raw_row: RawRowRef | None = None
    external: bool = False
    batch_ref: str | None = None
    task_ref: str | None = None
    task_version: str | None = None
    artifact_ref: str | None = None
    artifact_version: str | None = None


def _stable_json(value: Any) -> str:
    """紧凑稳定 JSON 序列化（用于排序键，含类型标签）。"""
    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    )


def _canonical_value(value: Any) -> Any:
    """类型感知递归规范化，保证排序键输入顺序无关且区分类型。

    与旧的朴素规范化不同，``None`` 与 ``""``、``list`` 与 ``tuple``、
    ``set`` 与 ``frozenset``、``bool`` 与 ``int`` 等都会带上类型标签，
    避免不同对象产生相同排序键导致反序输入结果不一致。
    """
    if isinstance(value, Mapping):
        items = [
            [_canonical_value(key), _canonical_value(value[key])]
            for key in value
        ]
        items.sort(key=lambda item: _stable_json(item[0]))
        return ["__mapping__", items]
    if isinstance(value, (set, frozenset)):
        tag = "__frozenset__" if isinstance(value, frozenset) else "__set__"
        frozen = [_canonical_value(item) for item in value]
        frozen.sort(key=_stable_json)
        return [tag, frozen]
    if isinstance(value, tuple):
        return ["__tuple__", [_canonical_value(item) for item in value]]
    if isinstance(value, list):
        return ["__list__", [_canonical_value(item) for item in value]]
    if value is None:
        return ["__none__", None]
    if isinstance(value, bool):
        return ["__bool__", value]
    if isinstance(value, int):
        return ["__int__", value]
    if isinstance(value, float):
        return ["__float__", repr(value)]
    if isinstance(value, str):
        return ["__str__", value]
    return ["__other__", type(value).__name__, repr(value)]


def _field_sort_key(value: Any) -> str:
    """单个字段的类型感知排序键（``None`` 与 ``""`` 等不碰撞）。"""
    return _stable_json(_canonical_value(value))


def _metadata_sort_key(metadata: Mapping[str, Any] | None) -> str:
    """将 metadata 类型感知规范化化为稳定字符串，供排序键使用。"""
    return _stable_json(_canonical_value(metadata))


def _record_sort_key(record: RowEvidenceRecord) -> tuple[str, ...]:
    """观测记录全序稳定排序键（覆盖全部参与结果的字段，输入顺序无关）。"""
    if record.raw_row is not None:
        raw_key = (_field_sort_key(record.raw_row is not None), *_raw_row_sort_key(record.raw_row))
    else:
        raw_key = (_field_sort_key(record.raw_row is not None),) + (_field_sort_key(None),) * 9
    return (
        _field_sort_key(record.partition),
        _field_sort_key(record.row_key),
        _field_sort_key(record.candidate_ref),
        _field_sort_key(record.metric_code),
        _field_sort_key(record.metric_value),
        _field_sort_key(record.source_ref),
        _field_sort_key(record.record_ref),
        _field_sort_key(record.status),
        _field_sort_key(record.structure_version),
        _field_sort_key(record.identity_rule_version),
        _metadata_sort_key(record.metadata),
        *raw_key,
    )


def _raw_row_sort_key(row: RawRowRef) -> tuple[str, ...]:
    """预期输入行全序稳定排序键（确定性输出，含重复输入项与 metadata）。"""
    return (
        _field_sort_key(row.partition),
        _field_sort_key(row.row_key),
        _field_sort_key(row.source_ref),
        _field_sort_key(row.record_ref),
        _field_sort_key(row.structure_version),
        _field_sort_key(row.identity_rule_version),
        _field_sort_key(row.expected_metric),
        _field_sort_key(row.metric_name),
        _metadata_sort_key(row.metadata),
    )


def _distinct_sorted(values: Sequence[str | None]) -> tuple[str, ...]:
    """去空并稳定排序。"""
    return tuple(sorted({value for value in values if value}))


def _distinct_raw_rows(rows: Sequence[RawRowRef]) -> list[RawRowRef]:
    """按对象相等去重（完全相同的重复预期行视为同一行）。"""
    distinct: list[RawRowRef] = []
    for row in rows:
        if row not in distinct:
            distinct.append(row)
    return distinct


def _raw_ref_from_record(
    record: RowEvidenceRecord,
    expected_row: RawRowRef | None = None,
) -> RawRowRef:
    """从观测记录（及可选预期行）还原完整原始行定位。"""
    base = record.raw_row
    expected = expected_row

    def pick(record_value: str | None, base_value: str | None, expected_value: str | None) -> str | None:
        if record_value:
            return record_value
        if base_value:
            return base_value
        if expected_value:
            return expected_value
        return None

    return RawRowRef(
        partition=pick(
            record.partition,
            base.partition if base else None,
            expected.partition if expected else None,
        )
        or "",
        row_key=pick(
            record.row_key,
            base.row_key if base else None,
            expected.row_key if expected else None,
        )
        or "",
        source_ref=pick(record.source_ref, base.source_ref if base else None, expected.source_ref if expected else None),
        record_ref=pick(record.record_ref, base.record_ref if base else None, expected.record_ref if expected else None),
        structure_version=pick(
            record.structure_version,
            base.structure_version if base else None,
            expected.structure_version if expected else None,
        ),
        identity_rule_version=pick(
            record.identity_rule_version,
            base.identity_rule_version if base else None,
            expected.identity_rule_version if expected else None,
        ),
        expected_metric=expected.expected_metric if expected else None,
        metric_name=(
            record.metric_code
            or (base.metric_name if base else None)
            or (expected.metric_name if expected else None)
        ),
        metadata=dict(base.metadata) if base else {},
    )


def _normalize_metric_token(value: str) -> str:
    """指标口径归一化（大小写/空白/连字符/下划线/斜杠等价）。"""
    return "".join(
        ch for ch in value.strip().casefold() if ch not in " \t\r\n-_\u3000/"
    )


def _expected_metric_tokens(row: RawRowRef) -> set[str]:
    """预期行的可接受指标口径集合。"""
    return {
        _normalize_metric_token(value)
        for value in (row.metric_name, row.expected_metric)
        if value
    }


def _effective_record_raw(record: RowEvidenceRecord) -> RawRowRef:
    """仅依据观测记录自身（含 raw_row）还原的原始行定位。"""
    return _raw_ref_from_record(record, None)


def _record_internal_conflict_reasons(record: RowEvidenceRecord) -> tuple[str, ...]:
    """交叉校验观测记录顶层字段与 ``record.raw_row`` 内字段是否自相矛盾。

    只有两边都有值且不一致时才判冲突；顶层缺失时由 ``raw_row`` 补全不算冲突。
    """
    raw = record.raw_row
    if raw is None:
        return ()
    reasons: list[str] = []
    for attr, reason in (
        ("source_ref", REASON_SOURCE_REF_MISMATCH),
        ("record_ref", REASON_RECORD_REF_MISMATCH),
        ("structure_version", REASON_STRUCTURE_VERSION_MISMATCH),
        ("identity_rule_version", REASON_IDENTITY_RULE_VERSION_MISMATCH),
    ):
        top_value = getattr(record, attr)
        raw_value = getattr(raw, attr)
        if top_value and raw_value and top_value != raw_value:
            if reason not in reasons:
                reasons.append(reason)
    if record.partition and raw.partition and record.partition != raw.partition:
        reasons.append(REASON_RAW_ROW_LOCATION_MISMATCH)
    if record.row_key and raw.row_key and record.row_key != raw.row_key:
        if REASON_RAW_ROW_LOCATION_MISMATCH not in reasons:
            reasons.append(REASON_RAW_ROW_LOCATION_MISMATCH)
    if record.metric_code and raw.metric_name:
        if _normalize_metric_token(record.metric_code) != _normalize_metric_token(raw.metric_name):
            if REASON_METRIC_MISMATCH not in reasons:
                reasons.append(REASON_METRIC_MISMATCH)
    return tuple(reasons)


def _record_conflict_reasons(record: RowEvidenceRecord, expected: RawRowRef) -> tuple[str, ...]:
    """核对单条观测自身一致性，及其与预期行来源/原始记录/版本/指标是否一致。"""
    effective = _effective_record_raw(record)
    reasons: list[str] = list(_record_internal_conflict_reasons(record))

    def add(reason: str) -> None:
        if reason not in reasons:
            reasons.append(reason)

    for attr, reason in (
        ("source_ref", REASON_SOURCE_REF_MISMATCH),
        ("record_ref", REASON_RECORD_REF_MISMATCH),
        ("structure_version", REASON_STRUCTURE_VERSION_MISMATCH),
        ("identity_rule_version", REASON_IDENTITY_RULE_VERSION_MISMATCH),
    ):
        record_value = getattr(effective, attr)
        expected_value = getattr(expected, attr)
        if record_value is not None and expected_value is not None and record_value != expected_value:
            add(reason)
    record_metric = record.metric_code or (
        record.raw_row.metric_name if record.raw_row is not None else None
    )
    expected_tokens = _expected_metric_tokens(expected)
    if record_metric and expected_tokens:
        if _normalize_metric_token(record_metric) not in expected_tokens:
            add(REASON_METRIC_MISMATCH)
    return tuple(reasons)


def _record_matches_expected(record: RowEvidenceRecord, expected: RawRowRef) -> bool:
    """按记录自身可用的 record_ref/source_ref/版本精确匹配预期行。

    记录必须至少提供 ``record_ref`` 或 ``source_ref`` 之一作为定位标识；
    任一已提供字段与预期行不等即视为不匹配；记录自身顶层与 ``raw_row``
    自相矛盾时不归属到任何预期行。
    """
    if _record_internal_conflict_reasons(record):
        return False
    effective = _effective_record_raw(record)
    identified = False
    for attr in ("record_ref", "source_ref"):
        record_value = getattr(effective, attr)
        if record_value is not None:
            identified = True
            if record_value != getattr(expected, attr):
                return False
    if not identified:
        return False
    for attr in ("structure_version", "identity_rule_version"):
        record_value = getattr(effective, attr)
        if record_value is not None and record_value != getattr(expected, attr):
            return False
    return True


def reconcile_row_mapping(
    expected_rows: Sequence[RawRowRef],
    observed_records: Sequence[RowEvidenceRecord],
    *,
    expected_partitions: Sequence[str] = (),
    expected_total: int | None = None,
) -> RowMappingResult:
    """按 ``(partition, row_key)`` 对账冻结输入行与观测证据。

    - 每条预期输入行恰好一个处理状态：无观测为 ``missing``，多条观测为
      ``duplicate``，单条观测与预期来源/记录/版本/指标冲突时为
      ``evidence_conflict``，否则沿用其状态（``processed`` /
      ``identity_pending`` / ``failed`` / ``incomparable`` 等）；
    - 同一 ``(partition, row_key)`` 在预期输入中出现多次时，**不静默折叠**：
      每个重复输入项各保留一条独立结果并标记为 ``expected_duplicate``，
      观测按各自定位字段归属到对应输入项；顶层字段与 ``raw_row``
      自相矛盾的观测不归属到任何输入项，按冲突观测原始定位登记到
      ``conflict_rows`` / ``conflict_row_refs`` 并触发
      ``REASON_EVIDENCE_CONFLICT``（不计入 unattributed/重复观测统计）；
      其余无法归属/观测重复单独计数并暴露原因，整体标记为不可完成的对账；
    - 漏行与重复独立计数，绝不互抵；
    - 预期外行键记为未映射记录，保留原始定位；
    - 观测分区超出声明分区或声明分区与预期行分区不一致时标记异常；
    - ``expected_total is None`` 时 ``total_unknown=True``，不得宣称完整；
    - 仅当无任何异常、总量已知且与输入行数一致时 ``can_claim_full_scan=True``。
    """
    reasons: list[str] = []

    expected_by_key: dict[tuple[str, str], list[RawRowRef]] = {}
    for row in expected_rows:
        expected_by_key.setdefault((row.partition, row.row_key), []).append(row)

    expected_duplicate_keys = tuple(
        sorted(key for key, rows in expected_by_key.items() if len(rows) > 1)
    )
    expected_duplicate_row_refs = tuple(
        sorted(
            (row for key in expected_duplicate_keys for row in expected_by_key[key]),
            key=_raw_row_sort_key,
        )
    )
    expected_duplicate_rows = len(expected_duplicate_row_refs)
    if expected_duplicate_keys:
        reasons.append(REASON_EXPECTED_DUPLICATE_ROWS)

    observed_by_key: dict[tuple[str, str], list[RowEvidenceRecord]] = {}
    for record in observed_records:
        observed_by_key.setdefault((record.partition, record.row_key), []).append(record)

    sorted_expected_keys = sorted(expected_by_key)
    unmapped_keys = sorted(key for key in observed_by_key if key not in expected_by_key)

    entries: list[RowMappingEntry] = []
    missing_row_refs: list[RawRowRef] = []
    conflict_row_refs: list[RawRowRef] = []
    unattributed_records: list[RowEvidenceRecord] = []
    missing_rows = 0
    duplicate_rows = 0
    duplicate_extra_records = 0
    duplicate_source_values: set[str] = set()
    identity_pending_rows = 0
    processed_rows = 0
    failed_rows = 0
    incomparable_rows = 0
    conflict_rows = 0
    unprocessed_rows = 0
    expected_duplicate_extra_records = 0

    for key in sorted_expected_keys:
        expected_group = expected_by_key[key]
        records = sorted(observed_by_key.get(key, ()), key=_record_sort_key)

        if len(expected_group) > 1:
            # 预期输入行重复：每个输入项各生成一条独立的 expected_duplicate 结果，
            # 观测仅按该输入项自身定位归属，不复制整组计数。
            # 观测顶层字段与 raw_row 自相矛盾的，不归属到任何输入项，也不计入
            # unattributed，而是按该冲突观测的原始定位登记为证据冲突，避免把
            # 冲突掩盖成普通未归属；每条冲突观测只计 1，不按预期行重复计数。
            sorted_group = sorted(expected_group, key=_raw_row_sort_key)
            attributed: list[list[RowEvidenceRecord]] = [[] for _ in sorted_group]
            for record in records:
                if _record_internal_conflict_reasons(record):
                    conflict_rows += 1
                    conflict_row_refs.append(_raw_ref_from_record(record))
                    continue
                matched_indices = [
                    index
                    for index, candidate in enumerate(sorted_group)
                    if _record_matches_expected(record, candidate)
                ]
                if len(matched_indices) == 1:
                    attributed[matched_indices[0]].append(record)
                else:
                    unattributed_records.append(record)
            for expected_row, matched_records in zip(sorted_group, attributed):
                ordered_records = sorted(matched_records, key=_record_sort_key)
                if len(ordered_records) > 1:
                    extra = len(ordered_records) - 1
                    expected_duplicate_extra_records += extra
                    duplicate_extra_records += extra
                entries.append(
                    RowMappingEntry(
                        raw_row=expected_row,
                        status=ROW_EXPECTED_DUPLICATE,
                        observed_count=len(ordered_records),
                        candidate_refs=_distinct_sorted(
                            [record.candidate_ref for record in ordered_records]
                        ),
                        source_refs=_distinct_sorted(
                            [record.source_ref for record in ordered_records]
                        ),
                        record_refs=_distinct_sorted(
                            [record.record_ref for record in ordered_records]
                        ),
                    )
                )
            continue

        expected_row = expected_group[0]
        conflict_reasons: tuple[str, ...] = ()
        if not records:
            status = ROW_MISSING
            missing_rows += 1
            missing_row_refs.append(expected_row)
        elif len(records) > 1:
            status = ROW_DUPLICATE
            duplicate_rows += 1
            duplicate_extra_records += len(records) - 1
            for record in records:
                if record.source_ref:
                    duplicate_source_values.add(record.source_ref)
        else:
            record = records[0]
            conflict_reasons = _record_conflict_reasons(record, expected_row)
            if conflict_reasons:
                status = ROW_EVIDENCE_CONFLICT
                conflict_rows += 1
                conflict_row_refs.append(expected_row)
            else:
                status = record.status or ROW_PROCESSED
                if status == ROW_PROCESSED:
                    processed_rows += 1
                elif status == ROW_IDENTITY_PENDING:
                    identity_pending_rows += 1
                elif status == ROW_FAILED:
                    failed_rows += 1
                elif status == ROW_INCOMPARABLE:
                    incomparable_rows += 1
                else:
                    unprocessed_rows += 1

        entries.append(
            RowMappingEntry(
                raw_row=expected_row,
                status=status,
                observed_count=len(records),
                candidate_refs=_distinct_sorted([record.candidate_ref for record in records]),
                source_refs=_distinct_sorted([record.source_ref for record in records]),
                record_refs=_distinct_sorted([record.record_ref for record in records]),
                conflict_reasons=conflict_reasons,
            )
        )

    unattributed_by_key: dict[tuple[str, str], int] = {}
    for record in unattributed_records:
        key = (record.partition, record.row_key)
        unattributed_by_key[key] = unattributed_by_key.get(key, 0) + 1
    unattributed_duplicate_keys = tuple(
        sorted(key for key, count in unattributed_by_key.items() if count > 1)
    )
    unattributed_duplicate_rows = len(unattributed_duplicate_keys)
    unattributed_duplicate_extra_records = sum(
        unattributed_by_key[key] - 1 for key in unattributed_duplicate_keys
    )

    entries.sort(
        key=lambda entry: (
            _raw_row_sort_key(entry.raw_row),
            entry.status,
            entry.observed_count,
            entry.candidate_refs,
            entry.source_refs,
            entry.record_refs,
            entry.conflict_reasons,
        )
    )

    unmapped_records = tuple(
        sorted(
            (record for key in unmapped_keys for record in observed_by_key[key]),
            key=_record_sort_key,
        )
    )
    unmapped_rows = len(unmapped_records)

    declared_partitions = sorted(set(expected_partitions))
    expected_row_partitions = {row.partition for row in expected_rows}
    observed_partitions = {record.partition for record in observed_records}
    missing_partitions = tuple(
        partition for partition in declared_partitions if partition not in observed_partitions
    )
    declared_set = set(declared_partitions) if declared_partitions else expected_row_partitions
    unexpected_partitions = tuple(
        sorted(
            (observed_partitions | expected_row_partitions) - declared_set
        )
    )
    partition_set_mismatch = bool(declared_partitions) and expected_row_partitions != declared_set

    unique_candidates = len(
        {record.candidate_ref for record in observed_records if record.candidate_ref}
    )

    total_unknown = expected_total is None
    if total_unknown:
        reasons.append(GAP_UNKNOWN_TOTAL)
    elif expected_total != len(expected_rows):
        reasons.append(REASON_TOTAL_MISMATCH)

    if missing_rows:
        reasons.append(GAP_MISSING_ROWS)
    if duplicate_rows or expected_duplicate_extra_records:
        reasons.append(GAP_DUPLICATE_ROWS)
    if expected_duplicate_extra_records:
        reasons.append(REASON_DUPLICATE_OBSERVATIONS)
    if unattributed_records:
        reasons.append(REASON_UNATTRIBUTED_OBSERVATIONS)
    if unattributed_duplicate_rows:
        if GAP_DUPLICATE_ROWS not in reasons:
            reasons.append(GAP_DUPLICATE_ROWS)
        reasons.append(REASON_UNATTRIBUTED_DUPLICATE_OBSERVATIONS)
    if missing_partitions:
        reasons.append(GAP_MISSING_PARTITION)
    if unexpected_partitions or partition_set_mismatch:
        reasons.append(REASON_PARTITION_SET_MISMATCH)
    if unmapped_rows:
        reasons.append(REASON_UNMAPPED_ROWS)
    if conflict_rows:
        reasons.append(REASON_EVIDENCE_CONFLICT)
    if identity_pending_rows:
        reasons.append(REASON_IDENTITY_PENDING_ROWS)
    if failed_rows:
        reasons.append(REASON_FAILED_ROWS)
    if incomparable_rows:
        reasons.append(REASON_INCOMPARABLE_ROWS)
    if unprocessed_rows:
        reasons.append(REASON_UNPROCESSED_ROWS)

    partial = bool(reasons)
    can_claim_full_scan = (
        not partial
        and not total_unknown
        and expected_total == len(expected_rows)
        and expected_duplicate_rows == 0
        and expected_duplicate_extra_records == 0
        and not unattributed_records
        and missing_rows == 0
        and duplicate_rows == 0
        and conflict_rows == 0
        and unmapped_rows == 0
        and not missing_partitions
        and not unexpected_partitions
        and not partition_set_mismatch
        and processed_rows == len(expected_rows)
    )

    return RowMappingResult(
        input_rows=len(expected_rows),
        observed_rows=len(observed_records),
        unique_candidates=unique_candidates,
        duplicate_sources=len(duplicate_source_values),
        duplicate_extra_records=duplicate_extra_records,
        identity_pending_rows=identity_pending_rows,
        processed_rows=processed_rows,
        failed_rows=failed_rows,
        incomparable_rows=incomparable_rows,
        conflict_rows=conflict_rows,
        missing_rows=missing_rows,
        duplicate_rows=duplicate_rows,
        expected_duplicate_rows=expected_duplicate_rows,
        expected_duplicate_extra_records=expected_duplicate_extra_records,
        unattributed_observations=len(unattributed_records),
        unattributed_duplicate_rows=unattributed_duplicate_rows,
        unattributed_duplicate_extra_records=unattributed_duplicate_extra_records,
        unattributed_duplicate_keys=unattributed_duplicate_keys,
        unmapped_rows=unmapped_rows,
        missing_partitions=missing_partitions,
        unexpected_partitions=unexpected_partitions,
        conflict_row_refs=tuple(sorted(conflict_row_refs, key=_raw_row_sort_key)),
        missing_row_refs=tuple(sorted(missing_row_refs, key=_raw_row_sort_key)),
        expected_duplicate_keys=expected_duplicate_keys,
        expected_duplicate_row_refs=expected_duplicate_row_refs,
        rows=tuple(entries),
        unmapped_records=unmapped_records,
        unattributed_records=tuple(sorted(unattributed_records, key=_record_sort_key)),
        observed_records=tuple(sorted(observed_records, key=_record_sort_key)),
        expected_total=expected_total,
        expected_partitions=tuple(declared_partitions),
        partial=partial,
        can_claim_full_scan=can_claim_full_scan,
        total_unknown=total_unknown,
        reasons=tuple(reasons),
    )


def _record_field_values(record: RowEvidenceRecord, field: str) -> tuple[str, ...]:
    """返回记录顶层字段与 ``record.raw_row`` 同名字段的非空候选值集合。"""
    values: list[str] = []
    top_value = getattr(record, field, None)
    if top_value:
        values.append(top_value)
    if record.raw_row is not None:
        raw_value = getattr(record.raw_row, field, None)
        if raw_value and raw_value not in values:
            values.append(raw_value)
    return tuple(values)


def _record_location_conflicts(record: RowEvidenceRecord) -> tuple[str, ...]:
    """记录顶层定位字段与其 ``raw_row`` 冲突的字段名。"""
    raw = record.raw_row
    if raw is None:
        return ()
    conflicts: list[str] = []
    for field_name in ("partition", "row_key", "record_ref", "source_ref"):
        top_value = getattr(record, field_name, None)
        raw_value = getattr(raw, field_name, None)
        if top_value and raw_value and top_value != raw_value:
            conflicts.append(field_name)
    return tuple(conflicts)


def trace_unmapped_record(
    result: RowMappingResult,
    *,
    record_ref: str | None = None,
    row_key: str | None = None,
    partition: str | None = None,
    source_ref: str | None = None,
) -> UnmappedTrace:
    """给定未映射/异常记录，追回其完整 ``RawRowRef``。

    优先匹配未映射记录；未命中时再在所有观测记录中查找（用于映射失败的
    预期行）。查询条件（``partition`` / ``row_key`` / ``record_ref`` /
    ``source_ref``）同时匹配记录顶层字段与 ``record.raw_row`` 内同名字段；
    记录顶层与 ``raw_row`` 定位冲突时按歧义处理，不在两者间任取。仅按
    ``row_key`` 查询时不会在多条匹配中任选第一条：一旦命中多条（例如跨
    分区同 ``row_key``），返回明确歧义失败结果（``found=False``、
    ``reason``、``matched_count`` 与 ``candidates``），不给出确定单条结果；
    提供 ``partition`` 可精确限定查询范围。记录自身缺少完整定位
    （至少 ``source_ref`` 与 ``record_ref`` 或等价 ``raw_row``）时返回
    ``TRACE_INCOMPLETE_LOCATION``。预期键重复时仅能按记录定位唯一匹配到
    对应预期行后才补全，否则不拼接他人版本并返回歧义结果；预期键唯一时
    同样先校验记录与预期行的来源/记录引用/版本定位兼容，兼容才补全缺失
    字段，不兼容时仅返回观测记录自身定位，不拼接异源版本。
    """
    if record_ref is None and source_ref is None and row_key is None:
        return UnmappedTrace(reason=REASON_TRACE_QUERY_REQUIRED)

    def matches(record: RowEvidenceRecord) -> bool:
        if partition is not None and partition not in _record_field_values(record, "partition"):
            return False
        if record_ref is not None and record_ref not in _record_field_values(record, "record_ref"):
            return False
        if source_ref is not None and source_ref not in _record_field_values(record, "source_ref"):
            return False
        if row_key is not None and row_key not in _record_field_values(record, "row_key"):
            return False
        return True

    unmatched_matches = sorted(
        (record for record in result.unmapped_records if matches(record)),
        key=_record_sort_key,
    )
    all_matches = sorted(
        (record for record in result.observed_records if matches(record)),
        key=_record_sort_key,
    )
    candidates = unmatched_matches or all_matches
    if not candidates:
        return UnmappedTrace(reason=REASON_TRACE_RECORD_NOT_FOUND)

    ambiguous_matches = unmatched_matches if len(unmatched_matches) > 1 else all_matches
    if len(unmatched_matches) > 1 or len(all_matches) > 1:
        return UnmappedTrace(
            reason=REASON_TRACE_AMBIGUOUS,
            matched_count=len(ambiguous_matches),
            candidates=tuple(ambiguous_matches),
        )

    record = candidates[0]
    if _record_location_conflicts(record):
        return UnmappedTrace(
            reason=REASON_TRACE_AMBIGUOUS,
            matched_count=len(candidates),
            candidates=tuple(candidates),
        )
    own_raw_row = _raw_ref_from_record(record, None)
    if not own_raw_row.source_ref or not own_raw_row.record_ref:
        return UnmappedTrace(
            record=record,
            reason=REASON_TRACE_INCOMPLETE_LOCATION,
            matched_count=len(candidates),
            candidates=tuple(candidates),
        )

    expected_by_key: dict[tuple[str, str], list[RawRowRef]] = {}
    for entry in result.rows:
        key = (entry.raw_row.partition, entry.raw_row.row_key)
        bucket = expected_by_key.setdefault(key, [])
        if entry.raw_row not in bucket:
            bucket.append(entry.raw_row)

    effective_partition = record.partition or own_raw_row.partition
    effective_row_key = record.row_key or own_raw_row.row_key
    expected_candidates = expected_by_key.get((effective_partition, effective_row_key), [])
    expected_row: RawRowRef | None = None
    if len(expected_candidates) == 1:
        candidate = expected_candidates[0]
        # 唯一预期行也必须先验证定位兼容：观测记录的来源/记录引用/版本
        # 与预期行不一致时，不得把预期行身份/版本拼接到异源观测上，只保留
        # 观测记录自身定位（expected_row 保持 None）。
        if _record_matches_expected(record, candidate):
            expected_row = candidate
    elif len(expected_candidates) > 1:
        matched_expected = [
            candidate
            for candidate in expected_candidates
            if _record_matches_expected(record, candidate)
        ]
        if len(matched_expected) == 1:
            expected_row = matched_expected[0]
        else:
            return UnmappedTrace(
                record=record,
                reason=REASON_TRACE_AMBIGUOUS,
                matched_count=len(matched_expected) or len(expected_candidates),
                candidates=tuple(candidates),
            )

    return UnmappedTrace(
        raw_row=_raw_ref_from_record(record, expected_row),
        record=record,
        matched_count=len(candidates),
    )


def _metadata_value(metadata: Any, *names: str) -> Any:
    """从字段映射或对象元数据中按顺序取第一个非空字段。"""
    for name in names:
        if isinstance(metadata, Mapping):
            if name in metadata and metadata[name] is not None:
                return metadata[name]
        else:
            value = getattr(metadata, name, None)
            if value is not None:
                return value
    return None


def _add_reason(reasons: list[str], reason: str) -> None:
    """去重追加原因码。"""
    if reason not in reasons:
        reasons.append(reason)


#: Artifact/Task 元数据可声明并与引用/原始行核对的归属字段。
_OWNERSHIP_FIELDS = (
    "partition",
    "row_key",
    "record_ref",
    "source_ref",
    "structure_version",
    "identity_rule_version",
    "artifact_ref",
    "task_ref",
)


def _is_structured_metadata(metadata: Any) -> bool:
    """判断元数据是否为可读取字段的映射/对象（忽略标量与空值）。"""
    if metadata is None:
        return False
    if isinstance(metadata, (str, bytes, int, float, bool)):
        return False
    return True


def _metadata_versions(metadata: Any, *names: str) -> list[Any]:
    """读取元数据中所有已声明的版本值（按字段名顺序，忽略缺失）。"""
    versions: list[Any] = []
    if not _is_structured_metadata(metadata):
        return versions
    for name in names:
        value = _metadata_value(metadata, name)
        if value is not None:
            versions.append(value)
    return versions


def _ownership_basis_values(
    reference: Any,
    known_row: RawRowRef | None,
    peer_metadata: Any,
    field: str,
) -> list[Any]:
    """收集可核验元数据归属声明的依据值（引用 / 已知原始行 / 对端元数据）。"""
    values: list[Any] = []
    reference_value = getattr(reference, field, None)
    if reference_value is not None:
        values.append(reference_value)
    if known_row is not None:
        known_value = getattr(known_row, field, None)
        if known_value is not None:
            values.append(known_value)
    if _is_structured_metadata(peer_metadata):
        peer_value = _metadata_value(peer_metadata, field)
        if peer_value is not None:
            values.append(peer_value)
    return values


def _check_ref_metadata(
    *,
    kind: str,
    reference: Any,
    metadata: Any,
    known_row: RawRowRef | None,
    reasons: list[str],
    peer_metadata: Any = None,
) -> None:
    """核对 Artifact/Task 元数据声明的版本与归属一致性。

    元数据声明的每个归属/关联字段都必须有可核验的匹配依据（引用或
    known_row 或对端元数据），无依据或与任一依据不符均拒绝。
    """
    if not _is_structured_metadata(metadata):
        return
    mismatch_reason = (
        REASON_ARTIFACT_REF_MISMATCH if kind == "artifact" else REASON_TASK_REF_MISMATCH
    )
    version_mismatch_reason = (
        REASON_ARTIFACT_VERSION_MISMATCH
        if kind == "artifact"
        else REASON_TASK_VERSION_MISMATCH
    )
    version_names = (
        ("version", "artifact_version") if kind == "artifact" else ("version", "task_version")
    )
    metadata_versions = _metadata_versions(metadata, *version_names)
    if metadata_versions:
        reference_version = getattr(reference, f"{kind}_version", None)
        if reference_version is None or any(
            str(reference_version) != str(value) for value in metadata_versions
        ):
            _add_reason(reasons, version_mismatch_reason)
    # 元数据若声明了对端版本，也须与引用上的对端版本一致。
    peer_kind = "task" if kind == "artifact" else "artifact"
    peer_version_fields = ("task_version",) if peer_kind == "task" else ("artifact_version",)
    for peer_version_value in _metadata_versions(metadata, *peer_version_fields):
        reference_peer_version = getattr(reference, f"{peer_kind}_version", None)
        if reference_peer_version is not None and str(reference_peer_version) != str(
            peer_version_value
        ):
            _add_reason(
                reasons,
                REASON_TASK_VERSION_MISMATCH
                if peer_kind == "task"
                else REASON_ARTIFACT_VERSION_MISMATCH,
            )
    for field in _OWNERSHIP_FIELDS:
        metadata_field_value = _metadata_value(metadata, field)
        if metadata_field_value is None:
            continue
        basis_values = _ownership_basis_values(reference, known_row, peer_metadata, field)
        if not basis_values or any(value != metadata_field_value for value in basis_values):
            _add_reason(reasons, mismatch_reason)
            if field == "task_ref" and kind != "task":
                _add_reason(reasons, REASON_TASK_REF_MISMATCH)
            elif field == "artifact_ref" and kind != "artifact":
                _add_reason(reasons, REASON_ARTIFACT_REF_MISMATCH)


def _check_cross_metadata(
    artifact_meta: Any,
    task_meta: Any,
    reference: Any,
    reasons: list[str],
) -> None:
    """核对 Artifact 与 Task 元数据彼此声明的归属字段与交叉版本一致性。"""
    if not (
        _is_structured_metadata(artifact_meta) or _is_structured_metadata(task_meta)
    ):
        return
    if _is_structured_metadata(artifact_meta) and _is_structured_metadata(task_meta):
        for field in _OWNERSHIP_FIELDS:
            artifact_value = _metadata_value(artifact_meta, field)
            task_value = _metadata_value(task_meta, field)
            if artifact_value is None or task_value is None:
                continue
            if artifact_value != task_value:
                _add_reason(reasons, REASON_ARTIFACT_REF_MISMATCH)
                _add_reason(reasons, REASON_TASK_REF_MISMATCH)

    artifact_task_versions = _metadata_versions(artifact_meta, "task_version")
    if artifact_task_versions:
        task_basis = _metadata_versions(task_meta, "version", "task_version")
        reference_task_version = getattr(reference, "task_version", None)
        if reference_task_version is not None:
            task_basis.append(reference_task_version)
        if not task_basis or any(
            str(declared) != str(basis)
            for declared in artifact_task_versions
            for basis in task_basis
        ) or len({str(value) for value in artifact_task_versions}) > 1:
            _add_reason(reasons, REASON_TASK_VERSION_MISMATCH)

    task_artifact_versions = _metadata_versions(task_meta, "artifact_version")
    if task_artifact_versions:
        artifact_basis = _metadata_versions(artifact_meta, "version", "artifact_version")
        reference_artifact_version = getattr(reference, "artifact_version", None)
        if reference_artifact_version is not None:
            artifact_basis.append(reference_artifact_version)
        if not artifact_basis or any(
            str(declared) != str(basis)
            for declared in task_artifact_versions
            for basis in artifact_basis
        ) or len({str(value) for value in task_artifact_versions}) > 1:
            _add_reason(reasons, REASON_ARTIFACT_VERSION_MISMATCH)


def _resolve_ref_metadata(
    refs: Sequence[str] | Mapping[str, Any],
    ref: str | None,
) -> tuple[bool, Any]:
    """从序列或映射形态的引用清单中查找引用，返回 (存在, 元数据)。"""
    if ref is None:
        return False, None
    if isinstance(refs, Mapping):
        if ref in refs:
            return True, refs[ref]
        return False, None
    for item in refs:
        if item == ref:
            return True, None
    return False, None


def validate_external_row_reference(
    reference: ExternalRowReference | RawRowRef | Any,
    *,
    known_raw_rows: Sequence[RawRowRef] | Mapping[Any, RawRowRef],
    artifact_refs: Sequence[str] | Mapping[str, Any] = (),
    task_refs: Sequence[str] | Mapping[str, Any] = (),
) -> ExternalReferenceValidation:
    """校验外部已回填数据的行/Artifact/Task 引用。

    只校验引用存在与版本、身份、归属一致，**不虚构 Task**：外部导入允许
    ``task_ref is None``，但无论是否提供 ``task_ref``，都必须保留
    ``batch_ref`` 与 ``source_ref``；非外部来源缺少 ``task_ref`` 直接拒绝。
    Artifact/Task 引用既可以是字符串序列，也可以是 ``ref -> 元数据`` 映射；
    元数据声明版本或归属信息时，引用必须提供版本且相等，归属字段须与
    引用、已知原始行及彼此一致。同一原始行键存在多个不同候选时按引用
    定位字段精确消歧，无法唯一匹配返回 ``RAW_ROW_AMBIGUOUS``。
    """
    reasons: list[str] = []

    known_values: list[RawRowRef] = []
    if isinstance(known_raw_rows, Mapping):
        for value in known_raw_rows.values():
            if isinstance(value, RawRowRef):
                known_values.append(value)
            elif isinstance(value, (list, tuple)):
                known_values.extend(item for item in value if isinstance(item, RawRowRef))
    else:
        known_values.extend(known_raw_rows)
    known_by_key: dict[tuple[str, str], list[RawRowRef]] = {}
    for row in known_values:
        key = (row.partition, row.row_key)
        bucket = known_by_key.setdefault(key, [])
        if row not in bucket:
            bucket.append(row)

    partition = getattr(reference, "partition", None)
    row_key = getattr(reference, "row_key", None)
    source_ref = getattr(reference, "source_ref", None)
    record_ref = getattr(reference, "record_ref", None)
    structure_version = getattr(reference, "structure_version", None)
    identity_rule_version = getattr(reference, "identity_rule_version", None)
    artifact_ref = getattr(reference, "artifact_ref", None)
    artifact_version = getattr(reference, "artifact_version", None)
    task_ref = getattr(reference, "task_ref", None)
    task_version = getattr(reference, "task_version", None)
    batch_ref = getattr(reference, "batch_ref", None)
    external = bool(getattr(reference, "external", False))

    known_row: RawRowRef | None = None
    if not partition or not row_key:
        _add_reason(reasons, REASON_RAW_ROW_KEY_MISSING)
    else:
        candidates = known_by_key.get((partition, row_key), [])
        if not candidates:
            _add_reason(reasons, REASON_RAW_ROW_NOT_FOUND)
        elif len(candidates) == 1:
            known_row = candidates[0]
        else:
            disambiguators = (
                ("record_ref", record_ref),
                ("source_ref", source_ref),
                ("structure_version", structure_version),
                ("identity_rule_version", identity_rule_version),
            )
            matched = [
                candidate
                for candidate in candidates
                if all(
                    value is None or value == getattr(candidate, field)
                    for field, value in disambiguators
                )
            ]
            if len(matched) == 1:
                known_row = matched[0]
            else:
                _add_reason(reasons, REASON_RAW_ROW_AMBIGUOUS)
        if known_row is not None:
            if source_ref is not None and source_ref != known_row.source_ref:
                _add_reason(reasons, REASON_SOURCE_REF_MISMATCH)
            if record_ref is not None and record_ref != known_row.record_ref:
                _add_reason(reasons, REASON_RECORD_REF_MISMATCH)
            if structure_version != known_row.structure_version:
                _add_reason(reasons, REASON_STRUCTURE_VERSION_MISMATCH)
            if identity_rule_version != known_row.identity_rule_version:
                _add_reason(reasons, REASON_IDENTITY_RULE_VERSION_MISMATCH)

    artifact_found, artifact_meta = _resolve_ref_metadata(artifact_refs, artifact_ref)
    task_found, task_meta = _resolve_ref_metadata(task_refs, task_ref)
    if not artifact_ref:
        _add_reason(reasons, REASON_ARTIFACT_REF_MISSING)
    elif not artifact_found:
        _add_reason(reasons, REASON_ARTIFACT_REF_NOT_FOUND)
    else:
        _check_ref_metadata(
            kind="artifact",
            reference=reference,
            metadata=artifact_meta,
            known_row=known_row,
            reasons=reasons,
            peer_metadata=task_meta if task_found else None,
        )

    if task_ref:
        if not task_found:
            _add_reason(reasons, REASON_TASK_REF_NOT_FOUND)
        else:
            _check_ref_metadata(
                kind="task",
                reference=reference,
                metadata=task_meta,
                known_row=known_row,
                reasons=reasons,
                peer_metadata=artifact_meta if artifact_found else None,
            )
    elif not external:
        _add_reason(reasons, REASON_TASK_REF_MISSING)

    if artifact_found or task_found:
        _check_cross_metadata(
            artifact_meta if artifact_found else None,
            task_meta if task_found else None,
            reference,
            reasons,
        )

    if external:
        if not batch_ref:
            _add_reason(reasons, REASON_BATCH_REF_MISSING)
        if not source_ref:
            _add_reason(reasons, REASON_SOURCE_REF_MISSING)

    return ExternalReferenceValidation(
        valid=not reasons,
        reasons=tuple(reasons),
        raw_row=known_row,
        external=external,
        batch_ref=batch_ref,
        task_ref=task_ref,
        task_version=task_version,
        artifact_ref=artifact_ref,
        artifact_version=artifact_version,
    )
