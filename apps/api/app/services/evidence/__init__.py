"""证据服务骨架（DD09，Wave 1）。

本包只读取已授权版本，计算覆盖、可比性、分组与差异；**禁止调用模型改变分数**。
模块划分对齐设计 §2.3：
- ``snapshot``：冻结证据快照与行级清单。
- ``coverage``：覆盖对账与可比性前置检查。
- ``row_mapping``：行级证据映射对账、未映射追溯与外部引用校验。
- ``compare``：协议/条件比较与差异计算。
- ``recommend``：五组建议（稳妥/探索/替补/待补证/淘汰）。

所有函数均为占位或纯函数，不访问数据库与网络。
"""

from __future__ import annotations

__all__ = [
    "compare",
    "coverage",
    "recommend",
    "row_mapping",
    "snapshot",
]
