"""隔离回流模拟服务包（Phase C / 设计 §6、§7 DD10）。

- ``simulator``：FeedbackEnvelope 模拟事件、幂等/修订/前序规则与服务端口。
- ``impacts``：模拟修订影响清单与分页服务端口。

模拟入口独立命名空间 ``SIMULATOR``，永不写正式活动表，也没有真实湿实验/训练/计算路径。
"""

from __future__ import annotations

__all__ = ["impacts", "simulator"]
