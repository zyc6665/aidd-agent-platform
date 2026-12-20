"""研究智能体角色标识与声明。

角色范围来自设计文档 §3.2。当前阶段（Phase A）仅开放：
- ``lead`` 主智能体（主线程）；
- ``reviewer`` 只读复核咨询实例（已登记）。

其余角色先声明保留，待 Phase B 开放多专家并行、自动邀请与用户自创实例。
同一推理端点可以承载所有角色；角色定义单独版本化，包含指令、可用动作、
读范围、返回 Schema、超时、默认策略与交付约定。
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum


class RoleId(StrEnum):
    """研究智能体角色标识（值与对外协议中的角色名一致）。"""

    LEAD = "lead"
    CONTEXT = "context"
    DESIGNER = "designer"
    ROUTE_SCREEN = "route.screen"
    ROUTE_OPTIMIZE = "route.optimize"
    ROUTE_DENOVO = "route.denovo"
    ANALYST = "analyst"
    REVIEWER = "reviewer"


class Phase(StrEnum):
    """能力开放阶段（A / B / C）。"""

    A = "A"
    B = "B"
    C = "C"


@dataclass(frozen=True, slots=True)
class RoleSpec:
    """单个角色的静态声明。

    属性：
        role: 角色标识。
        display_name: 中文展示名。
        min_phase: 该角色最早可被实例化的阶段。
        phase_a_available: 当前 Phase A 是否允许实例化。
        activation: 启动条件与最小材料。
        inputs: 需要的最小输入材料清单。
        outputs: 允许返回的交付物要点。
        prohibitions: 角色禁止事项要点（红线）。
        version: 角色定义版本号（指令/动作/协议变更时递增）。
    """

    role: RoleId
    display_name: str
    min_phase: Phase
    phase_a_available: bool
    activation: str
    inputs: tuple[str, ...]
    outputs: tuple[str, ...]
    prohibitions: tuple[str, ...]
    version: str = "v1"


ROLE_SPECS: dict[RoleId, RoleSpec] = {
    RoleId.LEAD: RoleSpec(
        role=RoleId.LEAD,
        display_name="主智能体",
        min_phase=Phase.A,
        phase_a_available=True,
        activation="目标、项目范围、授权摘要、最新变更、待办、证据索引",
        inputs=(
            "目标版本",
            "项目范围与授权摘要",
            "最新用户变更",
            "待办与未结款项",
            "证据索引",
        ),
        outputs=(
            "澄清（clarify）",
            "提案（propose）",
            "委派（delegate）",
            "等待（wait）",
            "修订（revise）",
            "交付（finish）",
        ),
        prohibitions=(
            "只提案，无审批与调度凭据",
            "不得将预测写成实测",
            "不得代替研究员作正式选择",
            "未收到平台回执不得声称已提交计算",
        ),
    ),
    RoleId.CONTEXT: RoleSpec(
        role=RoleId.CONTEXT,
        display_name="资料助手",
        min_phase=Phase.B,
        phase_a_available=False,
        activation="需要解决数据集版本、历史失败或比较条件歧义",
        inputs=("歧义问题", "相关记录引用"),
        outputs=("事实列表", "引用", "缺失项", "冲突项"),
        prohibitions=(
            "直接查询可完成时不建独立线程",
            "不得把检索文本当作授权凭据",
        ),
    ),
    RoleId.DESIGNER: RoleSpec(
        role=RoleId.DESIGNER,
        display_name="设计专家",
        min_phase=Phase.B,
        phase_a_available=False,
        activation="存在多条可行路线或需要补证",
        inputs=("目标与约束", "已有证据索引", "可用能力"),
        outputs=("结构化提案", "输入", "可观察结果", "成本上界", "停止条件"),
        prohibitions=(
            "不得绕过 lead 直接提交整体计划",
            "不得省略成本上界与停止条件",
        ),
    ),
    RoleId.ROUTE_SCREEN: RoleSpec(
        role=RoleId.ROUTE_SCREEN,
        display_name="筛选专家",
        min_phase=Phase.B,
        phase_a_available=False,
        activation="存在可访问的已有库或历史候选",
        inputs=("可访问库或历史候选引用", "筛选条件"),
        outputs=("全量处理计划", "覆盖缺口说明"),
        prohibitions=(
            "禁止用聊天采样推断整库",
            "不得把未覆盖部分表述为已覆盖",
        ),
    ),
    RoleId.ROUTE_OPTIMIZE: RoleSpec(
        role=RoleId.ROUTE_OPTIMIZE,
        display_name="优化专家",
        min_phase=Phase.B,
        phase_a_available=False,
        activation="已固定母体、保留约束与可用工具",
        inputs=("固定母体", "保留约束", "可用工具"),
        outputs=("母体配对建议", "可比性要求"),
        prohibitions=(
            "母体不明时只阻塞本路，不得自行假设母体",
        ),
    ),
    RoleId.ROUTE_DENOVO: RoleSpec(
        role=RoleId.ROUTE_DENOVO,
        display_name="生成专家",
        min_phase=Phase.B,
        phase_a_available=False,
        activation="有可用口袋版本及匹配的生成能力",
        inputs=("口袋版本", "匹配的生成能力签名"),
        outputs=("独立来源", "生成批次"),
        prohibitions=(
            "无合格输入时不得擅自替换目标",
        ),
    ),
    RoleId.ANALYST: RoleSpec(
        role=RoleId.ANALYST,
        display_name="分析专家",
        min_phase=Phase.B,
        phase_a_available=False,
        activation="指标汇总、敏感性或现有工具不能满足的统计需求",
        inputs=("指标数据引用", "分析需求"),
        outputs=("分析产物", "覆盖明细", "代码与检查结果"),
        prohibitions=(
            "代码只可交隔离环境执行",
            "不得改写原始指标值",
        ),
    ),
    RoleId.REVIEWER: RoleSpec(
        role=RoleId.REVIEWER,
        display_name="复核专家",
        min_phase=Phase.A,
        phase_a_available=True,
        activation="新候选建议、冲突或研究员要求复核",
        inputs=("冻结的目标", "原始证据", "规则", "待复核建议"),
        outputs=("支持项", "反例", "缺证", "建议撤回项", "证据"),
        prohibitions=(
            "只能读，不能改计划",
            "不能审批或作正式决定",
            "不得改变原始值",
        ),
    ),
}

# Phase A 允许实例化的角色：主线程 lead 与只读 reviewer 咨询实例。
PHASE_A_ACTIVE_ROLES: frozenset[RoleId] = frozenset(
    {RoleId.LEAD, RoleId.REVIEWER}
)
