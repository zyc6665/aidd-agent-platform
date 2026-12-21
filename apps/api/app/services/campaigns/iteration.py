"""自主迭代轮次与变更单服务骨架（Phase B / 设计 v2.0 §5）。

每次追加计算前必须先生成并保存一张变更单（``plan_deltas``），包含：

``base_revision``、``cycle``、受影响分支、具体缺口、若结果不同会怎样改变决定、
输入与工具版本、可复用项、成本上界、替代方法、停止条件、授权命中情况、
``decision`` 与 ``plan_digest``。

服务端负责预算预留/并发与授权命中校验：模型只能提交变更建议，不能跳过计划版本、
服务端校验或预算预留；动作仅限既有授权，扩大范围只生成待授权案。预算不足、不可比、
无新信息或用户停止时不得派发新作业，未结算后台任务仍持续追踪。
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum

from app.services.campaigns.commands import CommandContext

DELTA_DECISION_PROPOSED = "proposed"
DELTA_DECISION_APPROVED = "approved"
DELTA_DECISION_REJECTED = "rejected"
DELTA_DECISION_DEFERRED = "deferred"
DELTA_DECISIONS: tuple[str, ...] = (
    DELTA_DECISION_PROPOSED,
    DELTA_DECISION_APPROVED,
    DELTA_DECISION_REJECTED,
    DELTA_DECISION_DEFERRED,
)


class CycleStopReason(StrEnum):
    """关闭轮次的停止原因（设计 §5）。"""

    BUDGET_EXHAUSTED = "budget_exhausted"
    INCOMPARABLE = "incomparable"
    NO_NEW_INFO = "no_new_info"
    USER_STOPPED = "user_stopped"
    COMPLETED = "completed"


CYCLE_STOP_REASONS: tuple[str, ...] = tuple(reason.value for reason in CycleStopReason)


@dataclass(frozen=True, slots=True)
class PlanDeltaDraft:
    """一张待保存的计划变更单草案。"""

    campaign_id: str
    base_revision: int
    cycle: int
    affected: tuple[str, ...] = ()
    reuse_refs: tuple[str, ...] = ()
    invalidated_refs: tuple[str, ...] = ()
    cost_bound: int = 0
    decision: str = DELTA_DECISION_PROPOSED
    plan_digest: str = ""
    gaps: tuple[str, ...] = ()
    decision_impact: str | None = None
    stop_conditions: tuple[str, ...] = ()
    alternative_method_refs: tuple[str, ...] = ()
    authorization_ref: str | None = None


@dataclass(frozen=True, slots=True)
class PlanDeltaReceipt:
    """变更单保存回执。"""

    delta_id: str
    campaign_id: str
    base_revision: int
    cycle: int
    decision: str
    plan_digest: str
    replayed: bool = False


@dataclass(frozen=True, slots=True)
class DeltaValidationResult:
    """服务端校验结果：阻塞项与所需授权/预留标记。"""

    valid: bool
    blockers: tuple[str, ...] = ()
    requires_authorization: bool = False
    requires_budget_reservation: bool = False
    reused_computation_refs: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class CycleCloseReport:
    """关闭轮次的回执，保留缺口与停止原因。"""

    campaign_id: str
    cycle: int
    closed: bool
    decision: str
    stop_reason: str | None = None
    gaps: tuple[str, ...] = ()


class IterationService:
    """迭代轮次服务端口（占位，实现留待后续 Wave）。"""

    async def propose_delta(
        self,
        context: CommandContext,
        draft: PlanDeltaDraft,
    ) -> PlanDeltaReceipt:
        """保存变更单（Wave 1 骨架未实现）。

        必须先于任何追加计算持久化；按规范化计算指纹复用已有结果或在途意图，
        不得产生第二笔预留；扩大授权范围只生成待授权案。
        """
        raise NotImplementedError("Wave 1 skeleton: IterationService.propose_delta")

    async def validate_delta(
        self,
        context: CommandContext,
        draft: PlanDeltaDraft,
    ) -> DeltaValidationResult:
        """服务端校验变更单（Wave 1 骨架未实现）。

        校验字段/语义、预算预留与并发额度、授权命中与计划摘要；动作仅限既有授权，
        不满足时返回阻塞项而不是派发计算。
        """
        raise NotImplementedError("Wave 1 skeleton: IterationService.validate_delta")

    async def close_cycle(
        self,
        context: CommandContext,
        *,
        campaign_id: str,
        cycle: int,
        decision: str,
        stop_reason: CycleStopReason | str | None = None,
        gaps: tuple[str, ...] = (),
    ) -> CycleCloseReport:
        """关闭当前轮次（Wave 1 骨架未实现）。

        记录停止原因、未满足缺口与下一步；预算不足、不可比、无新信息或用户停止时
        不派发新作业，未结算的后台任务继续追踪。
        """
        raise NotImplementedError("Wave 1 skeleton: IterationService.close_cycle")


__all__ = [
    "CYCLE_STOP_REASONS",
    "CycleCloseReport",
    "CycleStopReason",
    "DELTA_DECISIONS",
    "DELTA_DECISION_APPROVED",
    "DELTA_DECISION_DEFERRED",
    "DELTA_DECISION_PROPOSED",
    "DELTA_DECISION_REJECTED",
    "DeltaValidationResult",
    "IterationService",
    "PlanDeltaDraft",
    "PlanDeltaReceipt",
]
