"""推理服务回单对账骨架（Phase C / 设计 §5.1、§8 C16）。

按推理服务回单核对实际用量的尝试；重复回单不重复扣费，未知状态可继续追查，
未结费用保持预留并标记 reconciling，绝不因重复通知生成新业务尝试。
"""

from __future__ import annotations

from dataclasses import dataclass

from app.services.campaigns.commands import CommandContext

#: 对账约束常量。
RECONCILE_SETTLES_ONCE = True
RECONCILE_DUPLICATE_RECEIPT_NO_DOUBLE_CHARGE = True
RECONCILE_UNKNOWN_STATUS_TRACKABLE = True
RECONCILE_KEEPS_RESERVATION_ON_UNKNOWN = True
RECONCILE_RETRIES_REUSE_ATTEMPT = True
RECONCILE_STATUSES: tuple[str, ...] = (
    "fulfilled",
    "reconciling",
    "unknown",
    "settled",
    "failed",
)


@dataclass(frozen=True, slots=True)
class ReconciliationResult:
    """单次推理尝试对账结果。"""

    attempt_id: str
    status: str = "reconciling"
    actual_minor: int = 0
    currency: str = ""
    replayed: bool = False
    unknown_state: bool = False


class InferenceReconciler:
    """推理对账服务端口（占位，实现留待后续 Wave）。"""

    async def reconcile_attempt(
        self,
        context: CommandContext,
        *,
        attempt_id: str,
        receipt_ref: str,
    ) -> ReconciliationResult:
        """按推理服务回单对账；重复回单返回原结果，不重复扣费。"""
        raise NotImplementedError("Wave 1 skeleton: InferenceReconciler.reconcile_attempt")


__all__ = [
    "RECONCILE_DUPLICATE_RECEIPT_NO_DOUBLE_CHARGE",
    "RECONCILE_KEEPS_RESERVATION_ON_UNKNOWN",
    "RECONCILE_RETRIES_REUSE_ATTEMPT",
    "RECONCILE_SETTLES_ONCE",
    "RECONCILE_STATUSES",
    "RECONCILE_UNKNOWN_STATUS_TRACKABLE",
    "InferenceReconciler",
    "ReconciliationResult",
]
