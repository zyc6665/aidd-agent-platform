"""研究智能体的结构化动作。

每条动作由模型产出、由研究运行时校验与执行，格式来自设计文档 §3.3：
``action_id``、``kind``、``args``、``based_on_revision``、``evidence_refs``。
身份、分支与费用由服务端绑定；动作种类只约束副作用，研究方法由可扩展的
提案内容表达。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any


class ActionKind(StrEnum):
    """模型允许产出的动作种类（按副作用语义划分）。"""

    READ = "read"
    DISCOVER = "discover"
    CLARIFY = "clarify"
    DELEGATE = "delegate"
    WAIT = "wait"
    PROPOSE = "propose"
    REVISE = "revise"
    REVIEW = "review"
    FINISH = "finish"


# 各动作种类的参数要点（文档用，便于后续按角色校验 args）。
ACTION_ARG_KEYS: dict[ActionKind, tuple[str, ...]] = {
    ActionKind.READ: ("query", "scope", "cursor", "limit"),
    ActionKind.DISCOVER: ("query", "scope", "cursor", "limit"),
    ActionKind.CLARIFY: ("question", "blocking_fields", "partial_plan"),
    ActionKind.DELEGATE: ("role", "question", "input_refs", "deliverable", "deadline"),
    ActionKind.WAIT: ("wait_for", "deadline"),
    ActionKind.PROPOSE: ("proposal_ref", "plan_delta", "affected", "stop_if"),
    ActionKind.REVISE: ("proposal_ref", "plan_delta", "affected", "stop_if"),
    ActionKind.REVIEW: ("recommendation_ref", "findings", "evidence_refs"),
    ActionKind.FINISH: ("conclusion", "unknowns", "next_action", "evidence_refs"),
}


@dataclass(frozen=True, slots=True)
class Action:
    """模型产出的一条结构化动作。

    属性：
        action_id: 动作唯一标识（客户端生成，服务端校验幂等）。
        kind: 动作种类，只约束副作用类型。
        args: 动作参数，必须按 ``kind`` 的预期字段与 JSON 类型校验。
        based_on_revision: 该动作依据的上下文/目标版本，执行前须复核是否过期。
        evidence_refs: 引用的固定记录 ID / 证据快照引用（只允许可见证据）。
    """

    action_id: str
    kind: ActionKind
    args: dict[str, Any] = field(default_factory=dict)
    based_on_revision: str = ""
    evidence_refs: tuple[str, ...] = ()
