"""等待点、唤醒与消费服务骨架（Phase B / 设计 v2.0 §4.1）。

核心语义：

- ``thread_id + turn + generation`` 唯一；``wait_members`` 记录成员任务、是否必需与状态；
- 等待策略支持 ``all``（全部终态）、``any``（首个有效交付）、``quorum``（达到有效
  交付数）与 ``deadline``（截止时间触发一次兜底整理）；
- **一次等待只唤醒一次**：重复通知不重复执行；后到结果留在收件箱供父线程登记新一代；
- **唤醒与完整交付分开判定**：唤醒只表示可恢复父线程；完整交付还要求所有必需路线
  成功或用户明确变更范围、覆盖完整、阻断性争议清零；
- 子任务在登记等待前已完成也必须被重新扫描到，满足条件时当场写唯一唤醒事件；
- 未达阈值但已无可能满足时立即唤醒并说明失败，超时只记缺口不判不合格。
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum

from app.services.campaigns.commands import CommandContext


class WaitPolicy(StrEnum):
    """等待策略（设计 §4.1）。"""

    ALL = "all"
    ANY = "any"
    QUORUM = "quorum"
    DEADLINE = "deadline"


WAIT_POLICY_ALL = WaitPolicy.ALL.value
WAIT_POLICY_ANY = WaitPolicy.ANY.value
WAIT_POLICY_QUORUM = WaitPolicy.QUORUM.value
WAIT_POLICY_DEADLINE = WaitPolicy.DEADLINE.value
WAIT_POLICIES: tuple[str, ...] = tuple(policy.value for policy in WaitPolicy)


class WaitState(StrEnum):
    """等待点状态。"""

    WAITING = "waiting"
    WOKEN = "woken"
    CONSUMED = "consumed"
    EXPIRED = "expired"


WAIT_STATES: tuple[str, ...] = tuple(state.value for state in WaitState)

#: 唤醒原因（示例，供事件与排障定位）。
WAKE_REASON_ALL_COMPLETED = "all_completed"
WAKE_REASON_ANY_DELIVERED = "any_delivered"
WAKE_REASON_QUORUM_REACHED = "quorum_reached"
WAKE_REASON_DEADLINE_REACHED = "deadline_reached"
WAKE_REASON_UNSATISFIABLE = "unsatisfiable"


@dataclass(frozen=True, slots=True)
class WaitMemberSpec:
    """等待成员定义：任务引用与是否必需。"""

    task: str
    required: bool = True


@dataclass(frozen=True, slots=True)
class WaitRegistration:
    """登记一个等待点的输入；``thread_id + turn + generation`` 唯一。"""

    thread_id: str
    turn: str
    generation: int
    policy: WaitPolicy | str
    members: tuple[WaitMemberSpec, ...]
    quorum: int | None = None
    deadline: str | None = None


@dataclass(frozen=True, slots=True)
class WaitStateSnapshot:
    """等待点的评估结果，区分唤醒与完整交付两个判定。"""

    waitpoint_id: str
    thread_id: str
    turn: str
    generation: int
    state: str = WaitState.WAITING.value
    woken: bool = False
    wake_reason: str | None = None
    full_delivery_ready: bool = False
    satisfied_tasks: tuple[str, ...] = ()
    missing_tasks: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class WakeupClaim:
    """父线程领取唯一唤醒的结果；重复通知不得重复执行。"""

    waitpoint_id: str
    thread_id: str
    turn: str
    generation: int
    claimed: bool
    adopted_result_ids: tuple[str, ...] = ()
    partial: bool = False


class WaitpointService:
    """等待点服务端口（占位，实现留待后续 Wave）。"""

    async def register(
        self,
        context: CommandContext,
        registration: WaitRegistration,
    ) -> WaitStateSnapshot:
        """登记等待点（Wave 1 骨架未实现）。

        保存 wait_generation、成员、必要集合、策略与截止时间；持有父轮次锁重新
        扫描已完成结果，若已满足则当场写唯一唤醒事件。``thread_id + turn +
        generation`` 唯一。
        """
        raise NotImplementedError("Wave 1 skeleton: WaitpointService.register")

    async def resolve(
        self,
        context: CommandContext,
        *,
        thread_id: str,
        turn: str,
        generation: int,
    ) -> WaitStateSnapshot:
        """评估等待条件并登记唤醒（Wave 1 骨架未实现）。

        按 all/any/quorum/deadline 计算是否唤醒；未达阈值但已无可能满足时立即
        唤醒并说明失败。唤醒与完整交付分开判定，超时只生成缺口不判不合格。
        """
        raise NotImplementedError("Wave 1 skeleton: WaitpointService.resolve")

    async def consume(
        self,
        context: CommandContext,
        *,
        thread_id: str,
        turn: str,
        generation: int,
    ) -> WakeupClaim:
        """父线程按 ``turn_id + generation`` 领取唯一唤醒（Wave 1 骨架未实现）。

        重复通知不重复执行；只能保存本次采用的交付结果 ID 集合，并在仍有必要输入
        未到时形成部分报告；后到结果保留在收件箱，父线程可登记新一代等待。
        """
        raise NotImplementedError("Wave 1 skeleton: WaitpointService.consume")


__all__ = [
    "WAIT_POLICIES",
    "WAIT_POLICY_ALL",
    "WAIT_POLICY_ANY",
    "WAIT_POLICY_DEADLINE",
    "WAIT_POLICY_QUORUM",
    "WAIT_STATES",
    "WAKE_REASON_ALL_COMPLETED",
    "WAKE_REASON_ANY_DELIVERED",
    "WAKE_REASON_DEADLINE_REACHED",
    "WAKE_REASON_QUORUM_REACHED",
    "WAKE_REASON_UNSATISFIABLE",
    "WaitMemberSpec",
    "WaitPolicy",
    "WaitRegistration",
    "WaitState",
    "WaitStateSnapshot",
    "WaitpointService",
    "WakeupClaim",
]
