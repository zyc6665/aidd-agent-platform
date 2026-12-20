"""覆盖与可比性检查占位（DD09，Wave 1 骨架）。

对账要求每条输入恰好一个处理状态；比对预期分区集合与行键集合，重复与漏行
不能互抵；覆盖异常只交付部分结果，禁止全库结论；总量无法确认时明确标为未知。
"""

from __future__ import annotations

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


class CoverageService:
    """覆盖检查服务端口（占位，实现留待后续 Wave）。"""

    async def evaluate_coverage(
        self,
        *,
        snapshot_ref: str,
        expected_partitions: tuple[str, ...] = (),
        expected_total: int | None = None,
    ) -> CoverageReport:
        """对账预期与实测的行键/分区集合，产出可解释的覆盖结论。"""
        raise NotImplementedError("Wave 1 skeleton: evaluate_coverage")

    async def can_claim_full_scan(self, *, snapshot_ref: str) -> bool:
        """仅在覆盖完整且总量已知时允许宣称全库结论。"""
        raise NotImplementedError("Wave 1 skeleton: can_claim_full_scan")
