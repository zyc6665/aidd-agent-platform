"""研究智能体运行循环（ResearchLoop）骨架。

运行循环口径来自设计文档 §3.4（handle_wakeup(turn, lease_epoch)）：
1. 在短事务内确认所有权，应用已接受的控制命令与可用回执；
2. 构建版本化 ContextFrame；若在等待则登记 waitpoint 并释放租约；
3. 事务外调用 model_gateway（流式预览不创建计算）；
4. 解析完整动作，按 JSON 类型与角色校验，拒绝未知写动作；
5. 重新检查 epoch、计划版本、分支控制代次、授权与未处理 steer，
   过期则归档输出并装载新状态后再处理；
6. 只读动作返回引用，副作用动作变成有唯一键的服务命令；
7. 同一事务保存动作结果、事件、检查点、下次唤醒或等待条件。

自适应规划要点：
- 每次模型只解决当前决策点；初始配置建议一段 6 轮、12 次工具、2 次局部修复，
  单次只读工具初始超时 30 秒；
- 工具短暂不可用按剩余时限退避；参数错误只返确切字段；达到段上限后仅在有
  新信息且总预算允许时续段；
- 相同动作、证据、失败码连续重复两次且无新增信息时转其他方法或停止；
- 等待时间不占推理并发。
"""

from __future__ import annotations

from typing import Any

from app.agent.research.gateway import ModelGateway
from app.agent.research.lead import LeadAgent


class ResearchLoop:
    """研究运行循环占位实现（Phase A 骨架）。

    属性：
        gateway: 模型网关端口。
        lead: 主智能体实例（或由调用方按回合注入）。
    """

    def __init__(self, gateway: ModelGateway, lead: LeadAgent | None = None) -> None:
        self._gateway = gateway
        self._lead = lead

    async def run_turn(
        self,
        turn_id: str,
        lease_epoch: int,
        *,
        lead: LeadAgent | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> None:
        """执行一个 Turn 的一次唤醒（Wave 1 骨架未实现）。

        参数：
            turn_id: 当前待完成工作的 Turn 标识。
            lease_epoch: 租约代次，用于确认所有权与丢弃过期输出。
            lead: 可选的主智能体覆盖实例。
            metadata: 运行期附加元数据（如分支/等待条件），不得含凭据。
        """
        raise NotImplementedError("Wave 1 skeleton")
