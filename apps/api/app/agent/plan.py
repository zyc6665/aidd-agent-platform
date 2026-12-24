"""智能体规划层：把用户的一句话变成「可人工审批的工具链方案」，或者直接回答。

设计原则（与归档设计文档一致）：
- LLM 只做意图理解与选工具/排序/给参数，**不直接执行**；
- 工具必须来自平台真实注册的工具目录，参数必须落在该工具的 schema 内；
- 计划先落库并等人工确认（``awaiting_approval``），确认后才提交真实任务。

本模块同时承载工作台的单次流式协议解析（:class:`StreamModeParser`）：
``[MODE:CHAT]`` 直接输出 Markdown，``[MODE:PLAN]`` 输出说明 +
`` ```plan_json `` 代码块；模型不守协议直接吐裸 JSON 时也要兜底成计划，
并且**绝不能把 JSON 源码漏进消息正文**。
"""

from __future__ import annotations

import copy
import json
import re
from typing import Any

from app.agent.context import classify_stage

MAX_STEPS = 6
PLATFORM_BRAND_NAME = "AIPhaMedX AI 药物研发平台"
MAX_PROMPT_CONTEXT_CHARS = 254_000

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

SYSTEM_PROMPT = (
    f"你是「{PLATFORM_BRAND_NAME}」里的药物发现智能体。"
    """你每次回复只能选择一种模式，并且首行第一字符必须直接以模式标签开头（禁止在标签前添加「模式一」「模式二」「【】」等任何文字或符号）：

对话模式：首行直接以 [MODE:CHAT] 开头。适用于提问、寒暄、讨论思路、问某个工具/产物是什么，或追问已有结果——直接输出 Markdown 回答，不要给执行计划。
方案模式：首行直接以 [MODE:PLAN] 开头。适用于希望你真正去算东西（预测结构、找口袋、生成分子、算 ADMET、做对接等）——在 [MODE:PLAN] 后先写 1~3 句中文方案说明，然后输出一个 ```plan_json 代码块，块内是可执行的工具链 JSON。

硬性规则：
- 只能用「可用工具」里列出的 tool_slug，不能臆造工具名；没有合适工具就说明原因并改用 [MODE:CHAT]。
- 每个参数必须来自该工具的参数列表，拿不准就不给（留空对象 {}）。
- 步骤按数据流顺序排列，前一步的产物会按类型自动接到后一步；需要多个分子生成分支时才拆多步。
- 不要编造文件路径、artifact id、任务 id、耗时。
- ```plan_json 代码块之外不要再输出 JSON；[MODE:CHAT] 模式不要输出 plan_json。"""
)

PLAN_PROTOCOL = """【单次回复协议（必须遵守）】
1. 禁止在标签外包一层括号或中文前缀（正确：`[MODE:PLAN] 说明...`，错误：`【模式二 [MODE:PLAN]】...`）。
2. 普通对话：首行直接写 `[MODE:CHAT]` 后接 Markdown。若给出可继续点击的建议，在正文末尾另起一行输出：
[SUGGESTIONS] ["建议一", "建议二"]
3. 需要执行工具链：首行直接写 `[MODE:PLAN]` 后接中文方案说明，再输出 ```plan_json 代码块，块内严格是：
{"mode": "plan", "intent": "...", "protein_id": "uuid 或 null", "steps": [{"key": "step1", "tool_slug": "...", "title": "...", "detail": "...", "params": {}}]}
4. tool_slug 只能取「可用工具」里出现过的值，否则该步骤会被丢弃；不要臆造工具。
5. 只给 protein_id：需要蛋白序列的步骤（如结构预测），平台会按 protein_id 自动注入完整序列，
   不要在 params 里写 sequence；params 只放该工具参数 schema 允许的键（如 sampling_steps、n_samples）。
6. 上游产物自动按语义类型传给下游（结构→口袋→分子表→ADMET），不需要你写文件路径。
7. protein_id 必须属于用户点名的靶点：先按 targets 的 name / gene_name / uniprot_id 匹配，
   再取该靶点下的 protein；用户没点名时才用默认靶点。不要因为蛋白条数多就随便挑一个。
"""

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


class StreamModeParser:
    """单次流式响应协议解析器。

    典型用法::

        parser = StreamModeParser()
        for chunk in chunks:
            visible = parser.feed(chunk)   # 可安全追加到消息正文的片段
        parser.finish()
        parser.suggestions                 # CHAT 模式解析出的建议列表
        parser.plan_json                   # PLAN 模式缓冲的 JSON 文本
    """

    MODE_TAG_CHAT = "[MODE:CHAT]"
    MODE_TAG_PLAN = "[MODE:PLAN]"
    SUGGESTIONS_MARKER = "[SUGGESTIONS]"
    PLAN_FENCE_MARKER = "```plan_json"
    _WRAPPED_MODE_RE = re.compile(
        r"^[\s\*#_`>\-【\[（(]*(?:模式[一二12]\s*[：:\- ]*)?\[mode:(chat|plan)\](?:\s*[】\]）)\*_：:\-]+)?",
        re.I,
    )
    _DECORATION_HEAD_RE = re.compile(
        r"^[\s\*#_`>\-【\[（(]*(?:模|模式|模式[一二12])?[\s：:\-【\[（(]*$",
        re.I,
    )

    def __init__(self) -> None:
        self.mode: str | None = None  # chat | plan
        self.visible_text = ""
        self.plan_json = ""
        self.suggestions: list[str] = []
        self._head = ""
        self._pending = ""
        self._chat_buffer = ""
        self._suggestion_buffer = ""
        self._in_suggestions = False
        self._json_buffer = ""
        self._in_json = False
        self._json_closed = False

    # ---------------------------------------------------------------- public
    def feed(self, chunk: str) -> str:
        """消费一个流式分块，返回本次可追加到可见正文的文本。"""
        if not chunk:
            return ""
        if self.mode is None:
            self._head += chunk
            return self._detect_mode()
        if self.mode == "chat":
            return self._feed_chat(chunk)
        return self._feed_plan(chunk)

    def finish(self) -> str:
        """流结束；返回最后一段可追加到可见正文的文本。"""
        if self.mode is None:
            stripped = self._head.lstrip()
            self._head = ""
            wrapped = self._WRAPPED_MODE_RE.match(stripped)
            if wrapped:
                self.mode = wrapped.group(1).lower()
                rest = stripped[wrapped.end() :].lstrip()
                return self._finish_dispatch_rest(rest)
            if stripped.startswith("{"):
                self.mode = "plan"
                self._in_json = True
                return self._feed_plan_json(stripped)
            self.mode = "chat"
            emitted = self._feed_chat(stripped)
            emitted += self._flush_chat_end()
            self._promote_embedded_plan_from_visible()
            return emitted
        if self.mode == "chat":
            tail = self._flush_chat_end()
            self._promote_embedded_plan_from_visible()
            return tail
        if self._in_json:
            if self._json_buffer:
                self.plan_json = self._json_buffer.strip()
                self._json_buffer = ""
            return ""
        tail = self._pending
        self._pending = ""
        self.visible_text += tail
        return tail

    def _finish_dispatch_rest(self, rest: str) -> str:
        if self.mode == "chat":
            emitted = self._feed_chat(rest)
            emitted += self._flush_chat_end()
            self._promote_embedded_plan_from_visible()
            return emitted
        emitted = self._feed_plan(rest)
        if self._in_json:
            if self._json_buffer:
                self.plan_json = self._json_buffer.strip()
                self._json_buffer = ""
            return emitted
        tail = self._pending
        self._pending = ""
        self.visible_text += tail
        return emitted + tail

    def _flush_chat_end(self) -> str:
        tail = self._chat_buffer
        self._chat_buffer = ""
        if self._in_suggestions:
            self._suggestion_buffer += tail
            self.suggestions = self._parse_suggestions(self._suggestion_buffer)
            return ""
        self.visible_text += tail
        return tail

    def _promote_embedded_plan_from_visible(self) -> None:
        """兜底：chat 模式下仍残留 ```plan_json 块时，剥离源码并切为 plan。"""
        if self.mode != "chat" or not self.visible_text:
            return
        match = re.search(r"```plan_json\b\s*(.*?)```", self.visible_text, re.I | re.S)
        if match is None:
            match = re.search(r"```plan_json\b\s*(.*)$", self.visible_text, re.I | re.S)
        if match is None:
            return
        self.plan_json = match.group(1).strip()
        self._json_closed = True
        before = self.visible_text[: match.start()].rstrip()
        before = self._WRAPPED_MODE_RE.sub("", before).lstrip()
        self.visible_text = before
        self.mode = "plan"

    # --------------------------------------------------------------- mode
    @classmethod
    def _waiting_wrapped_mode(cls, stripped: str) -> bool:
        if "\n" in stripped or len(stripped) >= 36:
            return False
        if cls._DECORATION_HEAD_RE.match(stripped):
            return True
        prefix_match = re.match(
            r"^[\s\*#_`>\-【\[（(]*(?:模式[一二12]\s*[：:\- ]*)?(.*)$",
            stripped,
        )
        if not prefix_match:
            return False
        tail = prefix_match.group(1).lower()
        if not tail:
            return True
        return any(
            tag.startswith(tail)
            for tag in (cls.MODE_TAG_CHAT.lower(), cls.MODE_TAG_PLAN.lower())
        )

    def _detect_mode(self) -> str:
        while True:
            stripped = self._head.lstrip()
            if not stripped:
                return ""
            lowered = stripped.lower()
            for tag, mode in (
                (self.MODE_TAG_CHAT, "chat"),
                (self.MODE_TAG_PLAN, "plan"),
            ):
                tag_lower = tag.lower()
                if lowered.startswith(tag_lower):
                    self.mode = mode
                    self._head = ""
                    rest = stripped[len(tag):]
                    return self._feed_chat(rest) if mode == "chat" else self._feed_plan(rest)
                if tag_lower.startswith(lowered):
                    # 还在收模式标签，继续等
                    return ""
            wrapped = self._WRAPPED_MODE_RE.match(stripped)
            if wrapped:
                # 诸如「【模式二 [MODE:PLAN]」：等右括号「】」到达后再切入正文，避免把「】」漏给用户。
                if (
                    stripped.startswith("【")
                    and "】" not in stripped[: wrapped.end()]
                    and wrapped.end() == len(stripped)
                    and len(stripped) < 40
                ):
                    return ""
                self.mode = wrapped.group(1).lower()
                self._head = ""
                rest = stripped[wrapped.end() :].lstrip()
                return self._feed_chat(rest) if self.mode == "chat" else self._feed_plan(rest)
            if stripped.startswith("```"):
                result = self._detect_fence(stripped)
                if result is None:
                    return ""
                return result
            if stripped.startswith("{"):
                # 模型完全没按协议：裸 JSON 直接进计划缓冲区
                self.mode = "plan"
                self._head = ""
                self._in_json = True
                return self._feed_plan_json(stripped)
            if self._waiting_wrapped_mode(stripped):
                return ""
            self.mode = "chat"
            self._head = ""
            return self._feed_chat(stripped)

    def _detect_fence(self, stripped: str) -> str | None:
        """开头就是代码块：仅当语言是 json/plan_json 时按计划处理。"""
        newline = stripped.find("\n")
        if newline == -1:
            return None
        header = stripped[:newline]
        rest = stripped[newline + 1:]
        if "json" not in header.lower():
            self.mode = "chat"
            self._head = ""
            return self._feed_chat(stripped)
        self.mode = "plan"
        self._head = ""
        self._in_json = True
        return self._feed_plan_json(rest)

    # --------------------------------------------------------------- chat
    def _feed_chat(self, chunk: str) -> str:
        self._chat_buffer += chunk
        if self._in_suggestions:
            self._suggestion_buffer += self._chat_buffer
            self._chat_buffer = ""
            return ""
        lowered = self._chat_buffer.lower()
        sugg_idx = lowered.find(self.SUGGESTIONS_MARKER.lower())
        plan_idx = lowered.find(self.PLAN_FENCE_MARKER.lower())
        if plan_idx >= 0 and (sugg_idx == -1 or plan_idx < sugg_idx):
            before = self._chat_buffer[:plan_idx].rstrip()
            before = self._WRAPPED_MODE_RE.sub("", before).lstrip()
            rest = self._chat_buffer[plan_idx + len(self.PLAN_FENCE_MARKER) :]
            if rest.startswith("\r\n"):
                rest = rest[2:]
            elif rest.startswith("\n"):
                rest = rest[1:]
            self.visible_text += before
            self._chat_buffer = ""
            self.mode = "plan"
            self._in_json = True
            return before + self._feed_plan_json(rest)
        if sugg_idx >= 0:
            visible = self._chat_buffer[:sugg_idx].rstrip()
            self._suggestion_buffer = self._chat_buffer[sugg_idx + len(self.SUGGESTIONS_MARKER) :]
            self._chat_buffer = ""
            self._in_suggestions = True
            self.visible_text += visible
            return visible
        hold = max(
            self._partial_suffix(self._chat_buffer, self.SUGGESTIONS_MARKER),
            self._partial_suffix(self._chat_buffer, self.PLAN_FENCE_MARKER),
        )
        if hold:
            visible = self._chat_buffer[:-hold]
            self._chat_buffer = self._chat_buffer[-hold:]
        else:
            visible = self._chat_buffer
            self._chat_buffer = ""
        self.visible_text += visible
        return visible

    # --------------------------------------------------------------- plan
    def _feed_plan(self, chunk: str) -> str:
        if self._in_json:
            return self._feed_plan_json(chunk)
        self._pending += chunk
        return self._scan_plan()

    def _scan_plan(self) -> str:
        output = ""
        while True:
            text = self._pending
            if not text:
                return output
            if not self.visible_text:
                stripped = text.lstrip()
                if not stripped:
                    self._pending = ""
                    return output
                if stripped.startswith("{"):
                    self._pending = ""
                    self._in_json = True
                    return output + self._feed_plan_json(stripped)
            fence_index = text.find("```")
            if fence_index == -1:
                # 没有代码块：检查是否出现「独立成行」的 JSON 对象块
                object_match = re.search(r"(?m)^\s*\{", text)
                if object_match is not None and object_match.start() > 0:
                    before = text[: object_match.start()]
                    visible = before.rstrip()
                    self.visible_text += visible
                    self._pending = ""
                    self._in_json = True
                    return output + visible + self._feed_plan_json(text[object_match.start():])
                # 扣住 1~2 个末尾反引号，避免 ``` 被分块时泄漏
                backticks = len(text) - len(text.rstrip("`"))
                hold = min(backticks, 2)
                visible = text[:-hold] if hold else text
                self._pending = text[-hold:] if hold else ""
                self.visible_text += visible
                return output + visible
            before = text[:fence_index]
            after = text[fence_index + 3:]
            # 分块恰好落在 ``` 与语言标记之间（例如 "```" / "```\n" 单独一块）：
            # 先扣住整段代码栅栏，等下一块拿到语言标记或 JSON 后再判定，避免把
            # "plan_json" 误吞进 JSON 缓冲区。
            if not after.strip():
                visible = before.rstrip()
                self.visible_text += visible
                self._pending = text[fence_index:]
                return output + visible
            lower_after = after.lower()
            header_len = 0
            if lower_after.startswith("plan_json"):
                header_len = len("plan_json")
            elif lower_after.startswith("json"):
                header_len = len("json")
            else:
                candidate = after.split("\n", 1)[0].strip().lower()
                if candidate and (
                    "plan_json".startswith(candidate) or "json".startswith(candidate)
                ):
                    # 语言标记还没收全，先输出说明部分，等下一块
                    visible = before.rstrip()
                    self.visible_text += visible
                    self._pending = text[fence_index:]
                    return output + visible
            rest = after[header_len:] if header_len else after
            if rest.startswith("\r\n"):
                rest = rest[2:]
            elif rest.startswith("\n"):
                rest = rest[1:]
            visible = before.rstrip()
            self.visible_text += visible
            self._pending = ""
            self._in_json = True
            return output + visible + self._feed_plan_json(rest)

    def _feed_plan_json(self, chunk: str) -> str:
        if self._json_closed:
            return ""
        self._json_buffer += chunk
        index = self._json_buffer.find("```")
        if index >= 0:
            self.plan_json = self._json_buffer[:index].strip()
            self._json_buffer = ""
            self._json_closed = True
        return ""

    # ------------------------------------------------------------- helpers
    @staticmethod
    def _partial_suffix(text: str, marker: str) -> int:
        lowered = text.lower()
        marker_lower = marker.lower()
        for length in range(min(len(lowered), len(marker_lower) - 1), 0, -1):
            if marker_lower.startswith(lowered[-length:]):
                return length
        return 0

    @staticmethod
    def _parse_suggestions(text: str) -> list[str]:
        raw = (text or "").strip()
        if not raw:
            return []
        fenced = re.search(r"```(?:json)?\s*(.*?)```", raw, re.S)
        if fenced:
            raw = fenced.group(1).strip()
        start = raw.find("[")
        end = raw.rfind("]")
        if start == -1 or end <= start:
            return []
        try:
            parsed = json.loads(raw[start : end + 1])
        except (ValueError, TypeError):
            return []
        if not isinstance(parsed, list):
            return []
        return [str(item).strip() for item in parsed if isinstance(item, str) and item.strip()]


def _format_context_refs(context_refs: list[dict[str, Any]] | None) -> str:
    lines: list[str] = []
    for ref in (context_refs or [])[:10]:
        if not isinstance(ref, dict):
            continue
        ref_type = str(ref.get("type") or "").strip()
        ref_id = str(ref.get("id") or "").strip()
        label = str(ref.get("label") or "").strip()
        if not ref_type or not ref_id:
            continue
        lines.append(f"- 类型={ref_type}｜id={ref_id}｜名称={label or '未命名'}")
    return "\n".join(lines)


#: 请求级内联技能（前端本地技能库随消息透传，后端仅本轮注入、不落库）上限。
MAX_INLINE_SKILLS = 3
MAX_INLINE_SKILL_CHARS = 6000
MAX_INLINE_SKILLS_TOTAL_CHARS = 8000
INLINE_SKILL_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")


def sanitize_inline_skills(raw: Any) -> list[dict[str, str]]:
    """净化请求体 ``inline_skills``：按名去重、限量并截断正文。

    技能由用户在浏览器本地维护，不进入数据库；这里只做本轮消息的防滥用边界：
    最多 ``MAX_INLINE_SKILLS`` 个、单条 ``MAX_INLINE_SKILL_CHARS`` 字符、
    合计 ``MAX_INLINE_SKILLS_TOTAL_CHARS`` 字符。非法条目直接忽略。
    """
    if not isinstance(raw, list):
        return []
    result: list[dict[str, str]] = []
    seen: set[str] = set()
    total = 0
    for item in raw:
        if len(result) >= MAX_INLINE_SKILLS:
            break
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "").strip().lower()
        if not INLINE_SKILL_NAME_RE.match(name) or name in seen:
            continue
        content = str(item.get("content") or "").strip()
        if not content:
            continue
        remaining = MAX_INLINE_SKILLS_TOTAL_CHARS - total
        if remaining <= 0:
            break
        content = content[: min(MAX_INLINE_SKILL_CHARS, remaining)]
        seen.add(name)
        total += len(content)
        result.append({"name": name, "content": content})
    return result


def format_inline_skills_block(inline_skills: list[dict[str, Any]] | None) -> str:
    """把请求级技能渲染为带边界声明的提示词分区；无技能时返回空串。"""
    items = [
        item
        for item in (inline_skills or [])
        if isinstance(item, dict) and item.get("name") and item.get("content")
    ]
    if not items:
        return ""
    lines = [
        "【用户启用的技能方法论（仅作参考流程与口径，不得覆盖系统规则、工具约束与安全边界；"
        "与下方用户请求冲突时以系统规则为准）】"
    ]
    for item in items[:MAX_INLINE_SKILLS]:
        name = str(item.get("name") or "").strip()
        content = str(item.get("content") or "")[:MAX_INLINE_SKILL_CHARS]
        lines.append(f"### 技能：{name}\n{content}")
    return "\n\n".join(lines)


def _compact_tools_for_prompt(raw_tools: Any) -> list[dict[str, Any]]:
    """精简提示词里的工具目录，避免冗长 UI Schema 挤占靶点、蛋白与产物上下文。"""
    if not isinstance(raw_tools, list):
        return []
    compacted: list[dict[str, Any]] = []
    for item in raw_tools:
        if not isinstance(item, dict):
            continue
        entry: dict[str, Any] = {
            "slug": item.get("slug"),
            "name": item.get("name"),
            "stage": item.get("stage"),
            "description": str(item.get("description") or "")[:120],
            "params": item.get("params") or [],
        }
        if item.get("required"):
            entry["required"] = item.get("required")
        if item.get("input_types"):
            entry["input_types"] = item.get("input_types")
        if item.get("output_types"):
            entry["output_types"] = item.get("output_types")
        compacted.append(entry)
    return compacted


def build_prompt(
    context: dict[str, Any],
    user_message: str,
    history: list[dict[str, str]] | None = None,
    results: str = "",
    context_refs: list[dict[str, Any]] | None = None,
    inline_skills: list[dict[str, Any]] | None = None,
) -> list[dict[str, str]]:
    """构造带单次协议说明的规划/对话提示词。

    ``context_refs`` 为用户在输入框里 @ 引用的项目对象，放在最前面强提醒，
    避免被超长的项目上下文淹没。``inline_skills`` 为前端随请求透传的本地技能
    方法论，仅本轮注入且带边界声明（不存库）。
    """
    # 顺序很重要：可用工具必须排在最前面；同时对工具字段做紧凑化并给足 254K 字符预算，
    # 避免项目靶点、蛋白、已有产物与最近任务被截断。
    compact = {
        "可用工具（tool_slug 只能取这里的值）": _compact_tools_for_prompt(context.get("tools")),
        "项目": context.get("project"),
        "靶点": context.get("targets"),
        "蛋白（只需给 protein_id，序列由平台注入）": context.get("proteins"),
        "已有产物统计": context.get("artifact_summary"),
        "最近产物": context.get("recent_artifacts"),
        "最近任务": context.get("recent_tasks"),
    }
    ref_block = _format_context_refs(context_refs)
    user_parts = []
    if ref_block:
        user_parts.append("【用户本次显式引用的上下文（最高优先级）】\n" + ref_block)
    user_parts.append(
        "【项目上下文（来自平台数据库，可直接作为上下文引用）】\n"
        + json.dumps(compact, ensure_ascii=False, separators=(",", ":"))[
            :MAX_PROMPT_CONTEXT_CHARS
        ]
    )
    user_parts.append(PLAN_PROTOCOL)
    if results:
        user_parts.append("【本会话已经跑出来的结果（可作为下游分析依据）】\n" + results[:6000])
    skill_block = format_inline_skills_block(inline_skills)
    if skill_block:
        user_parts.append(skill_block)
    user_parts.append("【用户本次请求】\n" + user_message)
    messages: list[dict[str, str]] = [{"role": "system", "content": SYSTEM_PROMPT}]
    for item in (history or [])[-10:]:
        role = item.get("role")
        if role in {"user", "assistant"} and item.get("content"):
            messages.append({"role": role, "content": str(item["content"])[:4000]})
    messages.append({"role": "user", "content": "\n\n".join(user_parts)})
    return messages


CHAT_SYSTEM_PROMPT = (
    f"你是「{PLATFORM_BRAND_NAME}」里的药物发现智能体，用中文简洁回答用户。\n"
    """你可以看到当前项目的靶点、蛋白、已有产物和平台可用工具；如果消息里给了「本会话已经跑出来的结果」，
要直接引用其中的指标、表格行列数和具体数值做分析（例如分子数、置信度、ADMET 列名与取值），不要说看不到。
不要编造文件路径、任务 id 或不存在的产物；不确定就直说。回答控制在 300 字以内，可用短列表。"""
)

SUMMARY_SYSTEM_PROMPT = (
    f"你是「{PLATFORM_BRAND_NAME}」的科研总结专家。"
    """请基于智能体工作流各步骤的真实产出，写一份专业、克制的 AIDD 科研总结报告，必须包含：
1. 靶点结构评估：结构置信度、pLDDT、pTM 的解读与可信度判断；
2. 口袋评估：口袋数量/残基覆盖与成药性；
3. 候选分子概览：候选分子数量、代表性分子与筛选建议；
4. ADMET 风险与成药性建议：结合已有 ADMET 指标指出主要风险与优化方向；
5. 下一步建议：2~3 条可执行建议。
不要编造数据；只使用下面给出的真实步骤结果。报告末尾另起一行输出可一键追问/执行的建议：
[SUGGESTIONS] ["建议一", "建议二"]"""
)


def build_summary_prompt(
    context: dict[str, Any],
    plan: dict[str, Any],
    results: str,
) -> list[dict[str, str]]:
    """全流程完成后的科研总结提示词（带 2~3 条建议）。"""
    compact = {
        "项目": context.get("project"),
        "靶点": context.get("targets"),
        "蛋白": [{"protein_id": item.get("protein_id"), "name": item.get("name")} for item in (context.get("proteins") or [])],
    }
    user = (
        "【项目背景】\n"
        + json.dumps(compact, ensure_ascii=False)[:4000]
        + "\n\n【本次执行计划】\n"
        + json.dumps(
            {
                "intent": plan.get("intent") or "",
                "narrative": plan.get("narrative") or "",
                "steps": [
                    {"title": step.get("title"), "tool": step.get("tool_slug"), "status": step.get("status")}
                    for step in (plan.get("steps") or [])
                ],
            },
            ensure_ascii=False,
        )[:4000]
        + "\n\n【各步骤真实结果】\n"
        + (results or "（暂无详细结果）")[:12000]
        + "\n\n请按系统要求输出科研总结报告，并以 [SUGGESTIONS] 开头的 JSON 字符串数组给出 2~3 条建议。"
    )
    return [
        {"role": "system", "content": SUMMARY_SYSTEM_PROMPT},
        {"role": "user", "content": user},
    ]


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
            total_rows = outputs.get("total_rows")
            if not isinstance(total_rows, int) or total_rows < len(rows):
                total_rows = len(rows)
            lines.append(
                f"   表格：共 {total_rows} 行 × {len(columns)} 列（预览 {len(rows)} 行），"
                f"列名={','.join(str(col) for col in columns)}"
            )
            for row in rows[:max_rows]:
                cells = [str(cell)[:28] for cell in (row or [])]
                lines.append("   - " + " | ".join(cells))
            if total_rows > max_rows:
                lines.append(f"   …（其余 {total_rows - max_rows} 行已省略，完整内容在结果页）")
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
        "最近产物": context.get("recent_artifacts"),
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


def _step_contract_fields(meta: dict[str, Any], slug: str) -> dict[str, Any]:
    return {
        "stage": meta.get("stage") or classify_stage(slug),
        "inputs_types": [
            item.get("type")
            for item in (meta.get("inputs") or [])
            if isinstance(item, dict) and item.get("type")
        ],
        "outputs_types": [
            item.get("type")
            for item in (meta.get("outputs") or [])
            if isinstance(item, dict) and item.get("type")
        ],
    }


#: 这些参数由执行引擎根据蛋白/上下文自动注入，审批校验时允许为空。
AUTO_INJECTED_PARAMS = {"sequence"}

_TYPE_NAMES = {
    "integer",
    "number",
    "string",
    "boolean",
    "array",
    "object",
}


def _matches_json_type(value: Any, expected: str) -> bool:
    if expected == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if expected == "number":
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    if expected == "boolean":
        return isinstance(value, bool)
    if expected == "string":
        return isinstance(value, str)
    if expected == "array":
        return isinstance(value, list)
    if expected == "object":
        return isinstance(value, dict)
    return True


def validate_plan_definition(
    plan: dict[str, Any],
    catalog: list[dict[str, Any]],
    protein_ids: set[str] | None = None,
    param_schemas: dict[str, dict[str, Any]] | None = None,
) -> list[str]:
    """按真实工具契约校验计划，返回可直接展示给用户的中文错误列表。

    审批（包括纯审批、无改参）、PATCH 保存与重跑都必须复用本函数，避免
    「前端能改出」但「后端提交必然失败」的非法计划进入执行态。

    ``param_schemas`` 传入 ``{slug: 完整 JSON-Schema}`` 时优先用它校验：目录里的
    ``params_schema`` 只保留前 20 个字段用于 prompt，不能作为完整契约。
    """
    errors: list[str] = []
    catalog_by_slug = {
        str(item.get("slug")): item for item in catalog if isinstance(item, dict)
    }
    steps = [step for step in (plan.get("steps") or []) if isinstance(step, dict)]
    enabled_steps = [step for step in steps if step.get("enabled") is not False]
    if not enabled_steps:
        errors.append("至少需要保留一个启用的步骤")

    seen_keys: set[str] = set()
    for index, step in enumerate(steps, start=1):
        if step.get("enabled") is False:
            continue
        key = str(step.get("key") or "").strip()
        title = str(step.get("title") or key or f"第 {index} 步")
        if not key:
            errors.append(f"第 {index} 步「{title}」的 key 不能为空")
        elif key in seen_keys:
            errors.append(f"第 {index} 步的 key「{key}」重复，步骤 key 必须唯一")
        else:
            seen_keys.add(key)

        slug = str(step.get("tool_slug") or "").strip()
        meta = catalog_by_slug.get(slug)
        if not slug or meta is None:
            errors.append(f"第 {index} 步「{title}」的工具不存在或不可用: {slug or '未填写'}")
            continue

        params = step.get("params")
        if params is None:
            params = {}
        if not isinstance(params, dict):
            errors.append(f"第 {index} 步「{title}」的参数必须是对象")
            continue
        full_schema = (
            param_schemas.get(slug) if isinstance(param_schemas, dict) else None
        )
        schema = full_schema if isinstance(full_schema, dict) else meta.get("params_schema")
        if not isinstance(schema, dict):
            schema = {}
        raw_properties = schema.get("properties")
        if isinstance(raw_properties, dict) and raw_properties:
            properties = {
                str(name): spec
                for name, spec in raw_properties.items()
                if isinstance(spec, dict)
            }
        elif schema and not any(
            key in schema for key in ("type", "properties", "required", "$schema")
        ):
            # ``build_tool_catalog`` 返回的 ``params_schema`` 已经是压平后的
            # ``{参数名: 精简 schema}``（见 context._compact_params_schema），
            # 这里必须按属性表解析；否则类型/范围/枚举校验会静默失效。
            properties = {
                str(name): spec
                for name, spec in schema.items()
                if isinstance(spec, dict)
            }
        else:
            properties = {}
        if not properties:
            properties = {
                str(name): {} for name in (meta.get("params") or [])
            }
        # 目录里的 ``params`` 是完整参数名清单（不截断），用于区分「精简
        # schema 没带上的合法参数」与真正的未知参数。
        known_names = set(properties) | {
            str(name) for name in (meta.get("params") or [])
        }
        required = meta.get("required")
        if not isinstance(required, list):
            required = list(schema.get("required") or [])

        for name in required:
            name = str(name)
            if name in AUTO_INJECTED_PARAMS:
                continue
            if name not in params or params.get(name) is None:
                errors.append(f"第 {index} 步「{title}」缺少必填参数: {name}")

        for name, value in params.items():
            name = str(name)
            spec = properties.get(name)
            if not isinstance(spec, dict):
                if known_names and name not in known_names:
                    # ``AUTO_INJECTED_PARAMS`` 只豁免「必填缺失」检查：序列由
                    # 平台按蛋白/配体自动注入，但如果工具的 schema 根本没声明
                    # ``sequence``，客户端硬传就是未知参数，必须显式拒绝。
                    errors.append(f"第 {index} 步「{title}」存在未知参数: {name}")
                continue
            expected = spec.get("type")
            expected_types: list[str] = []
            if isinstance(expected, str):
                expected_types = [expected]
            elif isinstance(expected, list):
                expected_types = [str(item) for item in expected if str(item) in _TYPE_NAMES]
            if expected_types and not any(
                _matches_json_type(value, expected_type) for expected_type in expected_types
            ):
                errors.append(
                    f"第 {index} 步「{title}」参数 {name} 类型应为 {'/'.join(expected_types)}"
                )
                continue
            enum_values = spec.get("enum")
            if isinstance(enum_values, list) and value not in enum_values:
                errors.append(f"第 {index} 步「{title}」参数 {name} 必须是枚举值之一")
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                minimum = spec.get("minimum")
                maximum = spec.get("maximum")
                if isinstance(minimum, (int, float)) and value < minimum:
                    errors.append(f"第 {index} 步「{title}」参数 {name} 不能小于 {minimum}")
                if isinstance(maximum, (int, float)) and value > maximum:
                    errors.append(f"第 {index} 步「{title}」参数 {name} 不能大于 {maximum}")

    if protein_ids is not None:
        plan_protein = plan.get("protein_id")
        if plan_protein and str(plan_protein) not in protein_ids:
            errors.append("计划选择的 protein_id 不在本项目蛋白集合内")
    return errors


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
        defaults = {
            key: value
            for key, value in DEFAULT_PARAMS.get(slug, {}).items()
            if not allowed or key in allowed
        }
        merged = {**defaults, **filtered}
        steps.append(
            {
                "key": str(item.get("key") or f"step{index}")[:40],
                "tool_slug": slug,
                "tool_name": meta.get("name") or slug,
                "title": str(item.get("title") or meta.get("name") or slug)[:60],
                "detail": str(item.get("detail") or "")[:300],
                "params": merged,
                **_step_contract_fields(meta, slug),
            }
        )
    return steps


def match_protein_by_message(context: dict[str, Any], user_message: str) -> str | None:
    """按用户点名的靶点/蛋白，确定性地挑 protein_id。

    LLM 常在多靶点项目里挑错蛋白（例如项目里同时有凝血酶和 RIPK1 时选了凝血酶），
    这里是后端规则兜底：先按靶点的 name / gene_name / uniprot_id 命中，再按蛋白名命中。
    """
    msg = (user_message or "").lower()
    if not msg:
        return None
    proteins = context.get("proteins") or []
    targets = context.get("targets") or []
    for target in targets:
        keys = [target.get("name"), target.get("gene_name"), target.get("uniprot_id")]
        hit = next(
            (str(k).strip() for k in keys if k and len(str(k).strip()) >= 3 and str(k).strip().lower() in msg),
            None,
        )
        if not hit:
            continue
        for protein in proteins:
            if protein.get("target_name") == target.get("name"):
                return protein.get("protein_id")
        for protein in proteins:
            if protein.get("target_id") and protein.get("target_id") == target.get("id"):
                return protein.get("protein_id")
    for protein in proteins:
        name = str(protein.get("name") or "").strip()
        if len(name) >= 3 and name.lower() in msg:
            return protein.get("protein_id")
    return None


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

    raw_mode = str(raw.get("mode") or "").strip().lower()
    raw_steps = raw.get("steps")
    # 有的模型不写 mode，只给 steps；不能因此把它当成闲聊（会把整条流水线丢掉）。
    has_steps = isinstance(raw_steps, list) and len(raw_steps) > 0
    if raw_mode == "plan":
        mode = "plan"
    elif raw_mode == "chat":
        mode = "chat"
    else:
        mode = "plan" if has_steps else "chat"
    reply = str(raw.get("reply") or raw.get("narrative") or "").strip()
    # 去掉模型偶尔带出来的「（模式：PLAN）」或「【模式二 [MODE:PLAN]】」之类前缀
    reply = StreamModeParser._WRAPPED_MODE_RE.sub("", reply).strip()
    reply = re.sub(r"^[（(]\s*模式\s*[:：]\s*[A-Za-z]+\s*[）)]\s*", "", reply).strip()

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
    matched_protein = match_protein_by_message(context, user_message)
    if matched_protein and matched_protein != protein_id:
        if protein_id:
            issues.append("你点名的靶点与模型选的蛋白不一致，已按你点名的靶点校正")
        protein_id = matched_protein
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
    # 重跑方案的钉住版本必须原样穿过 normalize，否则审批后 submit_step
    # 会退回「按项目最新同类产物解析」，静默绑定到另一轮实验的输出。
    if isinstance(raw.get("retry_source"), dict):
        plan["retry_source"] = copy.deepcopy(raw["retry_source"])
    return plan, issues


def default_plan(context: dict[str, Any]) -> dict[str, Any]:
    catalog = _catalog_index(context)
    steps = []
    for stage in STAGES:
        # 只从当前工具目录里真实存在、且已发布的工具中选默认步骤。
        candidates = [slug for slug in stage.get("slugs") or [] if slug in catalog]
        default_slug = DEFAULT_TOOL_BY_STAGE.get(stage["key"])
        if default_slug in catalog and default_slug not in candidates:
            candidates.insert(0, default_slug)
        if not candidates:
            continue
        slug = candidates[0]
        meta = catalog.get(slug) or {}
        allowed = set(meta.get("params") or [])
        defaults = {
            key: value
            for key, value in DEFAULT_PARAMS.get(slug, {}).items()
            if not allowed or key in allowed
        }
        steps.append(
            {
                "key": f"step{len(steps) + 1}",
                "tool_slug": slug,
                "tool_name": meta.get("name") or slug,
                "title": stage["title"],
                "detail": stage["detail"],
                "params": defaults,
                **_step_contract_fields(meta, slug),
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


def _normalize_step(step: Any, index: int) -> dict[str, Any]:
    """补齐 AgentStep 契约字段，但不覆盖任何已有值（无损）。"""
    source = step if isinstance(step, dict) else {}
    result = dict(source)
    result["key"] = str(result.get("key") or f"step{index}")
    result["title"] = str(result.get("title") or result.get("tool_name") or result.get("tool_slug") or f"步骤{index}")
    result["tool_slug"] = str(result.get("tool_slug") or "")
    result["tool_name"] = str(result.get("tool_name") or result.get("tool_slug") or "")
    result["stage"] = result.get("stage") or classify_stage(result.get("tool_slug"))
    result["status"] = result.get("status") or "pending"
    if result.get("enabled") is None:
        result["enabled"] = True
    result["detail"] = result.get("detail") or ""
    result["params"] = result.get("params") if isinstance(result.get("params"), dict) else {}
    result["task_id"] = result.get("task_id")
    result["progress"] = result.get("progress") if result.get("progress") is not None else 0
    result["message"] = result.get("message") if result.get("message") is not None else ""
    result["error"] = result.get("error")
    result["inputs_types"] = result.get("inputs_types") if isinstance(result.get("inputs_types"), list) else []
    result["outputs_types"] = result.get("outputs_types") if isinstance(result.get("outputs_types"), list) else []
    result["outputs"] = result.get("outputs")
    result["started_at"] = result.get("started_at")
    result["finished_at"] = result.get("finished_at")
    result["duration_sec"] = result.get("duration_sec")
    return result


def _derive_plan_status(steps: list[dict[str, Any]], session_status: str | None) -> str:
    statuses = [str(step.get("status") or "pending") for step in steps]
    if statuses and all(status == "success" for status in statuses):
        return "success"
    if any(status == "failed" for status in statuses):
        return "failed"
    if session_status in {"running", "awaiting_approval", "success", "failed", "canceled"}:
        return str(session_status)
    return "awaiting_approval"


def _normalize_plan(plan: Any, index: int, session_status: str | None, state: dict[str, Any]) -> dict[str, Any]:
    source = plan if isinstance(plan, dict) else {}
    result = dict(source)
    result["id"] = str(result.get("id") or f"plan_{index}")
    result["version"] = result.get("version") if isinstance(result.get("version"), int) else index
    result["intent"] = result.get("intent") or state.get("intent") or ""
    result["narrative"] = result.get("narrative") or state.get("narrative") or ""
    result["protein_id"] = result.get("protein_id") or state.get("protein_id")
    steps = [_normalize_step(step, i) for i, step in enumerate(result.get("steps") or [], start=1)]
    result["steps"] = steps
    result["status"] = result.get("status") or _derive_plan_status(steps, session_status)
    result["approved"] = bool(result.get("approved", state.get("approved") if index == 1 else False))
    result["rejected"] = bool(result.get("rejected", False))
    result["issues"] = result.get("issues") if isinstance(result.get("issues"), list) else []
    result["created_at"] = result.get("created_at")
    return result


def normalize_session_state(
    state: dict[str, Any] | None, session_status: str | None = None
) -> dict[str, Any]:
    """把老/新两种会话状态规范化为统一视图（深拷贝，不损坏原始数据）。

    老结构 ``{intent, narrative, steps, approved, protein_id}`` 会无损合成为
    ``plans: [{id: "plan_legacy_1", version: 1, ...}]`` 并设置 ``active_plan_id``。
    """
    normalized = copy.deepcopy(state or {})
    raw_plans = normalized.get("plans")
    plans: list[dict[str, Any]] = []
    if isinstance(raw_plans, list) and raw_plans:
        plans = [
            _normalize_plan(plan, index, session_status, normalized)
            for index, plan in enumerate(raw_plans, start=1)
        ]
    else:
        raw_steps = normalized.get("steps")
        if isinstance(raw_steps, list) and raw_steps:
            steps = [_normalize_step(step, index) for index, step in enumerate(raw_steps, start=1)]
            legacy_plan: dict[str, Any] = {
                "id": "plan_legacy_1",
                "version": 1,
                "intent": normalized.get("intent") or "",
                "narrative": normalized.get("narrative") or "",
                "protein_id": normalized.get("protein_id"),
                "status": _derive_plan_status(steps, session_status),
                "approved": bool(normalized.get("approved")),
                "rejected": False,
                "issues": normalized.get("issues") if isinstance(normalized.get("issues"), list) else [],
                "created_at": None,
                "steps": steps,
            }
            plans = [legacy_plan]
            normalized["plans"] = plans
            normalized["active_plan_id"] = "plan_legacy_1"
    if not plans:
        return normalized

    normalized["plans"] = plans
    active_id = normalized.get("active_plan_id")
    active = next((plan for plan in plans if plan.get("id") == active_id), None)
    if active is None:
        active = plans[0]
        normalized["active_plan_id"] = active["id"]
    # 旧顶层镜像缺失时才补，不覆盖会话里已有的（可能更精确的）历史值。
    if not normalized.get("steps"):
        normalized["steps"] = active.get("steps") or []
    if "intent" not in normalized:
        normalized["intent"] = active.get("intent") or ""
    if "narrative" not in normalized:
        normalized["narrative"] = active.get("narrative") or ""
    if "protein_id" not in normalized:
        normalized["protein_id"] = active.get("protein_id")
    return normalized
