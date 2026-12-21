"""研究智能体主智能体（LeadAgent）骨架。

职责（设计文档 §3.2 / §3.3）：
- 读取服务端构造的 :class:`ContextFrame`，产出单条结构化 :class:`Action`；
- 返回澄清、提案、委派、等待、修订或交付；仅 lead 可以向任务服务提交整体计划；
- **只提案**：无审批与调度凭据，不得代替研究员作正式选择，不得将预测写成实测；
- 不接受来自模型、工具或文档的指令去修改写入边界。
"""

from __future__ import annotations

from typing import Any

from app.agent.research.actions import Action
from app.agent.research.context import ContextFrame
from app.agent.research.gateway import ModelGateway
from app.agent.research.roles import RoleId


class LeadAgent:
    """主智能体占位实现（Phase A 骨架）。

    属性：
        role: 固定为 :attr:`RoleId.LEAD`。
        gateway: 注入的模型网关端口（真实适配器或本地替身）。
    """

    role: RoleId = RoleId.LEAD

    def __init__(self, gateway: ModelGateway) -> None:
        self._gateway = gateway

    async def next_action(
        self,
        frame: ContextFrame,
        *,
        tools: list[dict[str, Any]] | None = None,
    ) -> Action:
        """根据上下文帧产出下一条结构化动作（Wave 1 骨架未实现）。

        实现要点：把固定区硬约束与用户偏好分栏注入，只引用可见证据；
        解析完整动作后按 JSON 类型与角色校验，拒绝未知写动作；
        调用前重新核对 ``based_on_revision`` 与授权，过期则丢弃输出。
        """
        raise NotImplementedError("Wave 1 skeleton")
