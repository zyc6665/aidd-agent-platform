"""工作流桥接服务占位（DD08，Wave 1 骨架）。

负责把研究执行意图绑定到既有工作流运行记录。严格遵循设计 §6.2 的两事务边界：

- **T1 接单**：鉴权后按命令唯一键查重，锁 Campaign/授权/预算账户，校验版本、摘要、
  余额、到期、暂停与配额；预留、意图、发件箱和事件同事务提交。
- **T2 绑定**：锁意图并复用既有映射，核对项目/定义/工具版本，写 WorkflowRun 与关联；
  **只允许 flush，严禁提前 commit 或派发作业**。
- **T3 派发**：**事务提交前不得启动计算**；提交后复用既有就绪节点派发入口。

本模块不打开事务也不导入 Celery/工作流实现，仅定义端口与失败处理约定。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

#: 执行意图状态（设计 §6.4）。
INTENT_RESERVED = "reserved"
INTENT_BOUND = "bound"
INTENT_SUBMITTED = "submitted"
INTENT_TERMINAL = "terminal"
INTENT_SETTLED = "settled"
INTENT_RECONCILING = "reconciling"
INTENT_VOID = "void"


@dataclass(frozen=True)
class IntentBinding:
    """T2 绑定结果：意图与唯一工作流运行的关联。"""

    intent_id: str
    workflow_run_id: str
    plan_digest: str
    step_key: str
    attempt: int = 1
    metadata: dict[str, Any] = field(default_factory=dict)


class ExecutionBridge:
    """执行桥接端口（占位，实现留待后续 Wave）。"""

    async def accept_command(self, *, command: Any) -> Any:
        """T1 接单：同事务写入授权/预留/意图/发件箱/事件，提交前不启动计算。

        失败时整事务回滚；返回回执前崩溃可凭幂等键同键重放。
        """
        raise NotImplementedError("Wave 1 skeleton: ExecutionBridge.accept_command")

    async def bind_intent(self, *, intent_id: str) -> IntentBinding:
        """T2 绑定：只创建运行记录并绑定意图，内部只能 flush，禁止 commit 与派发。

        提交前失败整体回滚；确认无外部提交后才能撤销预留。
        """
        raise NotImplementedError("Wave 1 skeleton: ExecutionBridge.bind_intent")

    async def dispatch_after_commit(self, *, intent_id: str) -> None:
        """T3 派发：仅在调用方事务提交之后调用，复用就绪节点派发与准入检查。"""
        raise NotImplementedError("Wave 1 skeleton: ExecutionBridge.dispatch_after_commit")

    async def settle_intent(self, *, intent_id: str, result: Any) -> None:
        """T4 收口：按实际尝试结算预算一次，并按产物版本归档。"""
        raise NotImplementedError("Wave 1 skeleton: ExecutionBridge.settle_intent")
