"""智能体规划层：把用户的一句话变成「可人工审批的工具链方案」，或者直接回答。

设计原则（与归档设计文档一致）：
- LLM 只做意图理解与选工具/排序/给参数，**不直接执行**；
- 工具必须来自平台真实注册的工具目录，参数必须落在该工具的 schema 内；
- 计划先落库并等人工确认（``awaiting_approval``），确认后才提交真实任务。
"""

from __future__ import annotations

import json
from typing import Any

MAX_STEPS = 6

# 平台里跑药物发现主流程常用的四个默认工具；只在模型未给出可用计划时兜底。
DEFAULT_TOOL_BY_STAGE = {
    "structure": "boltz2-structure-prediction",
    "pocket": "lvpocket-pocket-prediction",
    "generation": "lddm-pocket-ligand-generation",
    "admet": "molp-pc-property-prediction",
}

DEFAULT_PARAMS = {
    "boltz2-structure-prediction": {"sampling_steps": 50, "recycling_steps": 1, "seed": 42},
    "lddm-pocket-ligand-generation": {"generation_mode": "denovo", "n_samples": 10},
}

STAGES = [
    {
        "key": "structure",
        "title": "靶点结构预测",
        "detail": "用靶点序列预测蛋白三维结构",
        "slugs": ["boltz2-structure-prediction"],
    },
    {
        "key": "pocket",
        "title": "口袋预测",
        "detail": "在结构上识别可成药的结合口袋",
        "slugs": ["lvpocket-pocket-prediction"],
    },
    {
        "key": "generation",
        "title": "分子生成",
        "detail": "以口袋为条件生成候选分子",
        "slugs": ["lddm-pocket-ligand-generation", "pocket2mol-pocket-ligand-generation"],
    },
    {
        "key": "admet",
        "title": "ADMET 性质预测",
        "detail": "对候选分子批量预测理化与 ADMET 性质",
        "slugs": ["molp-pc-property-prediction"],
    },
]

SYSTEM_PROMPT = """你是「中国医药 AIDD 平台」里的药物发现智能体。你用中文和用户对话，有两种回复模式：

【模式一 chat】用户在提问、寒暄、讨论思路、问某个工具/产物是什么——你直接回答，不要给执行计划。
【模式二 plan】用户希望你真正去算东西（预测结构、找口袋、生成分子、算 ADMET、做对接等）——你输出一份可执行的工具链方案，等用户确认后由平台真实执行。

硬性规则：
- 只能用「可用工具」里列出的 tool_slug，不能臆造工具名；没有合适工具就说明原因并改用 chat。
- 每个参数必须来自该工具的参数列表，拿不准就不给（留空对象 {}）。
- 步骤按数据流顺序排列，前一步的产物会按类型自动接到后一步；需要多个分子生成分支时才拆多步。
- 不要编造文件路径、artifact id、任务 id、耗时。
- 只输出 JSON，不要输出 JSON 以外的文字。"""

PLAN_SHAPE = {
    "mode": "plan 或 chat",
    "reply": "给用户看的中文说明。plan 模式下写清方案要点与预期产物；chat 模式下就是你的回答",
    "intent": "一句话概括本次要达成的目标（chat 模式可留空）",
    "protein_id": "从上下文 proteins 里选择的 protein_id，没有合适就填 null",
    "steps": [
        {
            "key": "step1",
            "tool_slug": "boltz2-structure-prediction",
            "title": "中文步骤名",
            "detail": "这一步做什么、输入从哪来、产出什么",
            "params": {},
        }
    ],
}

_RUN_HINTS = (
    "跑", "执行", "开始", "做一遍", "算一下", "预测", "生成", "筛选", "对接", "建模",
    "pipeline", "流程", "试试", "来个", "重跑", "再跑", "提交",
)
# 追问/分析类措辞：即使句子里出现「生成」「预测」等词，也应该走对话模式分析已有结果，
# 而不是重新出一版计划。只有同时出现强执行措辞时才判为执行。
_ANALYSIS_HINTS = (
    "分析", "解释", "为什么", "评估", "评价", "总结", "解读", "怎么看", "怎么样",
    "如何", "对比", "比较", "查看", "看一下", "多少", "哪些", "建议", "是否",
)
_STRONG_RUN_HINTS = ("重跑", "再跑", "跑一遍", "执行", "提交", "开始跑", "开始执行")


def looks_like_run(text: str) -> bool:
    lowered = (text or "").lower()
    if any(hint in lowered for hint in _STRONG_RUN_HINTS):
        return True
    has_run = any(hint in lowered for hint in _RUN_HINTS)
    if has_run and any(hint in lowered for hint in _ANALYSIS_HINTS):
        return False
    return has_run


def build_prompt(
    context: dict[str, Any],
    user_message: str,
    history: list[dict[str, str]] | None = None,
    results: str = "",
) -> list[dict[str, str]]:
    compact = {
        "项目": context.get("project"),
        "靶点": context.get("targets"),
        "蛋白": context.get("proteins"),
        "已有产物统计": context.get("artifact_summary"),
        "最近任务": context.get("recent_tasks"),
        "可用工具": context.get("tools"),
    }
    user = (
        "【项目上下文（来自平台数据库，可直接作为上下文引用）】\n"
        + json.dumps(compact, ensure_ascii=False, indent=1)[:14000]
        + "\n\n【输出 JSON 形状】\n"
        + json.dumps(PLAN_SHAPE, ensure_ascii=False)
        + ("\n\n【本会话已经跑出来的结果（可作为下游分析依据）】\n" + results[:6000] if results else "")
        + "\n\n【用户本次请求】\n"
        + user_message
        + "\n\n请只输出符合上述形状的 JSON。"
    )
    messages: list[dict[str, str]] = [{"role": "system", "content": SYSTEM_PROMPT}]
    for item in (history or [])[-10:]:
        role = item.get("role")
        if role in {"user", "assistant"} and item.get("content"):
            messages.append({"role": role, "content": str(item["content"])[:4000]})
    messages.append({"role": "user", "content": user})
    return messages


CHAT_SYSTEM_PROMPT = """你是「中国医药 AIDD 平台」里的药物发现智能体，用中文简洁回答用户。
你可以看到当前项目的靶点、蛋白、已有产物和平台可用工具；如果消息里给了「本会话已经跑出来的结果」，
要直接引用其中的指标、表格行列数和具体数值做分析（例如分子数、置信度、ADMET 列名与取值），不要说看不到。
不要编造文件路径、任务 id 或不存在的产物；不确定就直说。回答控制在 300 字以内，可用短列表。"""


def describe_session_results(steps: list[dict[str, Any]], max_rows: int = 5) -> str:
    """把本会话已经跑出的步骤结果压成一段可读文本，供多轮追问做结果分析。"""
    lines: list[str] = []
    for index, step in enumerate(steps or [], start=1):
        if not isinstance(step, dict):
            continue
        title = step.get("title") or step.get("key") or f"步骤{index}"
        tool = step.get("tool_slug") or ""
        status = step.get("status") or "pending"
        lines.append(f"{index}. {title}（{tool}）状态={status}")
        outputs = step.get("outputs") or {}
        metrics = outputs.get("metrics") or []
        if metrics:
            pairs = [
                f"{item.get('label')}={item.get('value')}"
                for item in metrics
                if isinstance(item, dict) and item.get("label")
            ]
            if pairs:
                lines.append("   指标：" + "、".join(pairs))
        columns = outputs.get("columns") or []
        rows = outputs.get("rows") or []
        if columns:
            lines.append(
                f"   表格：{len(rows)} 行 × {len(columns)} 列，列名={','.join(str(col) for col in columns)}"
            )
            for row in rows[:max_rows]:
                cells = [str(cell)[:28] for cell in (row or [])]
                lines.append("   - " + " | ".join(cells))
            if len(rows) > max_rows:
                lines.append(f"   …（其余 {len(rows) - max_rows} 行已省略，完整内容在结果页）")
        if outputs.get("result_page"):
            lines.append(f"   结果页：{outputs['result_page']}")
        if step.get("error"):
            lines.append(f"   错误：{step['error']}")
    return "\n".join(lines)


def build_chat_prompt(
    context: dict[str, Any],
    user_message: str,
    history: list[dict[str, str]] | None = None,
    results: str = "",
) -> list[dict[str, str]]:
    compact = {
        "项目": context.get("project"),
        "靶点": context.get("targets"),
        "蛋白": context.get("proteins"),
        "已有产物统计": context.get("artifact_summary"),
        "最近任务": context.get("recent_tasks"),
        "可用工具": [item.get("slug") for item in (context.get("tools") or [])],
    }
    messages: list[dict[str, str]] = [
        {"role": "system", "content": CHAT_SYSTEM_PROMPT},
        {
            "role": "user",
            "content": "【项目上下文】\n" + json.dumps(compact, ensure_ascii=False)[:8000],
        },
    ]
    if results:
        messages.append(
            {
                "role": "user",
                "content": "【本会话已经跑出来的结果（可直接据此分析）】\n" + results[:8000],
            }
        )
    for item in (history or [])[-8:]:
        if item.get("role") in {"user", "assistant"} and item.get("content"):
            messages.append({"role": item["role"], "content": str(item["content"])[:2000]})
    messages.append({"role": "user", "content": user_message})
    return messages


def _catalog_index(context: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {item["slug"]: item for item in context.get("tools") or []}


def _clean_steps(raw_steps: Any, catalog: dict[str, dict[str, Any]], issues: list[str]) -> list[dict[str, Any]]:
    if not isinstance(raw_steps, list):
        return []
    steps: list[dict[str, Any]] = []
    for index, item in enumerate(raw_steps[:MAX_STEPS], start=1):
        if not isinstance(item, dict):
            continue
        slug = str(item.get("tool_slug") or "").strip()
        if slug not in catalog:
            if slug:
                issues.append(f"第 {index} 步的工具 {slug} 不在平台工具目录里，已忽略")
            continue
        meta = catalog.get(slug) or {}
        allowed = set(meta.get("params") or [])
        params = item.get("params") if isinstance(item.get("params"), dict) else {}
        filtered = {key: value for key, value in params.items() if key in allowed}
        if len(filtered) != len(params):
            issues.append(f"第 {index} 步有参数不在 {slug} 的 schema 内，已忽略")
        merged = {**DEFAULT_PARAMS.get(slug, {}), **filtered}
        steps.append(
            {
                "key": str(item.get("key") or f"step{index}")[:40],
                "tool_slug": slug,
                "tool_name": meta.get("name") or slug,
                "title": str(item.get("title") or meta.get("name") or slug)[:60],
                "detail": str(item.get("detail") or "")[:300],
                "params": merged,
            }
        )
    return steps


def normalize_plan(
    raw: dict[str, Any] | None, context: dict[str, Any], user_message: str = ""
) -> tuple[dict[str, Any], list[str]]:
    """校验模型输出；返回 ({mode, reply, intent, protein_id, steps}, issues)。"""
    issues: list[str] = []
    catalog = _catalog_index(context)
    proteins = context.get("proteins") or []

    if not isinstance(raw, dict):
        if looks_like_run(user_message):
            issues.append("模型未返回可解析的 JSON，已使用平台内置的四段式方案")
            fallback = default_plan(context)
            fallback["mode"] = "plan"
            fallback["reply"] = fallback.pop("narrative")
            return fallback, issues
        return {"mode": "chat", "reply": "我在，但这次没能生成回复，请再说一次。", "intent": "", "protein_id": None, "steps": []}, issues

    mode = "plan" if str(raw.get("mode") or "").strip().lower() == "plan" else "chat"
    reply = str(raw.get("reply") or raw.get("narrative") or "").strip()

    if mode == "chat":
        if not reply:
            reply = "我需要更具体一点的信息才能帮你安排计算：想做哪个靶点、哪一步？"
        return {"mode": "chat", "reply": reply[:4000], "intent": "", "protein_id": None, "steps": []}, issues

    steps = _clean_steps(raw.get("steps"), catalog, issues)
    if not steps:
        if looks_like_run(user_message):
            issues.append("模型没有给出可用步骤，已使用平台内置的四段式方案")
            fallback = default_plan(context)
            fallback["mode"] = "plan"
            fallback["reply"] = fallback.pop("narrative")
            return fallback, issues
        return {"mode": "chat", "reply": reply or "没能把这次请求转成可执行的工具链，请补充一下要算的对象。", "intent": "", "protein_id": None, "steps": []}, issues

    protein_id = raw.get("protein_id")
    if protein_id and protein_id not in {item["protein_id"] for item in proteins}:
        issues.append("模型选择的 protein_id 不在本项目内，已改用默认蛋白")
        protein_id = None
    if not protein_id and proteins:
        protein_id = proteins[0].get("protein_id")

    if not reply:
        reply = "我准备按下面的工具链执行，请确认后开始。"
    plan = {
        "mode": "plan",
        "reply": reply[:4000],
        "intent": str(raw.get("intent") or reply or "")[:300],
        "protein_id": protein_id,
        "steps": steps,
    }
    return plan, issues


def default_plan(context: dict[str, Any]) -> dict[str, Any]:
    catalog = _catalog_index(context)
    steps = []
    for index, stage in enumerate(STAGES, start=1):
        slug = DEFAULT_TOOL_BY_STAGE[stage["key"]]
        steps.append(
            {
                "key": f"step{index}",
                "tool_slug": slug,
                "tool_name": (catalog.get(slug) or {}).get("name") or slug,
                "title": stage["title"],
                "detail": stage["detail"],
                "params": dict(DEFAULT_PARAMS.get(slug, {})),
            }
        )
    return {
        "mode": "plan",
        "intent": "对项目靶点执行 结构预测 → 口袋预测 → 分子生成 → ADMET 四段式流程",
        "narrative": (
            "我按平台既有的四段式流水线准备方案：先用 Boltz-2 由靶点序列预测蛋白结构，"
            "再用 LVpocket 在结构上识别结合口袋，随后以口袋为条件用 LDDM 生成候选分子，"
            "最后对生成的分子批量预测 ADMET 性质。所有计算都会提交成平台上的真实任务。"
        ),
        "protein_id": (context.get("proteins") or [{}])[0].get("protein_id"),
        "steps": steps,
    }
