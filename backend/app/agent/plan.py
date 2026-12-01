"""规划：提示词构造、模型输出的校验与兜底。

产品线的设计原则在这里落地（docs/archive-upstream/plans/2026-06-01-aidd-agent-design.md
决策 4）：**LLM 只参与意图理解，不直接执行**。模型可以选工具、给参数建议，
但工具必须在白名单里、类型必须对得上、参数必须落在工具 schema 内；
任何不合规都退回平台内置的确定性计划。
"""

from __future__ import annotations

import json
from typing import Any

STAGES: list[dict[str, Any]] = [
    {
        "key": "structure",
        "title": "靶点结构预测",
        "slugs": ["boltz2-structure-prediction"],
        "detail": "根据靶点氨基酸序列预测蛋白三维结构",
    },
    {
        "key": "pocket",
        "title": "口袋预测",
        "slugs": ["lvpocket-pocket-prediction"],
        "detail": "在预测结构上识别可成药的结合口袋",
    },
    {
        "key": "generation",
        "title": "分子生成",
        "slugs": ["lddm-pocket-ligand-generation", "pocket2mol-pocket-ligand-generation"],
        "detail": "以口袋为条件生成候选小分子",
    },
    {
        "key": "admet",
        "title": "ADMET 性质预测",
        "slugs": ["molp-pc-property-prediction"],
        "detail": "预测候选分子的吸收、分布、代谢、毒性等性质",
    },
]

DEFAULT_TOOL_BY_STAGE = {
    "structure": "boltz2-structure-prediction",
    "pocket": "lvpocket-pocket-prediction",
    "generation": "lddm-pocket-ligand-generation",
    "admet": "molp-pc-property-prediction",
}

DEFAULT_PARAMS: dict[str, dict[str, Any]] = {
    "boltz2-structure-prediction": {
        "sampling_steps": 50,
        "recycling_steps": 1,
        "diffusion_samples": 1,
        "seed": 42,
    },
    "lddm-pocket-ligand-generation": {"generation_mode": "denovo", "n_samples": 10},
    "pocket2mol-pocket-ligand-generation": {},
    "lvpocket-pocket-prediction": {},
    "molp-pc-property-prediction": {},
}

SYSTEM_PROMPT = """你是「中国医药 AIDD 平台」里的药物发现智能体，用中文回答。

你的职责只有两件：
1. 读懂用户的研究目标，从平台已有工具里挑出执行顺序；
2. 输出一个严格的 JSON 计划，交给平台去真实执行。

硬性规则：
- 本次只允许一条四段式流水线，顺序固定：靶点结构预测 → 口袋预测 → 分子生成 → ADMET 性质预测。
- 每一步的 tool_slug 必须从「可用工具」里选，且符合该段允许的工具；不要臆造工具名。
- 参数必须落在该工具的参数列表内；拿不准就不要给参数（留空对象）。
- 不要编造任何文件路径、artifact id、任务 id。
- 只输出 JSON，不要解释、不要 Markdown 代码块以外的内容。"""

PLAN_SHAPE = {
    "intent": "一句话复述用户的研究目标",
    "narrative": "2-4 句中文说明你打算怎么做、为什么这么选工具；面向业务用户",
    "protein_id": "从上下文 proteins 里选择的 protein_id，没有合适就填 null",
    "steps": [
        {
            "key": "structure",
            "tool_slug": "boltz2-structure-prediction",
            "title": "靶点结构预测",
            "detail": "一句话说明这一步做什么",
            "params": {},
        }
    ],
}


def build_prompt(context: dict[str, Any], user_message: str) -> list[dict[str, str]]:
    compact = {
        "项目": context.get("project"),
        "靶点": context.get("targets"),
        "蛋白": context.get("proteins"),
        "已有产物统计": context.get("artifact_summary"),
        "最近任务": context.get("recent_tasks"),
        "可用工具": context.get("tools"),
    }
    user = (
        "【项目上下文（来自平台数据库）】\n"
        + json.dumps(compact, ensure_ascii=False, indent=1)[:12000]
        + "\n\n【本次四段式流水线允许的阶段与工具】\n"
        + json.dumps(
            [{"key": s["key"], "title": s["title"], "allowed_slugs": s["slugs"]} for s in STAGES],
            ensure_ascii=False,
        )
        + "\n\n【输出 JSON 形状】\n"
        + json.dumps(PLAN_SHAPE, ensure_ascii=False)
        + "\n\n【用户请求】\n"
        + user_message
        + "\n\n请只输出符合上述形状的 JSON。steps 必须恰好 4 个，key 依次为 structure、pocket、generation、admet。"
    )
    return [
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "user", "content": user},
    ]


def _catalog_index(context: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {item["slug"]: item for item in context.get("tools") or []}


def normalize_plan(raw: dict[str, Any] | None, context: dict[str, Any]) -> tuple[dict[str, Any], list[str]]:
    """校验模型计划；返回 (计划, 问题列表)。无法修复时用兜底计划。"""
    issues: list[str] = []
    catalog = _catalog_index(context)
    proteins = context.get("proteins") or []

    def fallback(reason: str) -> tuple[dict[str, Any], list[str]]:
        issues.append(reason)
        return default_plan(context), issues

    if not isinstance(raw, dict):
        return fallback("模型未返回可解析的 JSON 计划，已使用平台内置计划")

    raw_steps = raw.get("steps")
    if not isinstance(raw_steps, list) or not raw_steps:
        return fallback("模型计划缺少 steps，已使用平台内置计划")

    by_key: dict[str, dict[str, Any]] = {}
    for item in raw_steps:
        if isinstance(item, dict) and item.get("key") in {s["key"] for s in STAGES}:
            by_key.setdefault(str(item["key"]), item)

    steps: list[dict[str, Any]] = []
    for stage in STAGES:
        candidate = by_key.get(stage["key"]) or {}
        slug = str(candidate.get("tool_slug") or "").strip()
        if slug not in stage["slugs"] or slug not in catalog:
            if slug:
                issues.append(f"{stage['title']} 的工具 {slug} 不在允许范围，已改用默认工具")
            slug = DEFAULT_TOOL_BY_STAGE[stage["key"]]
        tool_meta = catalog.get(slug) or {}
        allowed_params = set(tool_meta.get("params") or [])
        params = candidate.get("params") if isinstance(candidate.get("params"), dict) else {}
        filtered = {k: v for k, v in params.items() if k in allowed_params}
        if len(filtered) != len(params):
            issues.append(f"{stage['title']} 的部分参数不在工具 schema 内，已忽略")
        merged = {**DEFAULT_PARAMS.get(slug, {}), **filtered}
        steps.append(
            {
                "key": stage["key"],
                "title": stage["title"],
                "tool_slug": slug,
                "tool_name": tool_meta.get("name") or slug,
                "detail": str(candidate.get("detail") or stage["detail"])[:200],
                "params": merged,
            }
        )

    protein_id = raw.get("protein_id")
    if protein_id and protein_id not in {p["protein_id"] for p in proteins}:
        issues.append("模型选择的 protein_id 不在本项目内，已改用默认蛋白")
        protein_id = None

    plan = {
        "intent": str(raw.get("intent") or "复现四段式药物发现流水线")[:300],
        "narrative": str(raw.get("narrative") or "")[:800],
        "protein_id": protein_id,
        "steps": steps,
    }
    return plan, issues


def default_plan(context: dict[str, Any]) -> dict[str, Any]:
    catalog = _catalog_index(context)
    steps = []
    for stage in STAGES:
        slug = DEFAULT_TOOL_BY_STAGE[stage["key"]]
        steps.append(
            {
                "key": stage["key"],
                "title": stage["title"],
                "tool_slug": slug,
                "tool_name": (catalog.get(slug) or {}).get("name") or slug,
                "detail": stage["detail"],
                "params": dict(DEFAULT_PARAMS.get(slug, {})),
            }
        )
    return {
        "intent": "对项目靶点执行 结构预测 → 口袋预测 → 分子生成 → ADMET 四段式流程",
        "narrative": (
            "我按平台既有的四段式流水线执行：先用 Boltz-2 由靶点序列预测蛋白结构，"
            "再用 LVpocket 在结构上识别结合口袋，随后以口袋为条件做分子生成，"
            "最后对生成的候选分子做 ADMET 性质预测。所有计算都提交为平台上的真实任务。"
        ),
        "protein_id": (context.get("proteins") or [{}])[0].get("protein_id"),
        "steps": steps,
    }
