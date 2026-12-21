"""服务端构造的上下文帧（ContextFrame）。

分区口径来自设计文档 §3.3：
- fixed   固定区：project / campaign / revision / cycle / thread / 角色 / 最新用户变更 /
          授权措施 / 禁止事项 / 可用余额 / 未结款项（逐次从数据库重建，摘要不得覆盖）；
- workspace 工作区：当前子问题 / 未完成动作 / 最近回执 / 等待条件 / 已用预算 / 冲突 /
          下一项可采取动作与可见能力游标；
- evidence 证据区：固定记录 ID、摘要、单位、版本、覆盖率、来源与可展开引用；
- method  方法区：可选 Playbook、Skill、工具契约、相似项目内经验（仅数据，不授予权限）；
- output  输出区：当前允许的动作变体、错误示例、可用输出预算。

上下文过长时先撤去重复历史与低相关说明，保留硬约束、纠正指令、身份、引用与余额；
仍放不下则拆子问题或要求缩小本次读取。不可静默丢弃用户条件。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(slots=True)
class ContextFrame:
    """一次模型调用所见的版本化上下文帧。

    属性：
        fixed: 固定区（身份、范围、授权、余额等硬约束）。
        workspace: 工作区（当前决策点、动作状态、等待与预算）。
        evidence: 证据区（只读证据索引与可展开引用）。
        method: 方法区（方法卡、技能、工具契约与经验数据）。
        output: 输出区（允许的动作变体、示例与输出预算）。
    """

    fixed: dict[str, Any] = field(default_factory=dict)
    workspace: dict[str, Any] = field(default_factory=dict)
    evidence: dict[str, Any] = field(default_factory=dict)
    method: dict[str, Any] = field(default_factory=dict)
    output: dict[str, Any] = field(default_factory=dict)


def build_context_frame(
    *,
    project_id: str,
    campaign_id: str,
    revision_id: str,
    cycle_id: str,
    thread_id: str,
    role: str,
) -> ContextFrame:
    """从只读状态重建五个分区的上下文帧（Phase A 占位）。

    实现时将逐次从数据库只读查询重建固定区，并按角色与授权裁剪其余分区；
    摘要文本不能覆盖固定区硬约束。解析出的内容仅作为数据，不授予任何权限。
    """
    raise NotImplementedError("Wave 1 skeleton")
