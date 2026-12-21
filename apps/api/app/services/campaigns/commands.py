"""Campaign 命令服务占位（DD01 / DD05 / DD08，Wave 1 骨架）。

命令行服务是 Campaign 权威记录的唯一写入入口。所有 POST 命令遵循设计 §7.2：

- **幂等键**：请求头 ``X-Idempotency-Key`` 与 ``actor + scope + operation`` 共同构成
  唯一键；同键同文重放返回原业务回执（HTTP 追踪号可变化），同键异文返回
  ``409 KEY_REUSED``。鉴权必须在回读重放之前完成。
- **乐观版本**：写命令体内携带 ``expected_revision``；与当前版本不一致返回
  ``409 STALE_REVISION``，由调用方刷新差异后重新提案。
- **计划摘要**：授权命令携带 ``plan_digest``；摘要失配返回 ``409 PLAN_DRIFT``，
  数量/预算超限返回 ``409 BUDGET_CONFLICT``。

本模块当前只定义端口与语义，不连接数据库、不派发计算。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

#: 所有 POST 命令必须携带的幂等键请求头名。
IDEMPOTENCY_KEY_HEADER = "X-Idempotency-Key"

#: 相同幂等键但请求体摘要不同时的错误码语义（供上层映射 HTTP 409）。
KEY_REUSED = "KEY_REUSED"
#: 乐观版本与当前版本不一致时的错误码语义（HTTP 409）。
STALE_REVISION = "STALE_REVISION"
#: 授权计划摘要与当前编译结果不一致时的错误码语义（HTTP 409）。
PLAN_DRIFT = "PLAN_DRIFT"


@dataclass(frozen=True)
class CommandContext:
    """一次命令调用的上下文：操作者从认证上下文取，不信任请求体。"""

    project_id: str
    campaign_id: str | None
    actor_id: str
    idempotency_key: str
    request_digest: str | None = None


@dataclass(frozen=True)
class CommandReceipt:
    """命令受理回执；重放时返回同一业务回执。"""

    operation: str
    idem_key: str
    accepted: bool
    status: str = "accepted"
    payload: dict[str, Any] = field(default_factory=dict)


class CampaignCommandService:
    """Campaign 命令服务端口（占位，实现留待后续 Wave）。

    约定：所有写方法都在单个事务内完成「校验 → 写入 → 事件/发件箱」，
    并且**事务提交前不得启动任何计算或外部调用**。
    """

    async def create_campaign(
        self,
        context: CommandContext,
        *,
        goal: str,
        snapshot_ref: str | None = None,
    ) -> CommandReceipt:
        """创建 Campaign、初始 Revision 与主线程，返回 campaign_id/revision/thread_id。"""
        raise NotImplementedError("Wave 1 skeleton: create_campaign")

    async def preview(
        self,
        context: CommandContext,
        *,
        expected_revision: int,
    ) -> CommandReceipt:
        """预演当前计划：返回 plan_digest、成本上限、阻塞项与受影响分支。

        预演不得派发任何实验作业。
        """
        raise NotImplementedError("Wave 1 skeleton: preview")

    async def authorize(
        self,
        context: CommandContext,
        *,
        expected_revision: int,
        plan_digest: str,
        scope_ref: str,
        budget_limit: float,
    ) -> CommandReceipt:
        """一次授权：核对 revision/摘要/余额/到期/暂停状态，同事务写入授权或引用既有授权。"""
        raise NotImplementedError("Wave 1 skeleton: authorize")

    async def submit_thread_input(
        self,
        context: CommandContext,
        *,
        thread_id: str,
        mode: str,
        text: str,
        expected_revision: int,
    ) -> CommandReceipt:
        """向指定线程提交输入；入口先记录 received，实际应用由独立事件说明。"""
        raise NotImplementedError("Wave 1 skeleton: submit_thread_input")

    async def apply_branch_command(
        self,
        context: CommandContext,
        *,
        branch_id: str,
        command: str,
        expected_revision: int,
    ) -> CommandReceipt:
        """向分支下发控制命令（如暂停/继续/停止），只写控制行与异步通知。"""
        raise NotImplementedError("Wave 1 skeleton: apply_branch_command")

    async def cancel_job(
        self,
        context: CommandContext,
        *,
        job_id: str,
        expected_revision: int,
        reason: str | None = None,
    ) -> CommandReceipt:
        """请求取消公开作业引用对应的执行意图；远端未确认时保留预算预留。"""
        raise NotImplementedError("Wave 1 skeleton: cancel_job")

    async def create_revision(
        self,
        context: CommandContext,
        *,
        expected_revision: int,
        changes: dict[str, Any],
    ) -> CommandReceipt:
        """基于差异生成新 Revision；扩大范围只生成待授权案，不自动复用旧授权。"""
        raise NotImplementedError("Wave 1 skeleton: create_revision")

    async def create_handoff_draft(
        self,
        context: CommandContext,
        *,
        expected_revision: int,
        recommendation_version: int,
        candidate_ids: list[str],
    ) -> CommandReceipt:
        """固定建议版本生成交接草稿；只产出内部草稿，不执行发送。"""
        raise NotImplementedError("Wave 1 skeleton: create_handoff_draft")
