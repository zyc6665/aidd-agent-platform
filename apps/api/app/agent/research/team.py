"""研究智能体团队组织骨架（Phase B / 设计 v2.0 §3）。

职责边界：只根据服务端上下文给出角色选择、任务拆分与交付汇总建议，**不写数据库、
不授予权限、不直接派发计算**。所有组织约束如下：

- **默认仅 lead**：由主智能体直接完成只读查询、一次偏好调整或解释已有结论；
- **仅在满足条件时委派**：存在互不依赖的独立交付、证据冲突、需要独立复核、需要限制
  上下文，或子问题有明确专业工具与交付规格；
- **上限约束**：活跃分支/子任务最多 4 个、委派深度最多 2 层、单初始部署推理并发
  默认 1 个槽位（均由项目策略配置）；
- **不能扩大权限**：委派只能收窄或复用已有数据/工具/动作范围，不得通过模型声明获得
  新权限、新凭据或更高预算；
- **临时角色首轮只读**：模型提议的临时角色在首轮只能读取并返回建议，不得写入或触发
  计算；父线程不得占用子线程所需模型槽等待。
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any

from app.agent.research.context import ContextFrame
from app.agent.research.roles import RoleId

#: 默认仅由主智能体处理，不自动创建专家。
DEFAULT_LEAD_ONLY = True
#: 委派树默认上限：最多两层。
MAX_DELEGATION_DEPTH = 2
#: 活跃分支/子任务默认上限。
MAX_ACTIVE_SUBTASKS = 4
#: 单初始部署默认推理并发槽位。
DEFAULT_INFERENCE_CONCURRENCY = 1
#: 委派不得扩大权限（数据、工具、动作、预算与凭据均不可扩大）。
PERMISSION_EXPANSION_ALLOWED = False
#: 临时角色首轮只读。
TEMPORARY_ROLE_READ_ONLY_FIRST_TURN = True


class DelegationReason(StrEnum):
    """触发委派的合法原因（设计 §3.1）。"""

    INDEPENDENT_DELIVERABLE = "independent_deliverable"
    CONFLICT = "conflict"
    REQUIRED_REVIEW = "required_review"
    CONTEXT_ISOLATION = "context_isolation"
    SPECIALIZED_CAPABILITY = "specialized_capability"


DELEGATION_REASONS: tuple[str, ...] = tuple(reason.value for reason in DelegationReason)


@dataclass(frozen=True, slots=True)
class TeamPolicy:
    """项目级团队组织上限；默认严格且不可由模型改写。"""

    default_lead_only: bool = DEFAULT_LEAD_ONLY
    max_delegation_depth: int = MAX_DELEGATION_DEPTH
    max_active_subtasks: int = MAX_ACTIVE_SUBTASKS
    max_inference_concurrency: int = DEFAULT_INFERENCE_CONCURRENCY
    allow_permission_expansion: bool = PERMISSION_EXPANSION_ALLOWED
    temporary_role_read_only_first_turn: bool = TEMPORARY_ROLE_READ_ONLY_FIRST_TURN


@dataclass(frozen=True, slots=True)
class RoleAssignment:
    """一个被建议创建的角色实例；仅建议，不代表已授权或已创建线程。"""

    role: RoleId | str
    reason: DelegationReason | str = ""
    thread_id: str | None = None
    temporary: bool = False
    read_only_first_turn: bool = True
    depth: int = 0
    deliverable: str | None = None


@dataclass(frozen=True, slots=True)
class TeamPlan:
    """一次任务的团队拆分建议（默认只有 lead）。"""

    goal: str
    assignments: tuple[RoleAssignment, ...] = ()
    lead_only: bool = DEFAULT_LEAD_ONLY
    policy: TeamPolicy = field(default_factory=TeamPolicy)


@dataclass(frozen=True, slots=True)
class DeliverySummary:
    """交付汇总：区分已覆盖路线、缺口、未决冲突与下一步，不推断未覆盖路线失败。"""

    covered_routes: tuple[str, ...] = ()
    missing_routes: tuple[str, ...] = ()
    conflicts: tuple[str, ...] = ()
    next_actions: tuple[str, ...] = ()
    partial: bool = False


def choose_roles(frame: ContextFrame | Mapping[str, Any]) -> tuple[RoleAssignment, ...]:
    """根据上下文帧给出角色建议（Wave 1 骨架未实现）。

    默认返回仅 lead 的安排；只有独立交付、冲突、需复核或需限制上下文时才建议
    委派。结果不得扩大权限，临时角色首轮只读，并受活跃分支/深度/并发上限约束。
    """
    raise NotImplementedError("Wave 1 skeleton: choose_roles")


def split(goal: str) -> TeamPlan:
    """把目标拆分为不超过上限的团队计划（Wave 1 骨架未实现）。

    只拆分可独立交付的子问题；不能让父线程持有子线程所需模型槽等待，也不允许
    通过拆分绕过权限、预算或控制代次检查。
    """
    raise NotImplementedError("Wave 1 skeleton: split")


def summarize(deliveries: Sequence[DeliverySummary | Mapping[str, Any]]) -> DeliverySummary:
    """汇总各路线交付，标注覆盖缺口与冲突（Wave 1 骨架未实现）。

    部分结果必须明确标记 ``partial`` 与 missing_routes，不能把未返回路线推断为失败
    或已覆盖；冲突项交由证据/复核服务处理。
    """
    raise NotImplementedError("Wave 1 skeleton: summarize")


__all__ = [
    "DEFAULT_INFERENCE_CONCURRENCY",
    "DEFAULT_LEAD_ONLY",
    "DELEGATION_REASONS",
    "DelegationReason",
    "DeliverySummary",
    "MAX_ACTIVE_SUBTASKS",
    "MAX_DELEGATION_DEPTH",
    "PERMISSION_EXPANSION_ALLOWED",
    "RoleAssignment",
    "TEMPORARY_ROLE_READ_ONLY_FIRST_TURN",
    "TeamPlan",
    "TeamPolicy",
    "choose_roles",
    "split",
    "summarize",
]
