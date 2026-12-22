"""独立研发试点（08_pilot）专用包。

仅存放获准研发试点环境的外部推理管理材料（providerRegister /
deploymentCreate / deploymentProbe）。本包与离线交付线隔离：禁止被
``apps/api`` 导入或挂载，也不得进入离线包或镜像构建上下文。
"""

from __future__ import annotations

__all__ = ["inference_admin"]
