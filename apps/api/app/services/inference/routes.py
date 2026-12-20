"""模型路由选择骨架（Phase C / 设计 §5.1、§7 DD02）。

选择顺序（硬约束在前）：
1. 排除越过数据驻留、用户权限、已撤销版本与不兼容输入的端点；
2. 按任务所需能力过滤，优先已配置的项目默认模型；
3. 结合当前可用并发与用户选择确定部署，在部署声明的能力范围内回退；
4. 未获授权绝不把内网数据切出；禁止跨驻留边界回退；无兼容能力显式阻塞。
"""

from __future__ import annotations

from dataclasses import dataclass

from app.services.campaigns.commands import CommandContext

#: 路由选择顺序与阻塞机器码。
MODEL_ROUTING_ORDER: tuple[str, ...] = (
    "residency",
    "permissions",
    "revoked_versions",
    "input_compatibility",
    "capability",
    "project_default",
    "available_concurrency",
    "fallback",
)
ROUTE_BLOCKED_NO_COMPATIBLE = "NO_COMPATIBLE_DEPLOYMENT"
ROUTE_BLOCKED_RESIDENCY_BOUNDARY = "RESIDENCY_BOUNDARY"
ROUTE_BLOCKED_NO_CONCURRENCY = "NO_AVAILABLE_CONCURRENCY"
ROUTE_BLOCKED_REVOKED = "REVOKED_DEPLOYMENT"
ROUTE_BLOCKED_UNAUTHORIZED = "UNAUTHORIZED"

#: 硬约束常量。
ALLOW_CROSS_BOUNDARY_FALLBACK = False
REQUIRES_AUTH_FOR_CROSS_RESIDENCY = True
NO_COMPATIBLE_EXPLICIT_BLOCK = True
SILENT_FALLBACK_FORBIDDEN = True


@dataclass(frozen=True, slots=True)
class RouteRequest:
    """一次模型路由请求：能力、驻留范围、默认与回退候选。"""

    project_id: str
    required_capabilities: tuple[str, ...] = ()
    allowed_residencies: tuple[str, ...] = ()
    project_default: str | None = None
    fallback: tuple[str, ...] = ()
    available_concurrency: int = 1
    authorized: bool = True


@dataclass(frozen=True, slots=True)
class RouteDecision:
    """路由决策：选中部署或显式阻塞原因，不静默跨边界回退。"""

    deployment_id: str | None = None
    residency: str | None = None
    blocked: bool = False
    blockers: tuple[str, ...] = ()
    fallback_used: bool = False


class ModelRouter:
    """模型路由选择端口（占位，实现留待后续 Wave）。"""

    async def select(
        self,
        context: CommandContext,
        request: RouteRequest,
    ) -> RouteDecision:
        """按驻留/权限/兼容/能力/并发/默认/回退顺序选择部署。"""
        raise NotImplementedError("Wave 1 skeleton: ModelRouter.select")


__all__ = [
    "ALLOW_CROSS_BOUNDARY_FALLBACK",
    "MODEL_ROUTING_ORDER",
    "NO_COMPATIBLE_EXPLICIT_BLOCK",
    "REQUIRES_AUTH_FOR_CROSS_RESIDENCY",
    "ROUTE_BLOCKED_NO_COMPATIBLE",
    "ROUTE_BLOCKED_NO_CONCURRENCY",
    "ROUTE_BLOCKED_RESIDENCY_BOUNDARY",
    "ROUTE_BLOCKED_REVOKED",
    "ROUTE_BLOCKED_UNAUTHORIZED",
    "SILENT_FALLBACK_FORBIDDEN",
    "ModelRouter",
    "RouteDecision",
    "RouteRequest",
]
