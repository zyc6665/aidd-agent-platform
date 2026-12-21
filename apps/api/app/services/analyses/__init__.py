"""隔离分析服务包（Phase C / 设计 §3、§7）。

模块划分：
- ``service``：分析规格/预演/提交/查询服务端口与状态语义。
- ``sandbox``：隔离执行器 Protocol、隔离回执与不可用错误；无隔离回执只允许存储提案。
- ``checks``：隔离输出校验骨架；异常产物不得进入建议。
"""

from __future__ import annotations

__all__ = ["checks", "sandbox", "service"]
