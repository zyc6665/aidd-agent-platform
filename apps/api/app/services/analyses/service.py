"""隔离分析服务骨架（Phase C / 设计 §3.1、§7 DD08）。

AnalysisSpec@1 固定任务/权限绑定、程序版本与镜像、资源限额、隔离配置与输出要求。
服务端负责：检查工具覆盖、固化代码/镜像/输入摘要、预演费用上界与隔离状态、
经 A 的预算预留/ExecutionIntent/工作流接单提交；实际隔离能力不可验证时只允许
存储提案，禁止回退宿主执行器。
"""

from __future__ import annotations

from dataclasses import dataclass, field

from app.services.campaigns.commands import CommandContext

#: 分析业务状态常量（设计 §3.1）。
ANALYSIS_PROPOSED = "proposed"
ANALYSIS_BLOCKED = "blocked"
ANALYSIS_RESERVED = "reserved"
ANALYSIS_RUNNING = "running"
ANALYSIS_QUARANTINED = "quarantined"
ANALYSIS_VERIFIED = "verified"
ANALYSIS_REJECTED = "rejected"
ANALYSIS_RECONCILING = "reconciling"

ANALYSIS_STATES: tuple[str, ...] = (
    ANALYSIS_PROPOSED,
    ANALYSIS_BLOCKED,
    ANALYSIS_RESERVED,
    ANALYSIS_RUNNING,
    ANALYSIS_QUARANTINED,
    ANALYSIS_VERIFIED,
    ANALYSIS_REJECTED,
    ANALYSIS_RECONCILING,
)

#: 每个状态允许的下一步与不能推断的语义说明。
ANALYSIS_ALLOWED_NEXT_STEPS: dict[str, tuple[str, ...]] = {
    ANALYSIS_PROPOSED: ("补齐授权或环境", "重新预演"),
    ANALYSIS_BLOCKED: ("补齐授权或环境", "重新预演"),
    ANALYSIS_RESERVED: ("观察进度", "申请取消"),
    ANALYSIS_RUNNING: ("观察进度", "申请取消"),
    ANALYSIS_QUARANTINED: ("回收输出并检查",),
    ANALYSIS_VERIFIED: ("引用合格产物",),
    ANALYSIS_REJECTED: ("列出失败原因",),
    ANALYSIS_RECONCILING: ("核实后端状态", "补齐计量"),
}

ANALYSIS_STATE_CANNOT_INFER: dict[str, tuple[str, ...]] = {
    ANALYSIS_PROPOSED: ("已经运行",),
    ANALYSIS_BLOCKED: ("已经运行",),
    ANALYSIS_RESERVED: ("额度已经结清",),
    ANALYSIS_RUNNING: ("额度已经结清",),
    ANALYSIS_QUARANTINED: ("程序退出为零即可信",),
    ANALYSIS_VERIFIED: ("单次验证代表已获团队发布权限",),
    ANALYSIS_REJECTED: ("单次验证代表已获团队发布权限",),
    ANALYSIS_RECONCILING: ("失联代表进程停止",),
}

#: 默认隔离配置（服务端可取更严格交集）。
DEFAULT_NETWORK = "disabled"
DEFAULT_INPUT_MODE = "read_only"


@dataclass(frozen=True, slots=True)
class AnalysisSpecDraft:
    """AnalysisSpec@1 草案：所有权限、程序、限额与输出要求均由服务端绑定。"""

    campaign_id: str
    revision: int
    branch_id: str
    code_ref: str
    code_digest: str
    image_digest: str
    entrypoint_id: str
    output_slot: str
    output_schema_ref: str
    purpose: str
    input_refs: tuple[str, ...] = ()
    grant_ref: str | None = None
    cpu_seconds: int = 0
    memory_mib: int = 0
    wall_seconds: int = 0
    output_mib: int = 0
    pids: int = 0
    network: str = DEFAULT_NETWORK
    input_mode: str = DEFAULT_INPUT_MODE
    checks: tuple[str, ...] = ()
    parent_analysis_ref: str | None = None


@dataclass(frozen=True, slots=True)
class AnalysisPreview:
    """只读预演结果：不派发任何实验作业。"""

    scope_ref: str
    preview_ref: str
    digest: str
    cost_bound: int = 0
    isolated: bool = False
    input_refs: tuple[str, ...] = ()
    plan_ref: str | None = None
    blockers: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class AnalysisReceipt:
    """分析提交受理回执。"""

    analysis_id: str
    intent_id: str
    status: str = ANALYSIS_RESERVED
    replayed: bool = False


@dataclass(frozen=True, slots=True)
class AttemptState:
    """一次分析尝试的可见状态与输出检查结果。"""

    analysis_id: str
    attempt: int
    state: str
    execution_intent_id: str | None = None
    cost_units: int = 0
    output_status: str = "pending"
    verified_artifact_ref: str | None = None
    failure_reason: str | None = None
    checks: tuple[str, ...] = field(default_factory=tuple)


class AnalysisService:
    """隔离分析服务端口（占位，实现留待后续 Wave）。"""

    async def preview(
        self,
        context: CommandContext,
        draft: AnalysisSpecDraft,
    ) -> AnalysisPreview:
        """只读预演分析规格：计算 scope_ref、digest、费用上界与隔离状态。"""
        raise NotImplementedError("Wave 1 skeleton: AnalysisService.preview")

    async def submit(
        self,
        context: CommandContext,
        *,
        expected_revision: int,
        preview_ref: str,
        digest: str,
    ) -> AnalysisReceipt:
        """复查授权与预演摘要后提交分析（复用 A 的预留/意图/工作流接单）。"""
        raise NotImplementedError("Wave 1 skeleton: AnalysisService.submit")

    async def get(
        self,
        context: CommandContext,
        *,
        analysis_id: str,
    ) -> AttemptState:
        """读取分析代码版本、执行状态、输出检查与合格产物引用。"""
        raise NotImplementedError("Wave 1 skeleton: AnalysisService.get")


__all__ = [
    "ANALYSIS_ALLOWED_NEXT_STEPS",
    "ANALYSIS_BLOCKED",
    "ANALYSIS_PROPOSED",
    "ANALYSIS_QUARANTINED",
    "ANALYSIS_RECONCILING",
    "ANALYSIS_REJECTED",
    "ANALYSIS_RESERVED",
    "ANALYSIS_RUNNING",
    "ANALYSIS_STATE_CANNOT_INFER",
    "ANALYSIS_STATES",
    "ANALYSIS_VERIFIED",
    "AnalysisPreview",
    "AnalysisReceipt",
    "AnalysisService",
    "AnalysisSpecDraft",
    "AttemptState",
    "DEFAULT_INPUT_MODE",
    "DEFAULT_NETWORK",
]
