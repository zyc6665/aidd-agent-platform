"""提案与计划编译器占位（DD05，Wave 1 骨架）。

将目标、假设、技能与项目规则编译为可验证的动作 DAG 草案。编译器只生成提案和
稳定摘要，不授予权限、不创建任务、不触达执行后端。
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

#: 允许模型提交的步骤种类（计算子图由工作流承载，聚合进入证据服务）。
STEP_KIND_COMPUTE = "compute"
STEP_KIND_REDUCE = "reduce"

#: 预演阻塞项机器码（示例，供上层映射 422/未可执行原因）。
BLOCKER_UNSUPPORTED_NODE = "UNSUPPORTED_NODE"
BLOCKER_INVALID_BINDING = "INVALID_BINDING"
BLOCKER_MISSING_CAPABILITY = "MISSING_CAPABILITY"


@dataclass(frozen=True)
class PlanStep:
    """计划中的单个步骤：显式声明依赖、输入与输出槽位。"""

    step_id: str
    kind: str
    capability: str
    requires: tuple[str, ...] = ()
    inputs: Mapping[str, Any] = field(default_factory=dict)
    outputs: tuple[str, ...] = ()


@dataclass(frozen=True)
class PlanPreview:
    """预演结果：授权卡绑定 ``plan_digest`` 与允许的变化范围。"""

    plan_ref: str
    plan_digest: str
    revision: int
    cycle: int
    branch_id: str
    input_refs: tuple[str, ...] = ()
    tool_versions: Mapping[str, str] = field(default_factory=dict)
    cost_bound: float = 0.0
    blockers: tuple[str, ...] = ()
    affected_branches: tuple[str, ...] = ()


def stable_plan_payload(plan: Mapping[str, Any]) -> dict[str, Any]:
    """抽取参与摘要计算的稳定字段，剔除展示文案、请求时间与临时链接。"""
    allowed = (
        "campaign_id",
        "revision",
        "cycle",
        "branch_id",
        "goal",
        "input_refs",
        "hard",
        "preference",
        "steps",
        "stop_if",
    )
    return {key: plan.get(key) for key in allowed if key in plan}


def compute_plan_digest(plan: Mapping[str, Any]) -> str:
    """对稳定序列化的实际绑定计算 plan_digest（sha256 十六进制）。"""
    serialized = json.dumps(
        stable_plan_payload(plan),
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(serialized.encode("utf-8")).hexdigest()


class PlanCompiler:
    """计划编译器端口（占位，实现留待后续 Wave）。"""

    def compile(
        self,
        *,
        campaign_id: str,
        revision: int,
        cycle: int,
        branch_id: str,
        goal: str,
        hypotheses: Sequence[Mapping[str, Any]] = (),
        skills: Sequence[Mapping[str, Any]] = (),
        project_rules: Mapping[str, Any] | None = None,
    ) -> PlanPreview:
        """把目标/假设/技能编译为绑定草案，返回带 ``plan_digest`` 的 ``PlanPreview``。

        实现须解析引用、核对输入槽位、检查 DAG 无环与重复节点、展开上下界，
        并复用平台已有的工作流定义验证；模型不能设置任务归属与内部字段。
        """
        raise NotImplementedError("Wave 1 skeleton: PlanCompiler.compile")

    def validate_dag(self, steps: Sequence[PlanStep]) -> list[str]:
        """检查步骤依赖无环且无悬空引用，返回问题列表（空表示通过）。"""
        step_ids = {step.step_id for step in steps}
        if len(step_ids) != len(steps):
            return ["duplicate_step_id"]
        problems: list[str] = []
        for step in steps:
            for req in step.requires:
                if req not in step_ids:
                    problems.append(f"missing_dependency:{step.step_id}:{req}")
        if _has_cycle(steps):
            problems.append("cyclic_dependency")
        return problems


def _has_cycle(steps: Sequence[PlanStep]) -> bool:
    """三色 DFS 检测依赖环（纯函数，便于单测）。"""
    graph = {step.step_id: tuple(step.requires) for step in steps}
    state: dict[str, int] = {}

    def visit(node: str) -> bool:
        current = state.get(node, 0)
        if current == 1:
            return True
        if current == 2:
            return False
        state[node] = 1
        for dep in graph.get(node, ()):
            if dep in graph and visit(dep):
                return True
        state[node] = 2
        return False

    return any(visit(node) for node in graph)
