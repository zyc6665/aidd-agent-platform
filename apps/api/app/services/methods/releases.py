"""方法版本生命周期与发布清单服务骨架（Phase C / 设计 §3.2、§5.1、§7）。

方法版本状态固定为 ``draft → checked → published → deprecated / revoked``：

- 已发布内容不可原地编辑；回退创建一条指向旧制品的新发布记录；
- ``deprecated`` 阻止新选择但旧记录仍可回读；
- ``revoked`` 立即禁止新派发，并识别受影响在途实例；
- 发布清单按项目/名称/版本唯一，发布前检查所有依赖存在、可访问且输入输出兼容。

项目能力开关为内网默认五项；联网试点 ``external_inference`` 单独成组，不混入内网默认。
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from app.services.campaigns.commands import CommandContext

#: 方法版本状态（顺序即合法生命周期阶段）。
METHOD_STATUSES: tuple[str, ...] = (
    "draft",
    "checked",
    "published",
    "deprecated",
    "revoked",
)

METHOD_DRAFT = "draft"
METHOD_CHECKED = "checked"
METHOD_PUBLISHED = "published"
METHOD_DEPRECATED = "deprecated"
METHOD_REVOKED = "revoked"

#: 显式允许的状态流转；不允许原地修改已发布内容。
METHOD_TRANSITIONS: dict[str, tuple[str, ...]] = {
    METHOD_DRAFT: (METHOD_CHECKED, METHOD_REVOKED),
    METHOD_CHECKED: (METHOD_PUBLISHED, METHOD_REVOKED),
    METHOD_PUBLISHED: (METHOD_DEPRECATED, METHOD_REVOKED),
    METHOD_DEPRECATED: (METHOD_REVOKED,),
    METHOD_REVOKED: (),
}

#: 已发布内容不可原地编辑（published 及之后状态均不允许原地改写内容）。
METHOD_IMMUTABLE_STATUSES: frozenset[str] = frozenset(
    {METHOD_PUBLISHED, METHOD_DEPRECATED, METHOD_REVOKED}
)
#: 只有 published 版本可选择用于新任务。
METHOD_SELECTABLE_STATUSES: frozenset[str] = frozenset({METHOD_PUBLISHED})
#: deprecated 阻止新选择；revoked 立即禁新派发。
METHOD_BLOCKS_NEW_SELECTION_STATUSES: frozenset[str] = frozenset(
    {METHOD_DEPRECATED, METHOD_REVOKED}
)
METHOD_BLOCKS_NEW_DISPATCH_STATUSES: frozenset[str] = frozenset({METHOD_REVOKED})

#: 项目能力开关（内网默认），与联网试点开关严格分离。
PROJECT_CAPABILITY_SWITCHES: tuple[str, ...] = (
    "sandbox_execute",
    "method_publish",
    "project_memory",
    "model_switch",
    "feedback_sim",
)
PILOT_SWITCHES: tuple[str, ...] = ("external_inference",)
INTERNAL_DEFAULT_SWITCHES: tuple[str, ...] = PROJECT_CAPABILITY_SWITCHES


class MethodLifecycleError(ValueError):
    """方法版本生命周期/不可变约束校验失败。"""


def can_transition(current_status: str, next_status: str) -> bool:
    """判断状态流转是否合法；未知状态或不可流转返回 False。"""
    return next_status in METHOD_TRANSITIONS.get(current_status, ())


def validate_transition(current_status: str, next_status: str) -> None:
    """校验状态流转；非法流转抛出 :class:`MethodLifecycleError`。"""
    if not can_transition(current_status, next_status):
        raise MethodLifecycleError(
            f"非法方法状态流转：{current_status} -> {next_status}"
        )


def is_content_immutable(status: str) -> bool:
    """已发布（及之后）内容不可原地编辑。"""
    return status in METHOD_IMMUTABLE_STATUSES


def validate_content_edit(status: str) -> None:
    """校验是否允许原地编辑内容；已发布内容抛出 :class:`MethodLifecycleError`。"""
    if is_content_immutable(status):
        raise MethodLifecycleError(f"状态 {status} 的内容不可原地编辑")


def is_method_selectable(status: str) -> bool:
    """只有 published 版本可被新任务选择（deprecated/revoked 阻止新选择）。"""
    return status in METHOD_SELECTABLE_STATUSES


def blocks_new_dispatch(status: str) -> bool:
    """revoked 立即禁止新派发。"""
    return status in METHOD_BLOCKS_NEW_DISPATCH_STATUSES


@dataclass(frozen=True, slots=True)
class ReleasePreview:
    """发布预演结果：解析依赖后给出摘要与不兼容阻塞项。"""

    manifest_ref: str
    digest: str
    blockers: tuple[str, ...] = ()
    resolved_versions: Mapping[str, str] | None = None
    compatible: bool = True


@dataclass(frozen=True, slots=True)
class ReleaseReceipt:
    """发布/回退业务回执；回退同样写入新的发布记录。"""

    release_id: str
    scope: str
    manifest_ref: str
    version: int = 1
    digest: str = ""
    replayed: bool = False


class MethodService:
    """方法版本服务端口（占位，实现留待后续 Wave）。"""

    async def create_draft(
        self,
        context: CommandContext,
        *,
        name: str,
        version: str,
        content_ref: str,
        dependencies: Sequence[str] = (),
        owner: str | None = None,
    ) -> Mapping[str, Any]:
        """创建方法草案（draft）。"""
        raise NotImplementedError("Wave 1 skeleton: MethodService.create_draft")

    async def check(
        self,
        context: CommandContext,
        *,
        name: str,
        version: str,
    ) -> Mapping[str, Any]:
        """检查方法草案并推进到 checked。"""
        raise NotImplementedError("Wave 1 skeleton: MethodService.check")

    async def publish(
        self,
        context: CommandContext,
        *,
        name: str,
        version: str,
    ) -> Mapping[str, Any]:
        """发布已检查的方法版本（不可变内容）。"""
        raise NotImplementedError("Wave 1 skeleton: MethodService.publish")

    async def deprecate(
        self,
        context: CommandContext,
        *,
        name: str,
        version: str,
    ) -> Mapping[str, Any]:
        """废弃已发布方法：阻止新选择但允许回读旧记录。"""
        raise NotImplementedError("Wave 1 skeleton: MethodService.deprecate")

    async def revoke(
        self,
        context: CommandContext,
        *,
        name: str,
        version: str,
        reason: str | None = None,
    ) -> Mapping[str, Any]:
        """撤销方法版本：立即禁止新派发并识别受影响在途实例。"""
        raise NotImplementedError("Wave 1 skeleton: MethodService.revoke")

    async def rollback(
        self,
        context: CommandContext,
        *,
        name: str,
        target_version: str,
    ) -> Mapping[str, Any]:
        """回退：创建一条指向旧制品的新发布记录，仍需满足当前权限与安全限制。"""
        raise NotImplementedError("Wave 1 skeleton: MethodService.rollback")


class ReleaseService:
    """发布清单服务端口（占位，实现留待后续 Wave）。"""

    async def preview_release(
        self,
        context: CommandContext,
        *,
        manifest_ref: str,
    ) -> ReleasePreview:
        """解析模型/角色/技能/工具/策略版本，列出不兼容项与摘要。"""
        raise NotImplementedError("Wave 1 skeleton: ReleaseService.preview_release")

    async def publish_release(
        self,
        context: CommandContext,
        *,
        manifest_ref: str,
        digest: str,
    ) -> ReleaseReceipt:
        """绑定已核配置摘要并记录生效策略（发布或回退都写新记录）。"""
        raise NotImplementedError("Wave 1 skeleton: ReleaseService.publish_release")

    async def rollback_release(
        self,
        context: CommandContext,
        *,
        manifest_ref: str,
        target_version: int,
    ) -> ReleaseReceipt:
        """回退到旧版本：创建新发布记录而不改写历史固定版本。"""
        raise NotImplementedError("Wave 1 skeleton: ReleaseService.rollback_release")


__all__ = [
    "INTERNAL_DEFAULT_SWITCHES",
    "METHOD_BLOCKS_NEW_DISPATCH_STATUSES",
    "METHOD_BLOCKS_NEW_SELECTION_STATUSES",
    "METHOD_CHECKED",
    "METHOD_DEPRECATED",
    "METHOD_DRAFT",
    "METHOD_IMMUTABLE_STATUSES",
    "METHOD_PUBLISHED",
    "METHOD_REVOKED",
    "METHOD_SELECTABLE_STATUSES",
    "METHOD_STATUSES",
    "METHOD_TRANSITIONS",
    "PILOT_SWITCHES",
    "PROJECT_CAPABILITY_SWITCHES",
    "MethodLifecycleError",
    "MethodService",
    "ReleasePreview",
    "ReleaseReceipt",
    "ReleaseService",
    "blocks_new_dispatch",
    "can_transition",
    "is_content_immutable",
    "is_method_selectable",
    "validate_content_edit",
    "validate_transition",
]
