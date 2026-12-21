"""行级证据映射与对账（DD09 / 设计 §8 候选与证据链，纯逻辑）。

本模块不依赖数据库与网络，只做行级证据的纯内存计算：

- 以 ``(partition, row_key)`` 为键对账冻结输入行清单与观测到的行级证据；
- 每条预期输入行恰好一个处理状态（missing / duplicate / processed /
  identity_pending / failed / incomparable 等）；
- **漏行与重复各自独立计数，绝不互抵**；任何异常只交付部分结果，
  禁止宣称全库结论；
- 总量未知时明确标记 ``total_unknown``，同样不得宣称完整；
- 未映射/异常记录保留完整原始行定位（分区、行键、来源引用、记录引用、
  结构版本、身份规则版本），可通过 :func:`trace_unmapped_record` 追回；
- 外部已回填数据只校验引用存在与版本/身份一致，**不虚构 Task**。
"""

from __future__ import annotations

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

#: 对账异常/原因码（补充 coverage.GAP_* 未覆盖的口径）。
REASON_UNMAPPED_ROWS = "UNMAPPED_ROWS"
REASON_TOTAL_MISMATCH = "TOTAL_MISMATCH"
REASON_EXPECTED_DUPLICATE_ROWS = "EXPECTED_DUPLICATE_ROWS"
REASON_IDENTITY_PENDING_ROWS = "IDENTITY_PENDING_ROWS"
REASON_FAILED_ROWS = "FAILED_ROWS"
REASON_INCOMPARABLE_ROWS = "INCOMPARABLE_ROWS"
REASON_UNPROCESSED_ROWS = "UNPROCESSED_ROWS"

#: 预期输入行本身重复（同一 ``(partition, row_key)`` 出现多次）时的行状态。
ROW_EXPECTED_DUPLICATE = "expected_duplicate"

#: 追溯失败原因码。
REASON_TRACE_QUERY_REQUIRED = "TRACE_QUERY_REQUIRED"
REASON_TRACE_RECORD_NOT_FOUND = "TRACE_RECORD_NOT_FOUND"
REASON_TRACE_AMBIGUOUS = "TRACE_AMBIGUOUS_MATCH"

#: 外部引用校验原因码。
REASON_RAW_ROW_KEY_MISSING = "RAW_ROW_KEY_MISSING"
REASON_RAW_ROW_NOT_FOUND = "RAW_ROW_NOT_FOUND"
REASON_SOURCE_REF_MISMATCH = "SOURCE_REF_MISMATCH"
REASON_RECORD_REF_MISMATCH = "RECORD_REF_MISMATCH"
REASON_STRUCTURE_VERSION_MISMATCH = "STRUCTURE_VERSION_MISMATCH"
REASON_IDENTITY_RULE_VERSION_MISMATCH = "IDENTITY_RULE_VERSION_MISMATCH"
REASON_ARTIFACT_REF_MISSING = "ARTIFACT_REF_MISSING"
REASON_ARTIFACT_REF_NOT_FOUND = "ARTIFACT_REF_NOT_FOUND"
REASON_TASK_REF_MISSING = "TASK_REF_MISSING"
REASON_TASK_REF_NOT_FOUND = "TASK_REF_NOT_FOUND"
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


@dataclass(frozen=True, slots=True)
class RowMappingResult:
    """行级映射对账结果（各口径独立计数，漏行与重复不互抵）。"""

    input_rows: int = 0
    observed_rows: int = 0
    unique_candidates: int = 0
    duplicate_sources: int = 0
    duplicate_extra_records: int = 0
    identity_pending_rows: int = 0
    processed_rows: int = 0
    failed_rows: int = 0
    incomparable_rows: int = 0
    missing_rows: int = 0
    duplicate_rows: int = 0
    expected_duplicate_rows: int = 0
    unmapped_rows: int = 0
    missing_partitions: tuple[str, ...] = ()
    missing_row_refs: tuple[RawRowRef, ...] = ()
    expected_duplicate_keys: tuple[tuple[str, str], ...] = ()
    expected_duplicate_row_refs: tuple[RawRowRef, ...] = ()
    rows: tuple[RowMappingEntry, ...] = ()
    unmapped_records: tuple[RowEvidenceRecord, ...] = ()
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
    ``source_ref`` 以展示批次和来源。
    """

    partition: str
    row_key: str
    source_ref: str | None = None
    record_ref: str | None = None
    structure_version: str | None = None
    identity_rule_version: str | None = None
    artifact_ref: str | None = None
    task_ref: str | None = None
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
    artifact_ref: str | None = None


def _record_sort_key(record: RowEvidenceRecord) -> tuple[str, str, str, str, str, str]:
    """观测记录稳定排序键（确定性输出）。"""
    return (
        record.partition,
        record.row_key,
        record.record_ref or "",
        record.source_ref or "",
        record.candidate_ref or "",
        record.status,
    )


def _raw_row_sort_key(row: RawRowRef) -> tuple[str, ...]:
    """预期输入行稳定排序键（确定性输出，含重复输入项）。"""
    return (
        row.partition,
        row.row_key,
        row.source_ref or "",
        row.record_ref or "",
        row.structure_version or "",
        row.identity_rule_version or "",
        row.expected_metric or "",
        row.metric_name or "",
    )


def _distinct_sorted(values: Sequence[str | None]) -> tuple[str, ...]:
    """去空并稳定排序。"""
    return tuple(sorted({value for value in values if value}))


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
        partition=record.partition,
        row_key=record.row_key,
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


def reconcile_row_mapping(
    expected_rows: Sequence[RawRowRef],
    observed_records: Sequence[RowEvidenceRecord],
    *,
    expected_partitions: Sequence[str] = (),
    expected_total: int | None = None,
) -> RowMappingResult:
    """按 ``(partition, row_key)`` 对账冻结输入行与观测证据。

    - 每条预期输入行恰好一个处理状态：无观测为 ``missing``，多条观测为
      ``duplicate``，单条观测沿用其状态（``processed`` / ``identity_pending``
      / ``failed`` / ``incomparable`` 等）；
    - 同一 ``(partition, row_key)`` 在预期输入中出现多次时，**不静默折叠**：
      每个重复输入项各保留一条独立结果并标记为 ``expected_duplicate``，
      同时列出重复键与涉及输入项，整体标记为不可完成的对账；
    - 漏行与重复独立计数，绝不互抵；
    - 预期外行键记为未映射记录，保留原始定位；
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
    missing_rows = 0
    duplicate_rows = 0
    duplicate_extra_records = 0
    duplicate_source_values: set[str] = set()
    identity_pending_rows = 0
    processed_rows = 0
    failed_rows = 0
    incomparable_rows = 0
    unprocessed_rows = 0

    for key in sorted_expected_keys:
        expected_group = expected_by_key[key]
        records = sorted(observed_by_key.get(key, ()), key=_record_sort_key)

        if len(expected_group) > 1:
            # 预期输入行重复：每个输入项各生成一条独立的 expected_duplicate 结果，
            # 不折叠、不参与缺失/重复观测计数，也不宣称完整。
            for expected_row in sorted(expected_group, key=_raw_row_sort_key):
                entries.append(
                    RowMappingEntry(
                        raw_row=expected_row,
                        status=ROW_EXPECTED_DUPLICATE,
                        observed_count=len(records),
                        candidate_refs=_distinct_sorted([record.candidate_ref for record in records]),
                        source_refs=_distinct_sorted([record.source_ref for record in records]),
                        record_refs=_distinct_sorted([record.record_ref for record in records]),
                    )
                )
            continue

        expected_row = expected_group[0]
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
            )
        )

    entries.sort(key=lambda entry: _raw_row_sort_key(entry.raw_row))

    unmapped_records = tuple(
        sorted(
            (record for key in unmapped_keys for record in observed_by_key[key]),
            key=_record_sort_key,
        )
    )
    unmapped_rows = len(unmapped_records)

    declared_partitions = sorted(set(expected_partitions))
    observed_partitions = {record.partition for record in observed_records}
    missing_partitions = tuple(
        partition for partition in declared_partitions if partition not in observed_partitions
    )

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
    if duplicate_rows:
        reasons.append(GAP_DUPLICATE_ROWS)
    if missing_partitions:
        reasons.append(GAP_MISSING_PARTITION)
    if unmapped_rows:
        reasons.append(REASON_UNMAPPED_ROWS)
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
        and missing_rows == 0
        and duplicate_rows == 0
        and unmapped_rows == 0
        and not missing_partitions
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
        missing_rows=missing_rows,
        duplicate_rows=duplicate_rows,
        expected_duplicate_rows=expected_duplicate_rows,
        unmapped_rows=unmapped_rows,
        missing_partitions=missing_partitions,
        missing_row_refs=tuple(sorted(missing_row_refs, key=lambda row: (row.partition, row.row_key))),
        expected_duplicate_keys=expected_duplicate_keys,
        expected_duplicate_row_refs=expected_duplicate_row_refs,
        rows=tuple(entries),
        unmapped_records=unmapped_records,
        observed_records=tuple(sorted(observed_records, key=_record_sort_key)),
        expected_total=expected_total,
        expected_partitions=tuple(declared_partitions),
        partial=partial,
        can_claim_full_scan=can_claim_full_scan,
        total_unknown=total_unknown,
        reasons=tuple(reasons),
    )


def trace_unmapped_record(
    result: RowMappingResult,
    *,
    record_ref: str | None = None,
    row_key: str | None = None,
    partition: str | None = None,
) -> UnmappedTrace:
    """给定未映射/异常记录，追回其完整 ``RawRowRef``。

    优先匹配未映射记录；未命中时再在所有观测记录中查找（用于映射失败的
    预期行）。仅按 ``row_key`` 查询时不会在多条匹配中任选第一条：一旦命中
    多条（例如跨分区同 ``row_key``），返回明确歧义失败结果（``found=False``、
    ``reason``、``matched_count`` 与 ``candidates``），不给出确定单条结果；
    提供 ``partition`` 可精确限定查询范围。找不到时返回空 ``raw_row`` 并给出
    原因码。
    """
    if record_ref is None and row_key is None:
        return UnmappedTrace(reason=REASON_TRACE_QUERY_REQUIRED)

    def matches(record: RowEvidenceRecord) -> bool:
        if partition is not None and record.partition != partition:
            return False
        if record_ref is not None and record.record_ref != record_ref:
            return False
        if row_key is not None and record.row_key != row_key:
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
    expected_lookup = {(entry.raw_row.partition, entry.raw_row.row_key): entry.raw_row for entry in result.rows}
    expected_row = expected_lookup.get((record.partition, record.row_key))
    return UnmappedTrace(
        raw_row=_raw_ref_from_record(record, expected_row),
        record=record,
        matched_count=len(candidates),
    )


def validate_external_row_reference(
    reference: ExternalRowReference | RawRowRef | Any,
    *,
    known_raw_rows: Sequence[RawRowRef] | Mapping[Any, RawRowRef],
    artifact_refs: Sequence[str] | Mapping[str, Any] = (),
    task_refs: Sequence[str] | Mapping[str, Any] = (),
) -> ExternalReferenceValidation:
    """校验外部已回填数据的行/Artifact/Task 引用。

    只校验引用存在与版本、身份一致，**不虚构 Task**：外部导入允许
    ``task_ref is None``，但无论是否提供 ``task_ref``，都必须保留
    ``batch_ref`` 与 ``source_ref``；非外部来源缺少 ``task_ref`` 直接拒绝。
    """
    reasons: list[str] = []

    known_values = (
        list(known_raw_rows.values()) if isinstance(known_raw_rows, Mapping) else list(known_raw_rows)
    )
    known_by_key = {(row.partition, row.row_key): row for row in known_values}

    partition = getattr(reference, "partition", None)
    row_key = getattr(reference, "row_key", None)
    source_ref = getattr(reference, "source_ref", None)
    record_ref = getattr(reference, "record_ref", None)
    structure_version = getattr(reference, "structure_version", None)
    identity_rule_version = getattr(reference, "identity_rule_version", None)
    artifact_ref = getattr(reference, "artifact_ref", None)
    task_ref = getattr(reference, "task_ref", None)
    batch_ref = getattr(reference, "batch_ref", None)
    external = bool(getattr(reference, "external", False))

    known_row: RawRowRef | None = None
    if not partition or not row_key:
        reasons.append(REASON_RAW_ROW_KEY_MISSING)
    else:
        known_row = known_by_key.get((partition, row_key))
        if known_row is None:
            reasons.append(REASON_RAW_ROW_NOT_FOUND)
        else:
            if source_ref is not None and source_ref != known_row.source_ref:
                reasons.append(REASON_SOURCE_REF_MISMATCH)
            if record_ref is not None and record_ref != known_row.record_ref:
                reasons.append(REASON_RECORD_REF_MISMATCH)
            if structure_version != known_row.structure_version:
                reasons.append(REASON_STRUCTURE_VERSION_MISMATCH)
            if identity_rule_version != known_row.identity_rule_version:
                reasons.append(REASON_IDENTITY_RULE_VERSION_MISMATCH)

    artifact_set = set(artifact_refs.keys()) if isinstance(artifact_refs, Mapping) else set(artifact_refs)
    if not artifact_ref:
        reasons.append(REASON_ARTIFACT_REF_MISSING)
    elif artifact_ref not in artifact_set:
        reasons.append(REASON_ARTIFACT_REF_NOT_FOUND)

    task_set = set(task_refs.keys()) if isinstance(task_refs, Mapping) else set(task_refs)
    if task_ref:
        if task_ref not in task_set:
            reasons.append(REASON_TASK_REF_NOT_FOUND)
    elif not external:
        reasons.append(REASON_TASK_REF_MISSING)
    if external:
        if not batch_ref:
            reasons.append(REASON_BATCH_REF_MISSING)
        if not source_ref:
            reasons.append(REASON_SOURCE_REF_MISSING)

    return ExternalReferenceValidation(
        valid=not reasons,
        reasons=tuple(reasons),
        raw_row=known_row,
        external=external,
        batch_ref=batch_ref,
        task_ref=task_ref,
        artifact_ref=artifact_ref,
    )
