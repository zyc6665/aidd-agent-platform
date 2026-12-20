"""Research Campaign v2.0 服务骨架（Wave 1）。

本包拥有授权、计划版本、预算、派发意图、事务和恢复的**服务端口定义**；
具体实现与持久化在后续 Wave 中补齐，对外只通过明确的命令入口改变权威记录。

模块划分对齐设计 §2.3：
- ``commands``：命令行服务（创建、预演、授权、分支命令等）。
- ``policy``：授权范围与预算的纯校验工具。
- ``compiler``：目标/假设/技能到可执行提案的编译器。
- ``bridge``：任务服务与既有工作流服务之间的两事务桥接。
- ``recovery``：租约回收、对账与恢复。
- ``events``：事件序号与续读游标的纯工具。
"""

from __future__ import annotations

__all__ = [
    "bridge",
    "commands",
    "compiler",
    "events",
    "policy",
    "recovery",
]
