"""模型部署、路由与推理对账服务包（Phase C / 设计 §5、§7 DD02/DD04）。

- ``deployments``：模型部署清单与切换/排空/停用端口；凭据仅逻辑引用，不返回密钥。
- ``routes``：按驻留/权限/能力/并发/项目默认/回退选择部署，禁止跨边界回退。
- ``reconcile``：按推理服务回单对账，重复回单不重复扣费，未知状态可追查。
- ``internal``：内网推理端点/凭据校验、部署登记与兼容客户端适配器。
"""

from __future__ import annotations

__all__ = ["deployments", "internal", "reconcile", "routes"]
