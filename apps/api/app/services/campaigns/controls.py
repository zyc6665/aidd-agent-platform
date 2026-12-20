"""分支控制命令与人工接管服务骨架（Phase B / 设计 v2.0 §4.2）。

支持命令集合：``takeover`` / ``return_control`` / ``pause`` / ``resume`` /
``stop_agent``。所有写动作校验 ``expected_revision`` 与 ``expected_control_epoch``：

- 处理优先级：权限撤销与停止 > 接管与暂停 > steer > 正常派发 > follow_up；
- 受控分支缺少 ``If-Match`` 返回 428，旧 ETag 返回 412；
- 暂停保持原控制人；接管改为人工控制；归还后若原暂停仍在则保持暂停；
- 没有收到控制权的专家不能替用户归还，无权限专家不得归还；
- 旧请求重放先鉴权再查原回执；旧代次交付归档不应用，已获凭据的在途作业按在途列出，
  取消需另发命令，结算不能丢。
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum

from app.services.campaigns.commands import CommandContext

IF_MATCH_HEADER = "If-Match"

#: HTTP 状态码语义（受控分支缺 If-Match / 旧 ETag）。
HTTP_PRECONDITION_REQUIRED = 428
HTTP_PRECONDITION_FAILED = 412
HTTP_FORBIDDEN = 403
HTTP_CONFLICT = 409


class BranchCommand(StrEnum):
    """B 阶段分支控制命令（与契约枚举一致）。"""

    TAKEOVER = "takeover"
    RETURN_CONTROL = "return_control"
    PAUSE = "pause"
    RESUME = "resume"
    STOP_AGENT = "stop_agent"


CONTROL_COMMANDS: tuple[str, ...] = tuple(command.value for command in BranchCommand)

#: 干预优先级（高 → 低）。
CONTROL_PRIORITY_REVOKE_OR_STOP = "revoke_permission_or_stop"
CONTROL_PRIORITY_TAKEOVER_OR_PAUSE = "takeover_or_pause"
CONTROL_PRIORITY_STEER = "steer"
CONTROL_PRIORITY_DISPATCH = "dispatch"
CONTROL_PRIORITY_FOLLOW_UP = "follow_up"

INTERVENTION_PRIORITY_ORDER: tuple[str, ...] = (
    CONTROL_PRIORITY_REVOKE_OR_STOP,
    CONTROL_PRIORITY_TAKEOVER_OR_PAUSE,
    CONTROL_PRIORITY_STEER,
    CONTROL_PRIORITY_DISPATCH,
    CONTROL_PRIORITY_FOLLOW_UP,
)
#: 数值越小优先级越高。
INTERVENTION_PRIORITY_RANK: dict[str, int] = {
    name: rank for rank, name in enumerate(INTERVENTION_PRIORITY_ORDER)
}


class ControlError(ValueError):
    """控制命令/SLA 语义错误基类（上层按 ``status_code`` 映射 HTTP 响应）。"""

    status_code: int = HTTP_CONFLICT

    def __init__(self, reason: str, *, fields: tuple[str, ...] = ()) -> None:
        super().__init__(reason)
        self.reason = reason
        self.fields = fields


class PreconditionRequiredError(ControlError):
    """受控分支缺少 If-Match 头（HTTP 428）。"""

    status_code = HTTP_PRECONDITION_REQUIRED


class PreconditionFailedError(ControlError):
    """If-Match/ETag 已过期（HTTP 412）。"""

    status_code = HTTP_PRECONDITION_FAILED


class ControlForbiddenError(ControlError):
    """当前主体无权执行该控制命令（HTTP 403）。"""

    status_code = HTTP_FORBIDDEN


@dataclass(frozen=True, slots=True)
class ControlRequest:
    """一次分支控制请求；操作者身份由认证上下文提供。"""

    branch_id: str
    command: BranchCommand | str
    expected_revision: int
    expected_control_epoch: int
    actor_id: str
    actor_kind: str = "researcher"
    if_match: str | None = None
    idempotency_key: str | None = None


@dataclass(frozen=True, slots=True)
class ControlReceipt:
    """控制命令业务回执；重放返回原回执。"""

    branch_id: str
    command: str
    control_epoch: int
    controller: str | None
    paused: bool
    state: str
    replayed: bool = False


class ControlService:
    """分支控制服务端口（占位，实现留待后续 Wave）。"""

    async def apply_command(
        self,
        context: CommandContext,
        request: ControlRequest,
    ) -> ControlReceipt:
        """应用分支控制命令（Wave 1 骨架未实现）。

        受控分支缺少 ``If-Match`` 抛 :class:`PreconditionRequiredError`（428），
        旧 ETag 抛 :class:`PreconditionFailedError`（412）；校验 expected_revision
        与 expected_control_epoch；控制代次变化后旧代次交付归档不应用。
        """
        raise NotImplementedError("Wave 1 skeleton: ControlService.apply_command")

    async def return_control(
        self,
        context: CommandContext,
        *,
        branch_id: str,
        expected_revision: int,
        expected_control_epoch: int,
        actor_id: str,
        if_match: str | None = None,
    ) -> ControlReceipt:
        """归还分支控制权（Wave 1 骨架未实现）。

        只有当前控制人可归还；未获控制权的专家不能替用户归还。归还后若原有暂停
        仍在则保持暂停，并递增控制代次使新执行段读取最新版本。
        """
        raise NotImplementedError("Wave 1 skeleton: ControlService.return_control")


__all__ = [
    "BranchCommand",
    "CONTROL_COMMANDS",
    "CONTROL_PRIORITY_DISPATCH",
    "CONTROL_PRIORITY_FOLLOW_UP",
    "CONTROL_PRIORITY_REVOKE_OR_STOP",
    "CONTROL_PRIORITY_STEER",
    "CONTROL_PRIORITY_TAKEOVER_OR_PAUSE",
    "ControlError",
    "ControlForbiddenError",
    "ControlReceipt",
    "ControlRequest",
    "ControlService",
    "HTTP_CONFLICT",
    "HTTP_FORBIDDEN",
    "HTTP_PRECONDITION_FAILED",
    "HTTP_PRECONDITION_REQUIRED",
    "IF_MATCH_HEADER",
    "INTERVENTION_PRIORITY_ORDER",
    "INTERVENTION_PRIORITY_RANK",
    "PreconditionFailedError",
    "PreconditionRequiredError",
]
