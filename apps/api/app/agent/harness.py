"""多轮原生工具调用 Agent Harness（流式推理 + 工具执行 + 方案暂存）。

单轮对话中允许模型在 ``MAX_ROUNDS`` / ``MAX_TOOL_CALLS`` 预算内连续自主检索
会话步骤、任务日志、集群算力、项目产物与数据表内容，再给出真实有据的回答，
或者通过 ``propose_plan`` / ``propose_step_retry`` 暂存待人工审批方案。
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime, timezone
import json
import re
import time
from typing import Any

from app.agent import audit as audit_mod, llm, mcp as mcp_mod, plan as plan_mod, skills as skills_mod, tools as tools_mod

MAX_ROUNDS = 6
MAX_TOOL_CALLS = 12
_PROGRESS_INTERVAL_SEC = 0.25
_PROGRESS_CHAR_DELTA = 80
_SUGGESTIONS_LINE_RE = re.compile(r"(?:^|\n)\s*\[SUGGESTIONS\]\s*(\[.*\])\s*$", re.S)
_LEADING_MODE_TAG_RE = re.compile(r"^\s*(?:\[MODE:(?:CHAT|PLAN)\]|【[^】]*\[MODE:(?:CHAT|PLAN)\][^】]*】)\s*")

HARNESS_SYSTEM_PROMPT = f"""你是「{plan_mod.PLATFORM_BRAND_NAME}」的药物发现研究与执行调度智能体。
你可以调用只读诊断工具检索平台数据库、K8s 算力状态与产物数据表，也可以调用方案提议工具生成待人工审批的工作流。

工作准则：
1. 事实严谨：严禁凭空猜测任务报错原因、日志行、表格列名、分子数量、任务 ID、文件路径或 GPU 负载。
   当用户询问任务为什么失败、查看日志、检查生成分子/ADMET 产物表列名或数值、查询当前步骤进度或集群状态时，
   必须先调用对应工具（如 get_session_steps / get_task_detail / get_task_logs / list_project_artifacts / inspect_artifact_table / query_molecule_table / get_compute_overview）拿回真实证据，再作回答。
   对于百/千级分子表筛选、排序（Top-K）或理化/ADMET 数值统计（均值/极值/分布），优先调用 query_molecule_table，避免仅靠前几行样本下结论。
   跨环节（生成→对接→合成→报告）引用同一分子时，一律以 query_molecule_table 返回的 canonical_smiles 为准，
   并留意返回中的 coordinate_check（非法 SMILES 与 canonical 折叠重复）——同分子多身份时先指出再下结论。
   需要复盘执行依据或核对审批记录时调用 get_run_manifest（含审计哈希链完整性校验）。
2. 方案生成与重跑：
   - 当用户希望新建计算流程（结构预测 → 口袋预测 → 分子生成 → 亲和力/对接 → ADMET 等）时，如不确定工具参数默认值、枚举值或数值范围，可先调用 get_tool_schema 核对参数规范，再调用 propose_plan。
   - 若用户要求修复失败步骤或基于已有方案改参重跑，先查清失败原因，再调用 propose_step_retry。
   - propose_plan / propose_step_retry 只会把方案暂存为「待审批」，不会直接提交计算任务；若返回 validation_errors，请根据报错修正 tool_slug 或 params 后重试调用。
   - 方案暂存成功后，用 1~3 句简洁中文向用户概括方案要点与参数即可，不要在正文里贴原始 JSON 或 plan_json 代码块。
3. 普通问答与结果解读：
   - 用清晰简洁的中文 Markdown 回答，直接引用工具返回的真实指标、列名与数值。
   - 若适合提供后续点击建议，可在回复最后另起一行附加：
     [SUGGESTIONS] ["建议一", "建议二"]"""


@dataclass
class HarnessResult:
    """单轮多步骤 tool-calling 调度结果。"""

    kind: str
    content: str
    reasoning: str
    tool_calls: list[dict[str, Any]] = field(default_factory=list)
    plan_data: dict[str, Any] | None = None
    issues: list[str] = field(default_factory=list)
    suggestions: list[str] = field(default_factory=list)
    unsupported_tools: bool = False
    stopped: bool = False


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _parse_args_preview(raw_args: Any) -> dict[str, Any]:
    if isinstance(raw_args, dict):
        parsed = tools_mod.sanitize_json_value(raw_args)
        return parsed if isinstance(parsed, dict) else {}
    if isinstance(raw_args, str) and raw_args.strip():
        try:
            parsed = json.loads(
                raw_args, parse_constant=tools_mod._reject_non_finite
            )
            if isinstance(parsed, dict):
                return parsed
        except (ValueError, TypeError):
            return {"raw": raw_args[:300]}
    return {}


def _extract_suggestions(text: str) -> tuple[str, list[str]]:
    if not text:
        return "", []
    cleaned = _LEADING_MODE_TAG_RE.sub("", text, count=1)
    match = _SUGGESTIONS_LINE_RE.search(cleaned)
    if not match:
        return cleaned.strip(), []
    suggestions: list[str] = []
    try:
        parsed = json.loads(match.group(1))
        if isinstance(parsed, list):
            suggestions = [
                str(item).strip()[:80]
                for item in parsed
                if isinstance(item, str) and item.strip()
            ][:4]
    except (ValueError, TypeError):
        suggestions = []
    body = cleaned[: match.start()].strip()
    return body, suggestions


_PREVIEW_HOLDBACK_MARKERS = ("\n[SUGGESTIONS]", "```plan_json", "[SUGGESTIONS]")
_PLAN_FENCE_RE = re.compile(r"```plan_json.*?(?:```|$)", re.S)


def _clean_streaming_preview(text: str) -> str:
    """流式预览时剥离意外前缀与尾部建议/方案标记，保持单调非递减展示。

    增量快照可能恰好停在标记中间（如 ``"\\n[SUGG"``、``"```pl"``），此时必须
    连这段不完整前缀一起扣住；否则预览会先显示半截标记、下一帧又消失，出现
    回退闪烁。
    """
    cleaned = _LEADING_MODE_TAG_RE.sub("", text)
    cut = len(cleaned)
    for marker in _PREVIEW_HOLDBACK_MARKERS:
        idx = cleaned.find(marker)
        if idx != -1:
            cut = min(cut, idx)
    head = cleaned[:cut]
    # 必须扣住「最长的匹配前缀」，并反复检查到稳定：连续前缀（如 ``` 的每个
    # 反引号）如果只按首个命中剥一个字符，下一帧会剥掉更长的前缀；而先剥
    # ``` 再露出行尾换行时，也要回头再按 ``\n[SUGGESTIONS]`` 扣住，否则预览
    # 会先显示换行、随后又消失，出现回退闪烁。
    changed = True
    while changed:
        changed = False
        for marker in _PREVIEW_HOLDBACK_MARKERS:
            hold = 0
            for prefix_len in range(1, len(marker)):
                if head.endswith(marker[:prefix_len]):
                    hold = max(hold, prefix_len)
            if hold:
                head = head[: len(head) - hold]
                changed = True
    stripped = head.lstrip()
    if stripped.startswith("[SUGGESTIONS]"):
        return ""
    if stripped and "[SUGGESTIONS]".startswith(stripped):
        # 回复恰好从建议标记开头流式输出：未补全前也不能先显示半截。
        return ""
    return head


def _strip_plan_json_blocks(text: str) -> str:
    """移除 plan_json 代码块，避免兜底回复把原始 JSON 泄漏到正文。"""
    return _PLAN_FENCE_RE.sub("", text)


def build_harness_messages(
    context: dict[str, Any],
    user_message: str,
    history: list[dict[str, str]] | None = None,
    results: str = "",
    context_refs: list[dict[str, Any]] | None = None,
    inline_skills: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """构造面向原生 Tool-Calling 的多轮对话初始消息数组。"""
    compact = {
        "可用工具（propose_plan 只能选这些 tool_slug）": plan_mod._compact_tools_for_prompt(
            context.get("tools")
        ),
        "项目": context.get("project"),
        "靶点": context.get("targets"),
        "蛋白（只需给 protein_id，序列由平台自动注入）": context.get("proteins"),
        "已有产物统计": context.get("artifact_summary"),
        "最近产物": context.get("recent_artifacts"),
        "最近任务": context.get("recent_tasks"),
    }
    ref_block = plan_mod._format_context_refs(context_refs)
    user_parts = []
    if ref_block:
        user_parts.append("【用户本次显式引用的上下文（最高优先级）】\n" + ref_block)
    user_parts.append(
        "【项目上下文（来自平台数据库，可直接引用，需要细节请调只读工具）】\n"
        + json.dumps(compact, ensure_ascii=False, separators=(",", ":"))[
            : plan_mod.MAX_PROMPT_CONTEXT_CHARS
        ]
    )
    if results:
        user_parts.append("【本会话当前步骤产出摘要】\n" + results[:6000])
    skill_block = plan_mod.format_inline_skills_block(inline_skills)
    if skill_block:
        user_parts.append(skill_block)
    user_parts.append("【用户本次请求】\n" + user_message)

    messages: list[dict[str, Any]] = [
        {"role": "system", "content": HARNESS_SYSTEM_PROMPT}
    ]
    # 技能索引注入（技能库为空时为空串，不改变任何现有行为）。
    skill_index = skills_mod.render_index_block()
    if skill_index:
        messages[0]["content"] += "\n\n" + skill_index
    for item in (history or [])[-10:]:
        role = item.get("role")
        if role in {"user", "assistant"} and item.get("content"):
            messages.append({"role": role, "content": str(item["content"])[:4000]})
    messages.append({"role": "user", "content": "\n\n".join(user_parts)})
    return messages


async def run_agent_turn(
    tool_ctx: tools_mod.ToolContext,
    messages: list[dict[str, Any]],
    *,
    model: str | None = None,
    max_tokens: int = 4096,
    cancel_event: Any | None = None,
    on_progress: Callable[[dict[str, Any]], Awaitable[None]] | None = None,
) -> HarnessResult:
    """执行多轮流式 LLM + 工具调用循环，返回整理后的会话回复或暂存方案。"""
    convo = list(messages)
    trace_entries: list[dict[str, Any]] = []
    content_chunks: list[str] = []
    reasoning_buf = ""
    stopped = False
    llm_failure = ""

    def _is_cancelled() -> bool:
        return cancel_event is not None and bool(cancel_event.is_set())

    def _snapshot_content(current_round: str = "") -> str:
        joined = "\n\n".join(part for part in [*content_chunks, current_round] if part)
        return _clean_streaming_preview(joined)

    async def _emit(current_round: str = "") -> None:
        if on_progress is None:
            return
        await on_progress(
            {
                "content": _snapshot_content(current_round),
                "reasoning": reasoning_buf,
                "tool_calls": [dict(item) for item in trace_entries],
            }
        )

    for round_idx in range(MAX_ROUNDS + 1):
        if _is_cancelled():
            stopped = True
            break

        # 若已达到最大工具调用轮次或数量预算，最后一轮禁用工具强制汇总收尾。
        allow_tools = (
            round_idx < MAX_ROUNDS and len(trace_entries) < MAX_TOOL_CALLS
        )
        round_tools = tools_mod.effective_tool_schemas() if allow_tools else None
        if round_tools is not None:
            # 外部 MCP 工具与平台工具同池供模型选择；server 掉线时返回空、不影响对话。
            try:
                round_tools = round_tools + await mcp_mod.list_tool_schemas()
            except Exception:  # noqa: BLE001 - MCP 层任何异常都不应打断会话
                pass
        round_content = ""
        round_tool_calls: list[dict[str, Any]] = []
        _reasoning_mark = len(reasoning_buf)
        last_push_time = time.monotonic()
        last_push_chars = 0

        try:
            async for event in llm.chat_stream_events(
                convo,
                model=model,
                max_tokens=max_tokens,
                cancel_event=cancel_event,
                tools=round_tools,
            ):
                if _is_cancelled():
                    stopped = True
                    break
                ev_type = event.get("type")
                if ev_type == "stream_reset":
                    # llm 层流中断后整轮重发：回退本轮累积，避免正文重复。
                    round_content = ""
                    round_tool_calls = []
                    reasoning_buf = reasoning_buf[:_reasoning_mark]
                    # 立即把回退后的快照推给消费方，避免重试退避期间前端残留旧的半截正文。
                    await _emit(round_content)
                    continue
                if ev_type == "reasoning":
                    reasoning_buf += str(event.get("text") or "")
                elif ev_type == "content":
                    round_content += str(event.get("text") or "")
                elif ev_type == "tool_calls":
                    raw_tcs = event.get("tool_calls") or []
                    if isinstance(raw_tcs, list):
                        round_tool_calls = list(raw_tcs)
                    continue
                total_len = len(reasoning_buf) + len(round_content)
                now = time.monotonic()
                if (
                    now - last_push_time >= _PROGRESS_INTERVAL_SEC
                    or total_len - last_push_chars >= _PROGRESS_CHAR_DELTA
                ):
                    await _emit(round_content)
                    last_push_time = now
                    last_push_chars = total_len
        except llm.ToolCallingUnsupportedError:
            if round_idx == 0 and not trace_entries and not reasoning_buf and not content_chunks:
                return HarnessResult(
                    kind="chat",
                    content="",
                    reasoning="",
                    tool_calls=[],
                    unsupported_tools=True,
                )
            break
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - 后续轮失败要保留已完成的工具证据
            if round_content.strip():
                content_chunks.append(round_content.strip())
            if round_idx == 0 and not trace_entries and not content_chunks:
                raise
            # 工具已经跑过、部分文本也已流出时，不能把整轮结果丢掉重来：
            # 保留 trace 与可见文本，并把真实异常告知用户（避免"静默半截回复"）。
            llm_failure = f"{type(exc).__name__}: {exc}"[:300]
            break

        if round_content.strip():
            content_chunks.append(round_content.strip())
        await _emit()

        if stopped or _is_cancelled():
            stopped = True
            break

        if not round_tool_calls:
            break

        # 将助手带 tool_calls 的消息追加到上下文（严格遵守 OpenAI 工具对话格式）
        convo.append(
            {
                "role": "assistant",
                "content": round_content or "",
                "tool_calls": round_tool_calls,
            }
        )

        for tc in round_tool_calls:
            if _is_cancelled():
                stopped = True
                break
            call_id = str(tc.get("id") or f"call_{len(trace_entries)}")
            fn = tc.get("function") or {}
            tool_name = str(fn.get("name") or "")
            raw_args = fn.get("arguments") or "{}"

            if len(trace_entries) >= MAX_TOOL_CALLS:
                limit_err = {"error": f"已达到单轮工具调用上限（{MAX_TOOL_CALLS} 次）"}
                convo.append(
                    {
                        "role": "tool",
                        "tool_call_id": call_id,
                        "content": json.dumps(limit_err, ensure_ascii=False),
                    }
                )
                continue

            trace_item: dict[str, Any] = {
                "id": call_id,
                "name": tool_name,
                "label": tools_mod.TOOL_LABELS.get(tool_name, tool_name),
                "status": "running",
                "arguments": _parse_args_preview(raw_args),
                "result_preview": "",
                "started_at": _now_iso(),
                "finished_at": None,
                "duration_ms": 0,
            }
            trace_entries.append(trace_item)
            await _emit()

            t0 = time.monotonic()
            if mcp_mod.is_mcp_tool(tool_name):
                result = await mcp_mod.call_tool(tool_name, raw_args)
            else:
                try:
                    result = await asyncio.wait_for(
                        tools_mod.execute_tool(tool_ctx, tool_name, raw_args),
                        timeout=tools_mod.MAX_TOOL_TIMEOUT_SECONDS,
                    )
                except asyncio.TimeoutError:
                    # 工具卡死不能拖住整轮对话：转成结构化错误写进 trace，模型
                    # 下一轮可据此缩小查询范围或改用其他工具。
                    result = {
                        "error": (
                            f"工具 {tool_name} 执行超时（超过 "
                            f"{int(tools_mod.MAX_TOOL_TIMEOUT_SECONDS)} 秒），"
                            "请缩小查询范围或改用其他工具后重试"
                        )
                    }
            duration_ms = max(1, int((time.monotonic() - t0) * 1000))

            failed = bool(
                result.get("error")
                or (result.get("ok") is False and result.get("validation_errors"))
            )
            trace_item["status"] = "error" if failed else "done"
            trace_item["finished_at"] = _now_iso()
            trace_item["duration_ms"] = duration_ms
            trace_item["result_preview"] = tools_mod.summarize_tool_result(
                tool_name, result
            )
            if not failed:
                target = tools_mod.extract_trace_target(tool_name, result)
                if target is not None:
                    trace_item["target"] = target
            await _emit()

            # 审计旁路：每个工具调用（含 MCP）落一条哈希链事件，失败不影响对话。
            if tool_ctx.session_id and tool_ctx.session_factory is not None:
                await audit_mod.record_event_safe(
                    tool_ctx.session_factory,
                    session_id=str(tool_ctx.session_id),
                    project_id=str(tool_ctx.project_id),
                    kind=audit_mod.KIND_TOOL_CALL,
                    actor_user_id=tool_ctx.actor_user_id,
                    plan_id=str((tool_ctx.session_state or {}).get("active_plan_id") or "")
                    or None,
                    payload={
                        "tool": tool_name,
                        "is_mcp": mcp_mod.is_mcp_tool(tool_name),
                        "status": trace_item["status"],
                        "duration_ms": duration_ms,
                        "arguments": trace_item["arguments"],
                        "result_preview": str(trace_item["result_preview"])[
                            : tools_mod.MAX_TRACE_PREVIEW_CHARS
                        ],
                    },
                )

            convo.append(
                {
                    "role": "tool",
                    "tool_call_id": call_id,
                    "content": json.dumps(
                        tools_mod.sanitize_json_value(result),
                        ensure_ascii=False,
                        default=str,
                        allow_nan=False,
                    ),
                }
            )

        if stopped:
            break

    if stopped:
        for item in trace_entries:
            if item.get("status") == "running":
                item["status"] = "error"
                item["finished_at"] = _now_iso()
                item["result_preview"] = "已停止"

    raw_joined = "\n\n".join(content_chunks).strip()
    body, suggestions = _extract_suggestions(raw_joined)
    visible_body = _extract_suggestions(_strip_plan_json_blocks(raw_joined))[0]
    if llm_failure:
        hint = f"（后续分析中断：{llm_failure}。以上已保留本轮已完成的工具调用结果，可重试。）"
        body = f"{body}\n\n{hint}".strip() if body else hint
        visible_body = f"{visible_body}\n\n{hint}".strip() if visible_body else hint

    # 优先使用工具明确暂存的方案；若模型未调工具但仍退化吐出 plan_json，兜底解析。
    if tool_ctx.staged_plan is not None:
        return HarnessResult(
            kind="plan",
            content=body or str(tool_ctx.staged_plan.get("narrative") or ""),
            reasoning=reasoning_buf,
            tool_calls=trace_entries,
            plan_data=tool_ctx.staged_plan,
            issues=list(tool_ctx.staged_issues),
            suggestions=[],
            stopped=stopped,
        )

    if "```plan_json" in raw_joined or "[MODE:PLAN]" in raw_joined:
        parser = plan_mod.StreamModeParser()
        parser.feed(raw_joined)
        parser.finish()
        if parser.mode == "plan" and parser.plan_json:
            raw = llm.extract_json(parser.plan_json)
            if isinstance(raw, dict):
                raw.setdefault("mode", "plan")
                cleaned_visible = parser.visible_text.strip()
                if cleaned_visible:
                    raw.setdefault("reply", cleaned_visible)
            plan_data, issues = plan_mod.normalize_plan(
                raw, tool_ctx.project_context, tool_ctx.user_message
            )
            if plan_data.get("mode") == "plan" and (plan_data.get("steps") or []):
                # 正文只用代码块之外的可见文本，绝不把 plan_json 原文泄漏出去。
                fallback_content = (
                    parser.visible_text.strip()
                    or visible_body
                    or "已生成待审批方案，请在右侧确认后执行。"
                )
                return HarnessResult(
                    kind="plan",
                    content=fallback_content,
                    reasoning=reasoning_buf,
                    tool_calls=trace_entries,
                    plan_data=plan_data,
                    issues=issues,
                    suggestions=[],
                    stopped=stopped,
                )

    return HarnessResult(
        kind="chat",
        content=body,
        reasoning=reasoning_buf,
        tool_calls=trace_entries,
        suggestions=suggestions,
        stopped=stopped,
    )
