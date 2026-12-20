"""模型部署清单服务骨架（Phase C / 设计 §5.1、§7 DD02）。

部署与策略分开；凭据只保存在服务端机密管理设施，模型部署记录仅保存
``credentials_ref`` 逻辑引用，任何列表/展示接口都不得返回密钥值。
数据驻留边界是选择与回退的硬前置条件。
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

from app.services.campaigns.commands import CommandContext

#: 部署状态。
DEPLOYMENT_ACTIVE = "active"
DEPLOYMENT_DRAINING = "draining"
DEPLOYMENT_DRAINED = "drained"
DEPLOYMENT_DISABLED = "disabled"
DEPLOYMENT_STATUSES: tuple[str, ...] = (
    DEPLOYMENT_ACTIVE,
    DEPLOYMENT_DRAINING,
    DEPLOYMENT_DRAINED,
    DEPLOYMENT_DISABLED,
)

#: 凭据与驻留约束常量。
CREDENTIALS_REF_IS_LOGICAL_ONLY = True
CREDENTIALS_STORED_IN_SECRET_MANAGER = True
SECRET_VALUES_RETURNED = False
DATA_RESIDENCY_BOUNDARY_ENFORCED = True
#: 可安全展示的部署元数据字段（不含密钥值）。
DEPLOYMENT_PUBLIC_FIELDS: tuple[str, ...] = (
    "deployment_id",
    "provider_ref",
    "model_id",
    "model_version",
    "quantization",
    "residency",
    "interfaces",
    "concurrency",
    "queue_limit",
    "status",
    "policy_version",
)


@dataclass(frozen=True, slots=True)
class DeploymentView:
    """可展示的部署视图：仅元数据与逻辑凭据引用，不含任何密钥。"""

    deployment_id: str
    provider_ref: str
    model_id: str
    model_version: str
    residency: str
    quantization: str | None = None
    interfaces: tuple[str, ...] = ()
    concurrency: int = 1
    queue_limit: int = 0
    queue_depth: int = 0
    status: str = DEPLOYMENT_ACTIVE
    policy_version: int = 1
    credentials_ref: str | None = None


class DeploymentService:
    """模型部署服务端口（占位，实现留待后续 Wave）。"""

    async def list_visible(
        self,
        context: CommandContext,
        *,
        project_id: str | None = None,
    ) -> tuple[DeploymentView, ...]:
        """返回可见部署及健康、队列、限制，过滤凭据值；按驻留边界过滤。"""
        raise NotImplementedError("Wave 1 skeleton: DeploymentService.list_visible")

    async def switch(
        self,
        context: CommandContext,
        *,
        project_id: str,
        subject_ref: str,
        preference: str,
        fallback: Sequence[str] = (),
    ) -> DeploymentView:
        """切换项目/角色默认部署偏好；保存检查点后仅在新执行段边界生效。"""
        raise NotImplementedError("Wave 1 skeleton: DeploymentService.switch")

    async def drain(
        self,
        context: CommandContext,
        *,
        deployment_id: str,
    ) -> DeploymentView:
        """排空部署：停止接受新任务，保留在途推理结束与结算路径。"""
        raise NotImplementedError("Wave 1 skeleton: DeploymentService.drain")

    async def disable(
        self,
        context: CommandContext,
        *,
        deployment_id: str,
    ) -> DeploymentView:
        """停用部署：不再参与路由，受影响项目需显式切换或阻塞。"""
        raise NotImplementedError("Wave 1 skeleton: DeploymentService.disable")


__all__ = [
    "CREDENTIALS_REF_IS_LOGICAL_ONLY",
    "CREDENTIALS_STORED_IN_SECRET_MANAGER",
    "DATA_RESIDENCY_BOUNDARY_ENFORCED",
    "DEPLOYMENT_ACTIVE",
    "DEPLOYMENT_DISABLED",
    "DEPLOYMENT_DRAINED",
    "DEPLOYMENT_DRAINING",
    "DEPLOYMENT_PUBLIC_FIELDS",
    "DEPLOYMENT_STATUSES",
    "SECRET_VALUES_RETURNED",
    "DeploymentService",
    "DeploymentView",
]
