"""方法版本与发布清单服务包（Phase C / 设计 §3.2、§5.1、§7）。

- ``releases``：方法版本生命周期常量/校验、ReleasePreview/ReleaseReceipt 与服务端口；
  项目能力开关与独立试点开关分开定义。
"""

from __future__ import annotations

__all__ = ["releases"]
