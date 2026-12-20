"""专家委派、领取、交付与到期服务骨架（Phase B / 设计 v2.0 §4.1）。

委派创建在父 Turn 锁内校验角色、范围、依赖、授权与截止时间，并在同一事务写入
子线程、委派与发件箱。去重口径为「父 Turn、问题摘要、输入摘要、角色与版本」构成
的逻辑键；``delegation_key + attempt`` 唯一：

- 合法重试必须携带新的 ``attempt``；
- 同一委派/交付 ID 重放且内容相同返回原业务回执（HTTP 追踪号可不同）；
- 同一 ID 但内容摘要不同视为冲突（交由上层映射 409）；
- 交付需复核实际主体、当前租约、控制代次、版本与每条引用；过期材料归档，不推进新版。
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from app.services.campaigns.commands import CommandContext

#: 委派逻辑键（与数据库唯一约束共同保证去重与 attempt 语义）。
DELEGATION_DEDUPE_FIELDS: tuple[str, ...] = (
    "parent_turn",
    "question_digest",
    "input_digest",
    "role",
    "role_version",
)

#: 同 ID 重放但内容不同时的冲突机器码（上层映射 409）。
DELEGATION_CONFLICT = "DELEGATION_CONFLICT"
DELIVERY_CONFLICT = "DELIVERY_CONFLICT"


class DelegationState(StrEnum):
    """委派/子任务状态。"""

    PENDING = "pending"
    CLAIMED = "claimed"
    DELIVERED = "delivered"
    BLOCKED = "blocked"
    FAILED = "failed"
    TIMEOUT = "timeout"
    EXPIRED = "expired"


DELEGATION_STATES: tuple[str, ...] = tuple(state.value for state in DelegationState)


@dataclass(frozen=True, slots=True)
class DelegationInput:
    """创建委派的输入；身份、权限、预算与凭据由可信服务绑定。"""

    campaign_id: str
    parent_turn: str
    role: str
    role_version: str
    question: str
    question_digest: str
    input_digest: str
    input_refs: tuple[str, ...]
    allowed_actions: tuple[str, ...]
    scope_ref: str
    deliverable: str
    revision: int
    cycle: int
    branch_id: str
    control_epoch: int
    target_thread: str | None = None
    deadline: str | None = None
    grant_ref: str | None = None
    attempt: int = 1


@dataclass(frozen=True, slots=True)
class DelegationReceipt:
    """委派创建或领取的业务回执。"""

    delegation_id: str
    delegation_key: str
    attempt: int
    state: str
    target_thread: str | None = None
    replayed: bool = False


@dataclass(frozen=True, slots=True)
class DeliveryReceipt:
    """子线程交付回执；同 ID 同内容重放返回同一回执。"""

    delivery_id: str
    delegation_id: str
    digest: str
    usable: bool
    state: str
    replayed: bool = False


@dataclass(frozen=True, slots=True)
class ExpirationReport:
    """到期扫描结果：按终态记录名单，未满足的必要组生成缺口。"""

    delivered: tuple[str, ...] = ()
    blocked: tuple[str, ...] = ()
    failed: tuple[str, ...] = ()
    timeout: tuple[str, ...] = ()


class DelegationService:
    """委派服务端口（占位，实现留待后续 Wave）。"""

    async def create(
        self,
        context: CommandContext,
        payload: DelegationInput,
    ) -> DelegationReceipt:
        """创建委派与子线程入口（Wave 1 骨架未实现）。

        逻辑键为父 Turn、问题摘要、输入摘要、角色与版本；同键同内容返回原回执，
        异文冲突；合法重试递增 ``attempt``。不得接受模型自填身份、权限或预算。
        """
        raise NotImplementedError("Wave 1 skeleton: DelegationService.create")

    async def claim(
        self,
        context: CommandContext,
        *,
        delegation_id: str,
        attempt: int | None = None,
    ) -> DelegationReceipt:
        """专家领取委派（Wave 1 骨架未实现）。

        领取与推进须复核主体、租约、控制代次与版本；旧代次不可覆盖新状态。
        """
        raise NotImplementedError("Wave 1 skeleton: DelegationService.claim")

    async def deliver(
        self,
        context: CommandContext,
        *,
        delegation_id: str,
        delivery_id: str,
        content_digest: str,
        payload: Mapping[str, Any] | None = None,
    ) -> DeliveryReceipt:
        """提交子线程交付（Wave 1 骨架未实现）。

        同 ID 同内容返回原回执；同 ID 异文抛冲突。须复核实际登录主体、当前租约、
        控制代次、版本、交付类型与每条引用；过期材料归档且不能推进新版。
        """
        raise NotImplementedError("Wave 1 skeleton: DelegationService.deliver")

    async def expire(
        self,
        context: CommandContext,
        *,
        now_iso: str | None = None,
    ) -> ExpirationReport:
        """扫描到期的委派/等待（Wave 1 骨架未实现）。

        分别记录 delivered、blocked、failed、timeout 名单并给出必要组缺口；禁止把
        超时直接当作不合格，允许重试、等待输入或部分交付。
        """
        raise NotImplementedError("Wave 1 skeleton: DelegationService.expire")


__all__ = [
    "DELEGATION_CONFLICT",
    "DELEGATION_DEDUPE_FIELDS",
    "DELEGATION_STATES",
    "DELIVERY_CONFLICT",
    "DelegationInput",
    "DelegationReceipt",
    "DelegationService",
    "DelegationState",
    "DeliveryReceipt",
    "ExpirationReport",
]
