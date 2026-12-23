"""覆盖与可比性检查（DD09 / 设计 §8，纯逻辑）。

对账要求每条输入恰好一个处理状态；比对预期分区集合与行键集合，重复与漏行
不能互抵；覆盖异常只交付部分结果，禁止全库结论；总量无法确认时明确标为未知。
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass, field

#: 整体覆盖结论。
COVERAGE_COMPLETE = "complete"
COVERAGE_PARTIAL = "partial"
COVERAGE_UNKNOWN = "unknown"

#: 覆盖异常原因码（示例）。
GAP_MISSING_ROWS = "MISSING_ROWS"
GAP_DUPLICATE_ROWS = "DUPLICATE_ROWS"
GAP_MISSING_PARTITION = "MISSING_PARTITION"
GAP_UNKNOWN_TOTAL = "UNKNOWN_TOTAL"
GAP_UNEXPECTED_ROWS = "UNEXPECTED_ROWS"
GAP_IDENTITY_PENDING_ROWS = "IDENTITY_PENDING_ROWS"
GAP_EXPECTED_TOTAL_MISMATCH = "EXPECTED_TOTAL_MISMATCH"

RowKey = tuple[str, str] | str


@dataclass(frozen=True)
class CoverageReport:
    """覆盖对账结果；覆盖异常时 ``partial`` 为真，禁止宣称全库结论。"""

    snapshot_ref: str
    status: str = COVERAGE_UNKNOWN
    expected_total: int | None = None
    observed_total: int = 0
    matched_rows: int = 0
    missing_rows: int = 0
    duplicate_rows: int = 0
    identity_pending_rows: int = 0
    missing_partitions: tuple[str, ...] = ()
    reasons: tuple[str, ...] = ()
    partial: bool = False
    notes: tuple[str, ...] = field(default_factory=tuple)


def _normalize_row_key(key: RowKey) -> tuple[str, str] | str:
    if isinstance(key, tuple):
        if len(key) == 2:
            return (str(key[0]), str(key[1]))
        raise ValueError(f"行键元组必须为 (partition, row_key)：{key!r}")
    text = str(key).strip()
    if not text:
        raise ValueError("行键不能为空")
    return text


def _partition_of(key: tuple[str, str] | str) -> str | None:
    return key[0] if isinstance(key, tuple) else None


def evaluate_coverage(
    *,
    snapshot_ref: str,
    expected_row_keys: Sequence[RowKey] = (),
    observed_row_keys: Sequence[RowKey] = (),
    expected_partitions: Sequence[str] = (),
    observed_partitions: Sequence[str] | None = None,
    expected_total: int | None = None,
    identity_pending_rows: int = 0,
) -> CoverageReport:
    """对账预期行键集合与观测行键集合，产出可解释的覆盖结论。

    口径（与行级映射 ``reconcile_row_mapping`` 对齐）：

    - 每条输入恰好一个处理状态；漏行与重复各自独立计数，互不抵消；
    - 观测到预期集合外的行记 ``UNEXPECTED_ROWS``，同样禁止全库结论；
    - 分区集合按 ``expected_partitions``（缺省从预期行键推导）对账；
    - ``expected_total`` 未知且无预期行键时标 ``unknown``；覆盖不完整标 ``partial``；
    - 只有完整、无任何异常时才允许 ``can_claim_full_scan``。
    """
    if expected_total is not None and expected_total < 0:
        raise ValueError("expected_total 不能为负数")
    if identity_pending_rows < 0:
        raise ValueError("identity_pending_rows 不能为负数")

    expected_keys = Counter(_normalize_row_key(key) for key in expected_row_keys)
    observed_keys = Counter(_normalize_row_key(key) for key in observed_row_keys)
    expected_repeated = sum(1 for count in expected_keys.values() if count > 1)
    if expected_repeated:
        raise ValueError("预期行键清单存在重复键，无法作为冻结输入基线")

    expected_set = set(expected_keys)
    observed_set = set(observed_keys)
    observed_total = sum(observed_keys.values())

    matched = len(expected_set & observed_set)
    missing_from_keys = len(expected_set - observed_set)
    duplicate_rows = sum(count - 1 for count in observed_keys.values() if count > 1)
    unexpected_rows = len(observed_set - expected_set) if expected_set else 0

    notes: list[str] = []
    if expected_total is None and expected_set:
        effective_total: int | None = len(expected_set)
        notes.append("expected_total 未给出，按预期行键数量作为总量")
    else:
        effective_total = expected_total

    if effective_total is None:
        missing_rows = missing_from_keys
    elif expected_set:
        if effective_total != len(expected_set):
            notes.append(
                f"expected_total({effective_total}) 与预期行键数量({len(expected_set)}) 不一致"
            )
        # 总量高于已给行键时，差额同样视为未匹配；低于时以行键差为准。
        missing_rows = max(missing_from_keys, max(0, effective_total - matched))
    else:
        matched = len(observed_set)
        missing_rows = max(0, effective_total - matched)

    if expected_partitions:
        expected_parts = {str(item) for item in expected_partitions if str(item)}
    else:
        expected_parts = {
            part
            for part in (_partition_of(key) for key in expected_set)
            if part is not None
        }
    if observed_partitions is not None:
        observed_parts = {str(item) for item in observed_partitions if str(item)}
        observed_parts |= {
            part
            for part in (_partition_of(key) for key in observed_set)
            if part is not None
        }
    else:
        observed_parts = {
            part
            for part in (_partition_of(key) for key in observed_set)
            if part is not None
        }
    missing_partitions = tuple(sorted(expected_parts - observed_parts))

    reasons: list[str] = []
    if effective_total is None:
        reasons.append(GAP_UNKNOWN_TOTAL)
        notes.append("总量未知：无法确认预期全量行数")
    if missing_rows > 0:
        reasons.append(GAP_MISSING_ROWS)
    if duplicate_rows > 0:
        reasons.append(GAP_DUPLICATE_ROWS)
    if missing_partitions:
        reasons.append(GAP_MISSING_PARTITION)
    if unexpected_rows > 0:
        reasons.append(GAP_UNEXPECTED_ROWS)
    if identity_pending_rows > 0:
        reasons.append(GAP_IDENTITY_PENDING_ROWS)
    if (
        effective_total is not None
        and expected_set
        and effective_total != len(expected_set)
    ):
        reasons.append(GAP_EXPECTED_TOTAL_MISMATCH)

    if effective_total is None:
        status = COVERAGE_UNKNOWN
    elif reasons:
        status = COVERAGE_PARTIAL
    else:
        status = COVERAGE_COMPLETE

    return CoverageReport(
        snapshot_ref=snapshot_ref,
        status=status,
        expected_total=effective_total,
        observed_total=observed_total,
        matched_rows=matched,
        missing_rows=missing_rows,
        duplicate_rows=duplicate_rows,
        identity_pending_rows=identity_pending_rows,
        missing_partitions=missing_partitions,
        reasons=tuple(reasons),
        partial=status != COVERAGE_COMPLETE,
        notes=tuple(notes),
    )


def can_claim_full_scan(report: CoverageReport) -> bool:
    """仅在覆盖完整且总量已知时允许宣称全库结论。"""
    return (
        report.status == COVERAGE_COMPLETE
        and not report.partial
        and report.expected_total is not None
        and report.expected_total > 0
        and report.matched_rows == report.expected_total
        and report.missing_rows == 0
        and report.duplicate_rows == 0
        and report.identity_pending_rows == 0
        and not report.missing_partitions
        and not report.reasons
    )


class CoverageService:
    """覆盖检查服务端口（纯逻辑实现，数据由调用方传入）。"""

    async def evaluate_coverage(
        self,
        *,
        snapshot_ref: str,
        expected_partitions: tuple[str, ...] = (),
        expected_total: int | None = None,
        expected_row_keys: Sequence[RowKey] = (),
        observed_row_keys: Sequence[RowKey] = (),
        observed_partitions: Sequence[str] | None = None,
        identity_pending_rows: int = 0,
    ) -> CoverageReport:
        """对账预期与实测的行键/分区集合，产出可解释的覆盖结论。"""
        return evaluate_coverage(
            snapshot_ref=snapshot_ref,
            expected_row_keys=expected_row_keys,
            observed_row_keys=observed_row_keys,
            expected_partitions=expected_partitions,
            observed_partitions=observed_partitions,
            expected_total=expected_total,
            identity_pending_rows=identity_pending_rows,
        )

    async def can_claim_full_scan(
        self,
        *,
        snapshot_ref: str,
        report: CoverageReport | None = None,
    ) -> bool:
        """仅在覆盖完整且总量已知时允许宣称全库结论；无报告一律拒绝。"""
        if report is None or report.snapshot_ref != snapshot_ref:
            return False
        return can_claim_full_scan(report)
