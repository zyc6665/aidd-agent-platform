"""后端智能体研究模块（AIDD v2.0 Phase A 骨架）。

职责边界（详见 ``docs/新版架构方案/AIDD_总体与三阶段详细设计_v2.0.md`` §2.3）：
- 本包只依赖只读工具、模型与提案端口；
- **禁止**导入任务调度、数据库写入、任意网络客户端、services 与 celery；
- 模型只提案，是否准入由研究运行时决定，审批与正式决定归研究员。

文件布局：
- ``roles.py``    角色标识与声明（Phase A 仅开放 lead 与 reviewer 咨询实例）
- ``actions.py``  模型结构化动作（ActionKind / Action）
- ``context.py``  服务端构造的上下文帧（ContextFrame / build_context_frame）
- ``gateway.py``  模型网关协议与本地替身（ModelGateway / StubModelGateway）
- ``loop.py``     运行循环骨架（ResearchLoop）
- ``lead.py``     主智能体骨架（LeadAgent）
"""

from __future__ import annotations
