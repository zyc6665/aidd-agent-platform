"""智能体工具注册与安全执行器（只读检索 + 人工审批方案暂存）。

设计约束：
- 所有数据库与产物检索强制绑定 ``ctx.project_id``，禁止跨项目越权读取；
- 禁止在工具层直接创建/提交或取消平台计算任务（K8s Job），方案类动作只允许通过
  ``propose_plan`` / ``propose_step_retry`` 暂存到上下文，统一进入 ``awaiting_approval``
  等待用户点击审批；
- 工具返回结构保持紧凑 JSON，避免单个超大结果撑爆上下文窗口。
"""

from __future__ import annotations

import asyncio
import copy
from collections.abc import Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
import inspect
import json
import math
import re
import statistics
from typing import Any

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agent import audit as audit_mod
from app.agent import chem as chem_mod
from app.agent import plan as plan_mod
from app.agent import skills as skills_mod
from app.agent.context import load_parameter_schemas
from app.agent.engine import _read_table, produced_versions
from app.common.time import utcnow
from app.models.artifacts import Artifact, ArtifactVersion
from app.models.tasks import Task, TaskInput, TaskLog, TaskOutput
from app.models.tools import Tool
from app.models.users import User
from app.services.k8s_compute import build_k8s_compute_overview

MAX_TOOL_OUTPUT_CHARS = 16_000
MAX_TRACE_PREVIEW_CHARS = 240
MAX_QUERY_ROWS = 5_000
MAX_TOOL_TIMEOUT_SECONDS = 30.0
_TASK_PREFIX_RE = re.compile(r"^[0-9a-fA-F-]{6,36}$")
_THOUSANDS_SEPARATOR_RE = re.compile(r"^[+-]?\d{1,3}(,\d{3})+(\.\d+)?$")
_NON_FINITE_TEXT = {
    "nan",
    "+nan",
    "-nan",
    "inf",
    "+inf",
    "-inf",
    "infinity",
    "+infinity",
    "-infinity",
}


def _reject_non_finite(value: str) -> Any:
    """``json.loads`` 钩子：模型返回的 NaN/Infinity 不是合法 JSON，直接拒绝。"""
    raise ValueError("不允许非有限数值 NaN/Infinity")


def sanitize_json_value(value: Any, *, _depth: int = 0) -> Any:
    """递归清洗 JSON 值：非有限浮点转 ``None``、键转字符串、超长字段截断。

    ``json.dumps(..., allow_nan=False)`` 要求输入里不能出现 NaN/Infinity；模型
    网关返回的 tool 参数或指标里偶尔会夹带这些非法字面量，落库前必须清洗，
    否则整条消息 meta 会变成不可解析的 JSON，前端与后续轮次全部读不出来。
    """
    if _depth > 24:
        return None
    if isinstance(value, float):
        return None if not math.isfinite(value) else value
    if isinstance(value, dict):
        cleaned: dict[str, Any] = {}
        for key, item in list(value.items())[:5_000]:
            cleaned[str(key)[:200]] = sanitize_json_value(item, _depth=_depth + 1)
        return cleaned
    if isinstance(value, (list, tuple)):
        return [sanitize_json_value(item, _depth=_depth + 1) for item in list(value)[:5_000]]
    if isinstance(value, str):
        return value if len(value) <= 200_000 else value[:200_000] + "...(truncated)"
    if isinstance(value, (int, bool)) or value is None:
        return value
    return str(value)[:200_000]


def _naive_utc(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    if value.tzinfo is not None:
        return value.astimezone(timezone.utc).replace(tzinfo=None)
    return value


def _version_unavailable_reason(
    version: ArtifactVersion | None, *, reference: str = "该产物"
) -> str | None:
    if version is None:
        return f"{reference}尚未生成任何可用版本"
    if str(version.status or "") != "available":
        return f"{reference}版本 {version.id} 不可用（状态：{version.status or 'unknown'}）"
    expires_at = _naive_utc(version.expires_at)
    if expires_at is not None and expires_at <= _naive_utc(utcnow()):
        return f"{reference}版本 {version.id} 已过期，请重新生成或选择其他版本"
    return None

TOOL_LABELS: dict[str, str] = {
    "get_session_steps": "查询会话执行步骤",
    "get_task_detail": "查询任务详情",
    "get_task_logs": "读取任务执行日志",
    "get_compute_overview": "查看集群与 GPU 算力状态",
    "list_project_artifacts": "检索项目产物资产",
    "inspect_artifact_table": "预览产物数据表内容",
    "query_molecule_table": "筛选与统计分子数据表",
    "get_tool_schema": "查询工具完整参数规范",
    "propose_plan": "生成可执行工作流方案",
    "propose_step_retry": "提议失败步骤重跑方案",
    "get_skill_doc": "读取技能方法论文档",
    "get_run_manifest": "读取会话运行审计清单",
}

TOOL_SCHEMAS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "get_session_steps",
            "description": "查看当前会话中工作流方案的各步骤状态、关联 task_id、输入参数、产出产物 ID 与关键指标。",
            "parameters": {
                "type": "object",
                "properties": {
                    "plan_id": {
                        "type": "string",
                        "description": "可选，指定要查看的方案 ID（默认返回当前激活方案）。",
                    },
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_task_detail",
            "description": "查询当前项目内某个计算任务的详细信息，包括状态、工具、输入参数、错误信息与输出产物。支持完整 task_id 或不少于 6 位的 ID 前缀（如 d0de3f36）。",
            "parameters": {
                "type": "object",
                "properties": {
                    "task_id": {
                        "type": "string",
                        "description": "任务 UUID 或不少于 6 位的前缀（可带 #）。",
                    },
                },
                "required": ["task_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_task_logs",
            "description": "读取当前项目内某个任务的执行日志尾部（排障任务报错、容器 stderr、数据列名缺失等问题必调）。",
            "parameters": {
                "type": "object",
                "properties": {
                    "task_id": {
                        "type": "string",
                        "description": "任务 UUID 或不少于 6 位的前缀（可带 #）。",
                    },
                    "tail_lines": {
                        "type": "integer",
                        "description": "读取最近多少行日志，默认 80，最大 300。",
                    },
                    "level": {
                        "type": "string",
                        "description": "可选日志级别过滤；留空返回全部级别。注意：容器 stdout/stderr 与 Python traceback 均以 INFO 归档，排障任务报错时请留空不要只传 ERROR。",
                    },
                },
                "required": ["task_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_compute_overview",
            "description": "获取集群 GPU/CPU 算力节点、可用显存与正在运行的任务概览，用于判断队列拥堵或资源配置情况。",
            "parameters": {
                "type": "object",
                "properties": {},
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "list_project_artifacts",
            "description": "检索当前项目下的产物列表（如蛋白结构、结合口袋、候选分子表、ADMET 报告等），返回产物 ID 与最新版本信息。",
            "parameters": {
                "type": "object",
                "properties": {
                    "artifact_type": {
                        "type": "string",
                        "description": "可选，按 artifact_type 过滤（例如 molecule_table、protein_structure）。",
                    },
                    "search": {
                        "type": "string",
                        "description": "可选，按产物名称关键词模糊搜索。",
                    },
                    "limit": {
                        "type": "integer",
                        "description": "最多返回条数，默认 20，最大 50。",
                    },
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "inspect_artifact_table",
            "description": "读取并预览项目内表格类产物（CSV/分子表/ADMET 报告等）的真实列名与前 N 行数据，排查列名不匹配（如 SMILES 缺失）或数值分析必调。",
            "parameters": {
                "type": "object",
                "properties": {
                    "artifact_id": {
                        "type": "string",
                        "description": "产物 ID（与 version_id 二选一）。",
                    },
                    "version_id": {
                        "type": "string",
                        "description": "产物版本 ID（与 artifact_id 二选一）。",
                    },
                    "max_rows": {
                        "type": "integer",
                        "description": "最多预览多少行，默认 20，最大 50。",
                    },
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "query_molecule_table",
            "description": "对项目内的分子表/ADMET 报告/评估表（最多扫描前 5000 行）进行多条件过滤、排序 Top-K 与数值列分布统计（min/max/mean/median），适用于百/千级分子筛选与构效统计。",
            "parameters": {
                "type": "object",
                "properties": {
                    "artifact_id": {
                        "type": "string",
                        "description": "产物 ID（与 version_id 二选一）。",
                    },
                    "version_id": {
                        "type": "string",
                        "description": "产物版本 ID（与 artifact_id 二选一）。",
                    },
                    "filters": {
                        "type": "array",
                        "description": "可选过滤条件列表（AND 逻辑），每项包含 column、op、value。",
                        "items": {
                            "type": "object",
                            "properties": {
                                "column": {"type": "string"},
                                "op": {
                                    "type": "string",
                                    "enum": [">=", "<=", ">", "<", "==", "!=", "contains"],
                                },
                                "value": {},
                            },
                            "required": ["column", "op", "value"],
                        },
                    },
                    "sort_by": {
                        "type": "string",
                        "description": "可选，按该列名排序（优先数值比较）。",
                    },
                    "sort_order": {
                        "type": "string",
                        "enum": ["desc", "asc"],
                        "description": "排序方向，默认 desc。",
                    },
                    "top_k": {
                        "type": "integer",
                        "description": "返回前多少条匹配分子，默认 15，最大 50。",
                    },
                    "select_columns": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "可选，指定输出列名列表（留空自动挑选 ID/SMILES 及关键指标列）。",
                    },
                    "stats_columns": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "可选，指定需要统计 min/max/mean/median 的数值列名（留空自动挑选关键数值列）。",
                    },
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_tool_schema",
            "description": "按 tool_slug 查询某个平台工具的完整 JSON-Schema 参数规范、默认值、枚举项与数值上下限，调用 propose_plan 或 propose_step_retry 填参前可先核对。",
            "parameters": {
                "type": "object",
                "properties": {
                    "tool_slug": {
                        "type": "string",
                        "description": "目标工具的 slug（必须来自可用工具清单）。",
                    },
                },
                "required": ["tool_slug"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "propose_plan",
            "description": "当用户希望新建并执行一条药物发现/计算工具链方案时调用。本工具只暂存方案等待人工确认，不会直接提交任务；tool_slug 与 params 必须通过平台契约校验。",
            "parameters": {
                "type": "object",
                "properties": {
                    "intent": {
                        "type": "string",
                        "description": "一句话概括本次工作流目标。",
                    },
                    "narrative": {
                        "type": "string",
                        "description": "给用户看的方案思路说明（1~3 句中文）。",
                    },
                    "protein_id": {
                        "type": ["string", "null"],
                        "description": "可选，项目上下文中的 protein_id，不需要手写序列。",
                    },
                    "steps": {
                        "type": "array",
                        "description": "按数据流排列的执行步骤列表。",
                        "items": {
                            "type": "object",
                            "properties": {
                                "key": {"type": "string"},
                                "tool_slug": {"type": "string"},
                                "title": {"type": "string"},
                                "detail": {"type": "string"},
                                "params": {"type": "object"},
                            },
                            "required": ["key", "tool_slug", "title"],
                        },
                    },
                },
                "required": ["intent", "steps"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "propose_step_retry",
            "description": "基于当前会话已有方案中失败或需调整的步骤，生成一版带修订参数/工具的下游重跑方案草稿（进入人工审批队列，不直接提交任务）。",
            "parameters": {
                "type": "object",
                "properties": {
                    "plan_id": {
                        "type": "string",
                        "description": "可选，目标方案 ID；默认取当前激活方案或最近包含失败步骤的方案。",
                    },
                    "step_key": {
                        "type": "string",
                        "description": "可选，要重跑的步骤 key；默认自动定位首个 failed 步骤。",
                    },
                    "tool_slug": {
                        "type": "string",
                        "description": "可选，如需更换重跑工具可填写新的 tool_slug。",
                    },
                    "params_patch": {
                        "type": "object",
                        "description": "可选，叠加到原步骤 params 上的参数修订字典。",
                    },
                    "reason": {
                        "type": "string",
                        "description": "一句话说明本次重跑/改参原因，写入方案说明。",
                    },
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_skill_doc",
            "description": "读取技能库中某个方法论文档的完整内容（输入前提、完成标准、交付物形态与执行步骤）。当用户请求命中系统提示中的技能索引条目时，先调用本工具取回全文，再据此回答或编排方案；技能库为空时本工具不可用。",
            "parameters": {
                "type": "object",
                "properties": {
                    "name": {
                        "type": "string",
                        "description": "技能 name（取自系统提示的技能索引）。",
                    },
                },
                "required": ["name"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_run_manifest",
            "description": "读取当前会话的可审计 run manifest：方案与步骤快照、消息序列、审计事件哈希链（工具调用、审批/驳回）及链完整性校验结果。用户质疑结论依据、要求复盘执行过程或核对审批记录时调用。",
            "parameters": {
                "type": "object",
                "properties": {
                    "plan_id": {
                        "type": "string",
                        "description": "可选，只汇总指定方案的运行记录；默认整会话。",
                    },
                },
            },
        },
    },
]


def effective_tool_schemas() -> list[dict[str, Any]]:
    """当前轮次实际暴露给模型的工具 schema。

    技能库（按 ``AGENT_SKILLS_OWNER`` 解析）为空时隐藏 ``get_skill_doc``，
    避免模型调用一个永远返回「未配置」的工具。
    """
    if skills_mod.load_skills():
        return TOOL_SCHEMAS
    return [
        schema
        for schema in TOOL_SCHEMAS
        if schema.get("function", {}).get("name") != "get_skill_doc"
    ]


@dataclass
class ToolContext:
    """单轮智能体工具调用共享上下文（严格限定在当前会话所属项目内）。

    ``db`` 只给单元测试或调用方已经持有短会话时使用；生产链路在
    ``_process_message_turn`` 里把会话状态快照后关闭数据库会话，再通过
    ``session_factory`` 让每个工具各自开一个短会话（``open_db()``），
    避免一次 LLM 流式生成全程占着连接池里的连接。
    """

    db: AsyncSession | None = None
    project_id: str = ""
    session_id: str = ""
    session: Any = None
    project_context: dict[str, Any] = field(default_factory=dict)
    user_message: str = ""
    staged_plan: dict[str, Any] | None = None
    staged_issues: list[str] = field(default_factory=list)
    actor_user_id: str | None = None
    session_factory: Callable[[], AbstractAsyncContextManager[AsyncSession]] | None = None
    session_state: dict[str, Any] | None = None
    session_status: str = "idle"

    @asynccontextmanager
    async def open_db(self):
        """优先复用调用方注入的会话；否则按需开一个短生命周期会话。"""
        if self.db is not None:
            yield self.db
            return
        if self.session_factory is None:
            raise RuntimeError("工具上下文缺少数据库会话")
        async with self.session_factory() as db:
            yield db


def _session_snapshot(ctx: ToolContext) -> tuple[dict[str, Any], str]:
    """读取会话状态快照：生产链路用启动时深拷贝，测试可直接传 ORM 行。"""
    if ctx.session_state is not None:
        return copy.deepcopy(ctx.session_state), str(ctx.session_status or "idle")
    session = ctx.session
    return (
        copy.deepcopy(getattr(session, "state", None) or {}),
        str(getattr(session, "status", None) or "idle"),
    )


def _clamp_int(value: Any, default: int, minimum: int, maximum: int) -> int:
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return default
    return max(minimum, min(maximum, parsed))


def _clip_json(value: Any, max_chars: int = 2000) -> Any:
    text = json.dumps(value, ensure_ascii=False, default=str)
    if len(text) <= max_chars:
        return value
    return text[:max_chars] + "...(truncated)"


def summarize_tool_result(name: str, result: dict[str, Any]) -> str:
    """生成给前端轨迹卡片展示的单行简短结果摘要。"""
    if result.get("error"):
        return f"失败：{str(result['error'])[:160]}"
    if result.get("ok") is False and result.get("validation_errors"):
        errs = result["validation_errors"]
        return f"参数校验未通过：{str(errs[0])[:140]}"
    if name == "get_session_steps":
        plan = result.get("active_plan") or {}
        steps = plan.get("steps") or []
        return f"共 {len(steps)} 个步骤（方案状态：{plan.get('status') or '无'}）"
    if name == "get_task_detail":
        return f"任务 {str(result.get('id') or '')[:8]} 状态={result.get('status')} 工具={result.get('tool_slug')}"
    if name == "get_task_logs":
        return f"返回 {result.get('line_count', 0)} 行日志"
    if name == "get_compute_overview":
        return (
            f"GPU 已用 {result.get('gpu_allocated', 0)}/{result.get('gpu_allocatable', 0)}，"
            f"运行中任务 {result.get('running_jobs', 0)}"
        )
    if name == "list_project_artifacts":
        return f"找到 {len(result.get('artifacts') or [])} 个项目产物"
    if name == "inspect_artifact_table":
        cols = result.get("columns") or []
        return f"表共 {result.get('total_rows', 0)} 行 × {len(cols)} 列"
    if name == "query_molecule_table":
        return (
            f"命中 {result.get('matched_rows', 0)}/{result.get('total_rows', 0)} 条，"
            f"展示 Top {len(result.get('rows') or [])}，"
            f"统计 {len(result.get('column_stats') or {})} 项指标"
        )
    if name == "get_tool_schema":
        return f"工具 {result.get('slug')} 共 {result.get('param_count', 0)} 个参数"
    if name in {"propose_plan", "propose_step_retry"}:
        steps = result.get("steps") or []
        return f"已生成 {len(steps)} 步待审批方案"
    preview = json.dumps(result, ensure_ascii=False, default=str)
    return preview[:MAX_TRACE_PREVIEW_CHARS]


def extract_trace_target(name: str, result: dict[str, Any]) -> dict[str, Any] | None:
    """从成功工具结果里提取前端可跳转的目标（任务 / 产物 / 总览）。"""
    if not isinstance(result, dict) or result.get("error"):
        return None
    if name in {"get_task_detail", "get_task_logs"}:
        task_id = str(result.get("id") or result.get("task_id") or "").strip()
        if not task_id:
            return None
        return {"kind": "task", "task_id": task_id}
    if name in {"inspect_artifact_table", "query_molecule_table"}:
        artifact_id = str(result.get("artifact_id") or "").strip()
        version_id = str(result.get("version_id") or "").strip()
        if not artifact_id and not version_id:
            return None
        target: dict[str, Any] = {
            "kind": "artifact",
            "artifact_id": artifact_id or None,
            "version_id": version_id or None,
        }
        artifact_type = str(result.get("artifact_type") or "").strip()
        if artifact_type:
            target["artifact_type"] = artifact_type
        return target
    if name == "get_session_steps":
        active = result.get("active_plan")
        plan_id = ""
        if isinstance(active, dict):
            plan_id = str(active.get("id") or "").strip()
        else:
            plans = result.get("plans_summary")
            if isinstance(plans, list) and plans and isinstance(plans[-1], dict):
                plan_id = str(plans[-1].get("id") or "").strip()
        return {"kind": "overview", "plan_id": plan_id or None}
    return None


async def _resolve_project_task(
    db: AsyncSession, project_id: str, raw_task_id: str
) -> Task:
    cleaned = str(raw_task_id or "").strip().lstrip("#")
    if not cleaned:
        raise ValueError("缺少 task_id 参数")
    stmt = select(Task).where(Task.project_id == project_id, Task.id == cleaned)
    task = (await db.execute(stmt)).scalar_one_or_none()
    if task is not None:
        return task
    if len(cleaned) >= 6 and _TASK_PREFIX_RE.match(cleaned):
        prefix_stmt = (
            select(Task)
            .where(Task.project_id == project_id, Task.id.like(f"{cleaned}%"))
            .limit(2)
        )
        matches = list((await db.execute(prefix_stmt)).scalars().all())
        if len(matches) == 1:
            return matches[0]
        if len(matches) > 1:
            raise ValueError(f"任务前缀「{cleaned}」匹配到多个任务，请提供完整 ID")
    raise ValueError(f"当前项目中未找到任务: {cleaned}")


async def _validate_and_stage_plan(
    ctx: ToolContext,
    raw_plan: dict[str, Any],
    db: AsyncSession,
) -> dict[str, Any]:
    raw_steps = raw_plan.get("steps")
    if not isinstance(raw_steps, list) or not raw_steps:
        return {
            "ok": False,
            "validation_errors": ["steps 必须是非空数组"],
        }
    if any(not isinstance(step, dict) for step in raw_steps):
        return {
            "ok": False,
            "validation_errors": ["steps 中每一项必须是 JSON 对象（包含 key/tool_slug/title）"],
        }
    if len(raw_steps) > plan_mod.MAX_STEPS:
        return {
            "ok": False,
            "validation_errors": [
                f"方案步骤数不能超过 {plan_mod.MAX_STEPS} 步（当前 {len(raw_steps)} 步）"
            ],
        }
    catalog = list(ctx.project_context.get("tools") or [])
    protein_ids = {
        str(item.get("protein_id"))
        for item in (ctx.project_context.get("proteins") or [])
        if isinstance(item, dict) and item.get("protein_id")
    }
    raw_slugs = {
        str(step.get("tool_slug") or "").strip()
        for step in (raw_plan.get("steps") or [])
        if isinstance(step, dict) and str(step.get("tool_slug") or "").strip()
    }
    raw_schemas = await load_parameter_schemas(db, raw_slugs)
    raw_errors = plan_mod.validate_plan_definition(
        raw_plan, catalog, protein_ids=protein_ids, param_schemas=raw_schemas
    )
    if raw_errors:
        return {
            "ok": False,
            "validation_errors": raw_errors,
            "hint": "请根据校验错误修正 tool_slug、protein_id 或 params 后重新调用。",
        }

    plan_data, issues = plan_mod.normalize_plan(
        raw_plan, ctx.project_context, ctx.user_message
    )
    if plan_data.get("mode") != "plan" or not (plan_data.get("steps") or []):
        return {
            "ok": False,
            "validation_errors": issues or ["未能生成有效执行步骤，请检查工具 slug。"],
            "issues": issues,
        }
    slugs = {
        str(step.get("tool_slug") or "").strip()
        for step in (plan_data.get("steps") or [])
        if isinstance(step, dict) and str(step.get("tool_slug") or "").strip()
    }
    schemas = (
        raw_schemas
        if slugs == raw_slugs
        else await load_parameter_schemas(db, slugs)
    )
    errors = plan_mod.validate_plan_definition(
        plan_data, catalog, protein_ids=protein_ids, param_schemas=schemas
    )
    if errors:
        return {
            "ok": False,
            "validation_errors": errors,
            "issues": issues,
            "hint": "请根据校验错误修正 tool_slug、protein_id 或 params 后重新调用。",
        }
    ctx.staged_plan = plan_data
    ctx.staged_issues = list(issues)
    return {
        "ok": True,
        "status": "awaiting_approval",
        "intent": plan_data.get("intent") or "",
        "protein_id": plan_data.get("protein_id"),
        "steps": [
            {
                "key": step.get("key"),
                "title": step.get("title"),
                "tool_slug": step.get("tool_slug"),
                "params": step.get("params") or {},
            }
            for step in (plan_data.get("steps") or [])
        ],
        "issues": issues,
    }


async def _tool_get_session_steps(ctx: ToolContext, args: dict[str, Any]) -> dict[str, Any]:
    raw_state, status = _session_snapshot(ctx)
    state = plan_mod.normalize_session_state(raw_state, status)
    plans = [p for p in (state.get("plans") or []) if isinstance(p, dict)]
    req_plan_id = str(args.get("plan_id") or "").strip()
    target_id = req_plan_id or state.get("active_plan_id")
    active = next((p for p in plans if p.get("id") == target_id), None)
    if active is None and plans:
        active = plans[-1]
    return {
        "session_id": str(ctx.session_id),
        "session_status": status,
        "plans_summary": [
            {
                "id": p.get("id"),
                "version": p.get("version"),
                "status": p.get("status"),
                "intent": p.get("intent"),
                "step_count": len(p.get("steps") or []),
            }
            for p in plans
        ],
        "active_plan": {
            "id": active.get("id"),
            "version": active.get("version"),
            "status": active.get("status"),
            "intent": active.get("intent"),
            "protein_id": active.get("protein_id"),
            "steps": [
                {
                    "key": step.get("key"),
                    "title": step.get("title"),
                    "tool_slug": step.get("tool_slug"),
                    "status": step.get("status"),
                    "enabled": step.get("enabled", True),
                    "task_id": step.get("task_id"),
                    "params": step.get("params") or {},
                    "metrics": step.get("metrics") or [],
                    "artifact_ids": step.get("artifact_ids") or [],
                    "message": step.get("message") or "",
                    "error": step.get("error") or "",
                }
                for step in (active.get("steps") or [])
                if isinstance(step, dict)
            ],
        }
        if active
        else None,
    }


async def _tool_get_task_detail(ctx: ToolContext, args: dict[str, Any]) -> dict[str, Any]:
    async with ctx.open_db() as db:
        task = await _resolve_project_task(db, ctx.project_id, str(args.get("task_id") or ""))
        tool_row = await db.get(Tool, task.tool_id) if task.tool_id else None
        input_row = (
            await db.execute(select(TaskInput).where(TaskInput.task_id == task.id))
        ).scalar_one_or_none()
        output_row = (
            await db.execute(select(TaskOutput).where(TaskOutput.task_id == task.id))
        ).scalar_one_or_none()
        artifacts = list(
            (
                await db.execute(
                    select(Artifact)
                    .where(
                        Artifact.project_id == ctx.project_id,
                        Artifact.source_task_id == task.id,
                    )
                    .order_by(Artifact.created_at.desc())
                    .limit(20)
                )
            )
            .scalars()
            .all()
        )
        return {
            "id": str(task.id),
            "name": task.name,
            "status": task.status,
            "tool_slug": getattr(tool_row, "slug", None),
            "tool_name": getattr(tool_row, "name", None),
            "progress": task.progress,
            "progress_message": task.progress_message,
            "error_message": task.error_message,
            "retry_count": task.retry_count,
            "execution_time_sec": task.execution_time_sec,
            "started_at": task.started_at.isoformat() if task.started_at else None,
            "finished_at": task.finished_at.isoformat() if task.finished_at else None,
            "params": _clip_json(input_row.params if input_row else {}, 3000),
            "result": _clip_json(output_row.result if output_row else None, 3000),
            "artifacts": [
                {
                    "id": str(art.id),
                    "name": art.name,
                    "artifact_type": art.artifact_type,
                    "latest_version_id": art.latest_version_id,
                }
                for art in artifacts
            ],
        }


_LOG_OUTPUT_CHARS = 12_000
_LOG_TRUNCATED_PREFIX = "...(truncated)\n"


async def _tail_task_logs(
    db: AsyncSession,
    task_id: str,
    limit: int,
    *,
    level: str | None = None,
    runtime_only: bool = False,
) -> list[TaskLog]:
    stmt = select(TaskLog).where(TaskLog.task_id == task_id)
    if level:
        stmt = stmt.where(TaskLog.level == level)
    # runtime 日志按 ``log_data.source`` 过滤，SQLite/PostgreSQL 的 JSON 查询
    # 语法不同；多取几倍再在 Python 侧筛，避免漏掉更早的 runtime 行。
    fetch_limit = max(limit * 5, 500) if runtime_only else limit
    stmt = stmt.order_by(TaskLog.timestamp.desc(), TaskLog.id.desc()).limit(fetch_limit)
    rows = list((await db.execute(stmt)).scalars().all())
    if runtime_only:
        rows = [
            row
            for row in rows
            if isinstance(row.log_data, dict) and row.log_data.get("source") == "runtime"
        ][:limit]
    return rows


def _format_log_line(row: TaskLog) -> str:
    timestamp = row.timestamp.isoformat() if row.timestamp else ""
    return f"[{timestamp}] {row.level or 'INFO'}: {row.message}"


def _fit_log_tail(lines: list[str]) -> tuple[str, bool, int]:
    """把日志行拼成字符串，按 12k 字符预算保留最新内容并优先整行。

    返回 ``(文本, 是否截断, 实际展示行数)``。``"(truncated)"`` 前缀也计入
    预算，避免输出超过工具约定的 12k 上限；单行超长到预算仍放不下时退化为
    尾部片段，并按 1 行统计。
    """
    joined = "\n".join(lines)
    if len(joined) <= _LOG_OUTPUT_CHARS:
        return joined, False, len(lines)
    budget = _LOG_OUTPUT_CHARS - len(_LOG_TRUNCATED_PREFIX)
    tail = joined[-budget:] if budget > 0 else ""
    newline = tail.find("\n")
    if newline != -1:
        tail = tail[newline + 1 :]
    displayed = tail.splitlines()
    if not displayed and tail:
        displayed = [tail]
    return _LOG_TRUNCATED_PREFIX + tail, True, len(displayed)


async def _tool_get_task_logs(ctx: ToolContext, args: dict[str, Any]) -> dict[str, Any]:
    async with ctx.open_db() as db:
        task = await _resolve_project_task(db, ctx.project_id, str(args.get("task_id") or ""))
        tail_lines = _clamp_int(args.get("tail_lines"), 80, 1, 300)
        level_filter = str(args.get("level") or "").strip().upper()

        note: str | None = None
        if level_filter == "ERROR":
            # 排障时容器 stdout/stderr 与 traceback 都归档为 INFO：只查 ERROR
            # 会漏掉真正的失败原因。分别取「最近 N 行 ERROR」和「最近 N 行
            # runtime 日志」，按 (timestamp, id) 去重合并，保留最新 N 行。
            error_rows = await _tail_task_logs(db, str(task.id), tail_lines, level="ERROR")
            runtime_rows = await _tail_task_logs(
                db, str(task.id), tail_lines, runtime_only=True
            )
            if runtime_rows:
                note = "容器 stdout/stderr 与堆栈归档为 INFO 级别，已自动合并最近的全部级别运行日志尾部以便排障。"
            merged: dict[tuple[Any, str], TaskLog] = {}
            for row in [*error_rows, *runtime_rows]:
                merged[(_naive_utc(row.timestamp), str(row.id))] = row
            rows = sorted(
                merged.values(),
                key=lambda row: (_naive_utc(row.timestamp) or datetime.min, str(row.id)),
            )
            if len(rows) > tail_lines:
                rows = rows[-tail_lines:]
        else:
            stmt = select(TaskLog).where(TaskLog.task_id == task.id)
            if level_filter:
                stmt = stmt.where(TaskLog.level == level_filter)
            stmt = stmt.order_by(TaskLog.timestamp.desc(), TaskLog.id.desc()).limit(
                tail_lines
            )
            rows = list((await db.execute(stmt)).scalars().all())
            rows.reverse()

        joined, truncated, displayed_count = _fit_log_tail(
            [_format_log_line(row) for row in rows]
        )
        payload: dict[str, Any] = {
            "task_id": str(task.id),
            "task_status": task.status,
            "error_message": task.error_message,
            "line_count": displayed_count,
            "truncated": truncated,
            "logs": joined,
        }
        if note:
            payload["note"] = note
        return payload


_ACTIVE_TASK_STATUSES = {
    "CREATED",
    "PENDING",
    "DISPATCHING",
    "WAITING",
    "QUEUED",
    "RUNNING",
    "RETRYING",
}


async def _tool_get_compute_overview(ctx: ToolContext, args: dict[str, Any]) -> dict[str, Any]:
    raw = await asyncio.to_thread(build_k8s_compute_overview)
    if inspect.isawaitable(raw):
        raw = await raw
    data = raw if isinstance(raw, dict) else {}

    is_admin = False
    active_tasks: list[Task] = []
    async with ctx.open_db() as db:
        if ctx.actor_user_id:
            user = await db.get(User, str(ctx.actor_user_id))
            is_admin = bool(
                user is not None
                and str(user.role or "") == "admin"
                and str(user.status or "") == "active"
            )
        if not is_admin:
            rows = list(
                (
                    await db.execute(
                        select(Task)
                        .where(Task.project_id == ctx.project_id)
                        .order_by(Task.created_at.desc())
                        .limit(200)
                    )
                )
                .scalars()
                .all()
            )
            active_tasks = [
                task
                for task in rows
                if str(task.status or "").strip().upper() in _ACTIVE_TASK_STATUSES
            ][:20]

    if not is_admin:
        # 非管理员只拿得到聚合算力数字与本项目任务；节点名、Pod 与其他项目的
        # Job 明细一律不返回，避免通过对话侧信道泄露其他团队的任务。
        return {
            "configured": bool(data.get("configured")),
            "cluster_alias": data.get("clusterAlias"),
            "namespace": data.get("namespace"),
            "reason": data.get("reason"),
            "node_count": data.get("nodeCount", 0),
            "gpu_capacity": data.get("gpuCapacity", 0),
            "gpu_allocatable": data.get("gpuAllocatable", 0),
            "gpu_allocated": data.get("gpuAllocated", 0),
            "running_jobs": len(active_tasks),
            "scope": "project",
            "project_id": ctx.project_id,
            "nodes": [],
            "active_jobs": [
                {
                    "id": str(task.id),
                    "name": task.name,
                    "status": task.status,
                    "progress": task.progress,
                }
                for task in active_tasks
            ],
            "note": "当前账号非管理员：仅展示集群聚合算力与本项目活跃任务，节点与其他项目作业已隐藏。",
        }

    nodes = [
        {
            "name": node.get("name"),
            "ready": node.get("ready"),
            "gpu_capacity": node.get("gpuCapacity"),
            "gpu_allocated": node.get("gpuAllocated"),
        }
        for node in (data.get("nodes") or [])[:16]
        if isinstance(node, dict)
    ]
    return {
        "configured": bool(data.get("configured")),
        "cluster_alias": data.get("clusterAlias"),
        "namespace": data.get("namespace"),
        "reason": data.get("reason"),
        "node_count": data.get("nodeCount", len(nodes)),
        "gpu_capacity": data.get("gpuCapacity", 0),
        "gpu_allocatable": data.get("gpuAllocatable", 0),
        "gpu_allocated": data.get("gpuAllocated", 0),
        "running_jobs": data.get("runningJobs", 0),
        "scope": "cluster",
        "nodes": nodes,
        "active_jobs": (data.get("jobs") or [])[:20],
    }


async def _tool_list_project_artifacts(
    ctx: ToolContext, args: dict[str, Any]
) -> dict[str, Any]:
    artifact_type = str(args.get("artifact_type") or "").strip()
    search = str(args.get("search") or "").strip()
    limit = _clamp_int(args.get("limit"), 20, 1, 50)

    stmt = select(Artifact).where(Artifact.project_id == ctx.project_id)
    if artifact_type:
        stmt = stmt.where(Artifact.artifact_type == artifact_type)
    if search:
        stmt = stmt.where(
            or_(Artifact.name.ilike(f"%{search}%"), Artifact.semantic_type.ilike(f"%{search}%"))
        )
    stmt = stmt.order_by(Artifact.updated_at.desc(), Artifact.created_at.desc()).limit(limit)

    async with ctx.open_db() as db:
        artifacts = list((await db.execute(stmt)).scalars().all())

        version_ids = [str(a.latest_version_id) for a in artifacts if a.latest_version_id]
        versions_by_id: dict[str, ArtifactVersion] = {}
        if version_ids:
            ver_rows = (
                await db.execute(
                    select(ArtifactVersion).where(ArtifactVersion.id.in_(version_ids))
                )
            ).scalars().all()
            versions_by_id = {str(v.id): v for v in ver_rows}

    items = []
    for art in artifacts:
        ver = versions_by_id.get(str(art.latest_version_id)) if art.latest_version_id else None
        if ver is not None and str(ver.artifact_id) != str(art.id):
            ver = None
        unavailable = _version_unavailable_reason(ver, reference="最新版本") if ver else (
            "该产物尚未生成任何可用版本" if not art.latest_version_id else "最新版本记录不存在"
        )
        item = {
            "id": str(art.id),
            "name": art.name,
            "artifact_type": art.artifact_type,
            "semantic_type": art.semantic_type,
            "source_task_id": art.source_task_id,
            "latest_version_id": art.latest_version_id,
            "latest_version_available": unavailable is None,
        }
        if unavailable is not None:
            item["latest_version_unavailable_reason"] = unavailable
            item["version"] = None
            item["filename"] = None
            item["size_bytes"] = None
            item["validation_status"] = None
            item["metrics"] = {}
            item["summary"] = {}
        else:
            item.update(
                {
                    "version": ver.version if ver else None,
                    "filename": ver.filename if ver else None,
                    "size_bytes": ver.size_bytes if ver else None,
                    "validation_status": ver.validation_status if ver else None,
                    "metrics": (ver.metrics_json or {}) if ver else {},
                    "summary": _clip_json(ver.summary_json if ver else {}, 800),
                }
            )
        items.append(item)
    return {"project_id": ctx.project_id, "artifacts": items}


async def _resolve_project_artifact_version(
    db: AsyncSession,
    project_id: str,
    artifact_id: str,
    version_id: str,
) -> tuple[Artifact, ArtifactVersion]:
    cleaned_art = str(artifact_id or "").strip()
    cleaned_ver = str(version_id or "").strip()
    if not cleaned_art and not cleaned_ver:
        raise ValueError("必须提供 artifact_id 或 version_id")

    art_row: Artifact | None = None
    ver_row: ArtifactVersion | None = None
    if cleaned_ver:
        pair = (
            await db.execute(
                select(ArtifactVersion, Artifact)
                .join(Artifact, ArtifactVersion.artifact_id == Artifact.id)
                .where(ArtifactVersion.id == cleaned_ver, Artifact.project_id == project_id)
            )
        ).first()
        if pair is None:
            raise ValueError(f"当前项目中未找到产物版本: {cleaned_ver}")
        ver_row, art_row = pair[0], pair[1]
        if cleaned_art and str(art_row.id) != cleaned_art:
            raise ValueError(
                f"版本 {cleaned_ver} 不属于产物 {cleaned_art}，请确认 artifact_id 与 version_id 成对提供"
            )
    else:
        art_row = (
            await db.execute(
                select(Artifact).where(
                    Artifact.id == cleaned_art, Artifact.project_id == project_id
                )
            )
        ).scalar_one_or_none()
        if art_row is None:
            raise ValueError(f"当前项目中未找到产物: {cleaned_art}")
        if not art_row.latest_version_id:
            raise ValueError("该产物尚未生成任何可用版本")
        ver_row = await db.get(ArtifactVersion, art_row.latest_version_id)
        if ver_row is None or str(ver_row.artifact_id) != str(art_row.id):
            raise ValueError(
                f"产物 {cleaned_art} 的最新版本记录不存在或不属于该产物，请刷新后重试"
            )

    reason = _version_unavailable_reason(ver_row, reference="该产物")
    if reason is not None:
        raise ValueError(reason)
    return art_row, ver_row


async def _tool_inspect_artifact_table(
    ctx: ToolContext, args: dict[str, Any]
) -> dict[str, Any]:
    artifact_id = str(args.get("artifact_id") or "").strip()
    version_id = str(args.get("version_id") or "").strip()
    max_rows = _clamp_int(args.get("max_rows"), 20, 1, 50)

    async with ctx.open_db() as db:
        art_row, ver_row = await _resolve_project_artifact_version(
            db, ctx.project_id, artifact_id, version_id
        )

        try:
            columns, rows, total_rows, truncated = await _read_table(
                db, str(ver_row.id), max_rows=max_rows
            )
        except Exception as exc:  # noqa: BLE001 - 非表格产物给出结构摘要
            return {
                "artifact_id": str(art_row.id),
                "version_id": str(ver_row.id),
                "name": art_row.name,
                "filename": ver_row.filename,
                "artifact_type": art_row.artifact_type,
                "columns": [],
                "rows": [],
                "total_rows": 0,
                "truncated": False,
                "note": f"该产物暂不支持按数据表预览（{exc}），已返回摘要与指标。",
                "metrics": ver_row.metrics_json or {},
                "summary": _clip_json(ver_row.summary_json or {}, 1200),
            }
        return {
            "artifact_id": str(art_row.id),
            "version_id": str(ver_row.id),
            "name": art_row.name,
            "filename": ver_row.filename,
            "artifact_type": art_row.artifact_type,
            "columns": columns,
            "rows": rows,
            "total_rows": total_rows,
            "truncated": truncated,
        }


_PRIORITY_METRIC_TOKENS = (
    "qed",
    "sa",
    "mw",
    "logp",
    "tpsa",
    "herg",
    "ames",
    "hia",
    "cyp",
    "affinity",
    "score",
    "dock",
    "pic50",
)


def _resolve_column(columns: list[str], target: str) -> str | None:
    cleaned = str(target or "").strip()
    if not cleaned:
        return None
    if cleaned in columns:
        return cleaned
    lowered = cleaned.lower()
    return next((col for col in columns if col.lower() == lowered), None)


def _to_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    text = str(value).strip()
    if not text:
        return None
    # 仅剥离标准千分位（1,234.5 / +12,345），不误伤欧式小数（1,23）与
    # 其他含逗号文本；后者按无法解析处理。
    if _THOUSANDS_SEPARATOR_RE.match(text):
        text = text.replace(",", "")
    try:
        parsed = float(text)
    except (TypeError, ValueError):
        return None
    if math.isnan(parsed) or math.isinf(parsed):
        return None
    return parsed


def _is_missing_numeric_text(value: Any) -> bool:
    return str(value or "").strip().lower() in _NON_FINITE_TEXT


def _matches_filter(cell: Any, op: str, expected: Any) -> bool:
    if op == "contains":
        needle = "" if expected is None else str(expected)
        haystack = "" if cell is None else str(cell)
        return needle.strip().lower() in haystack.lower()
    if op in {">=", "<=", ">", "<"}:
        lhs = _to_float(cell)
        rhs = _to_float(expected)
        if lhs is None or rhs is None:
            return False
        if op == ">=":
            return lhs >= rhs
        if op == "<=":
            return lhs <= rhs
        if op == ">":
            return lhs > rhs
        return lhs < rhs
    if op in {"==", "!="}:
        lhs_f = _to_float(cell)
        rhs_f = _to_float(expected)
        if lhs_f is not None and rhs_f is not None:
            equal = lhs_f == rhs_f
        else:
            equal = str(cell or "").strip().lower() == str(expected or "").strip().lower()
        return equal if op == "==" else not equal
    raise ValueError(f"不支持的过滤操作符: {op}")


def _compute_numeric_stats(
    rows: list[dict[str, str]], col: str
) -> dict[str, Any] | None:
    vals = [v for row in rows if (v := _to_float(row.get(col))) is not None]
    if not vals:
        return None
    return {
        "count": len(vals),
        "min": round(min(vals), 4),
        "max": round(max(vals), 4),
        "mean": round(statistics.mean(vals), 4),
        "median": round(statistics.median(vals), 4),
    }


async def _tool_query_molecule_table(
    ctx: ToolContext, args: dict[str, Any]
) -> dict[str, Any]:
    artifact_id = str(args.get("artifact_id") or "").strip()
    version_id = str(args.get("version_id") or "").strip()
    top_k = _clamp_int(args.get("top_k"), 15, 1, 50)

    async with ctx.open_db() as db:
        art_row, ver_row = await _resolve_project_artifact_version(
            db, ctx.project_id, artifact_id, version_id
        )

        columns, raw_rows, total_rows, truncated = await _read_table(
            db, str(ver_row.id), max_rows=MAX_QUERY_ROWS
        )
        if not columns:
            raise ValueError("该产物表为空或不是可解析的数据表格式")

        row_dicts = [
            {col: (raw[idx] if idx < len(raw) else "") for idx, col in enumerate(columns)}
            for raw in raw_rows
        ]

        raw_filters = args.get("filters") or []
        if not isinstance(raw_filters, list):
            raise ValueError("filters 必须是条件对象数组")
        resolved_filters: list[tuple[str, str, Any]] = []
        for cond in raw_filters:
            if not isinstance(cond, dict):
                raise ValueError("filters 中的每一项必须是 JSON 对象")
            col = _resolve_column(columns, str(cond.get("column") or ""))
            if col is None:
                raise ValueError(
                    f"过滤列名不存在: {cond.get('column')}（可用列: {', '.join(columns[:20])}）"
                )
            op = str(cond.get("op") or "==").strip()
            resolved_filters.append((col, op, cond.get("value")))

        matched = [
            row
            for row in row_dicts
            if all(
                _matches_filter(row.get(col), op, val) for col, op, val in resolved_filters
            )
        ]

        sort_col = None
        if args.get("sort_by"):
            sort_col = _resolve_column(columns, str(args["sort_by"]))
            if sort_col is None:
                raise ValueError(f"排序列名不存在: {args.get('sort_by')}")
            reverse = str(args.get("sort_order") or "desc").strip().lower() != "asc"
            numeric_sortable: list[tuple[float, dict[str, str]]] = []
            text_sortable: list[tuple[str, dict[str, str]]] = []
            missing_rows: list[dict[str, str]] = []
            for row in matched:
                raw_val = row.get(sort_col)
                num_val = _to_float(raw_val)
                if num_val is not None:
                    numeric_sortable.append((num_val, row))
                elif _is_missing_numeric_text(raw_val) or not str(raw_val or "").strip():
                    # NaN/Inf 与空值都视为缺失，统一排到末尾，避免它们被当成
                    # 文本参与升/降序而把真实的极值挤出 Top-K。
                    missing_rows.append(row)
                else:
                    text_sortable.append((str(raw_val).strip().lower(), row))
            numeric_sortable.sort(key=lambda pair: pair[0], reverse=reverse)
            text_sortable.sort(key=lambda pair: pair[0], reverse=reverse)
            matched = (
                [pair[1] for pair in numeric_sortable]
                + [pair[1] for pair in text_sortable]
                + missing_rows
            )

        # 计算数值分布统计（min/max/mean/median）
        req_stats = args.get("stats_columns")
        stats_targets: list[str] = []
        if isinstance(req_stats, list) and req_stats:
            for name in req_stats:
                resolved = _resolve_column(columns, str(name))
                if resolved and resolved not in stats_targets:
                    stats_targets.append(resolved)
        else:
            ordered_candidates: list[str] = []
            for col in [sort_col, *(c for c, _, _ in resolved_filters)]:
                if col and col not in ordered_candidates:
                    ordered_candidates.append(col)
            for col in columns:
                if col not in ordered_candidates and any(
                    tok in col.lower() for tok in _PRIORITY_METRIC_TOKENS
                ):
                    ordered_candidates.append(col)
            for col in columns:
                if col not in ordered_candidates:
                    ordered_candidates.append(col)
            stats_targets = ordered_candidates

        column_stats: dict[str, dict[str, Any]] = {}
        for col in stats_targets:
            computed = _compute_numeric_stats(matched, col)
            if computed is not None:
                column_stats[col] = computed
            if len(column_stats) >= 10:
                break

        req_select = args.get("select_columns")
        if isinstance(req_select, list) and req_select:
            selected_columns = [
                resolved
                for name in req_select
                if (resolved := _resolve_column(columns, str(name))) is not None
            ]
            if not selected_columns:
                selected_columns = columns[:12]
        else:
            picked: list[str] = []
            for col in columns:
                if (
                    col.lower() in {"id", "mol_id", "molecule_id", "name", "smiles"}
                    and col not in picked
                ):
                    picked.append(col)
            for col in [sort_col, *(c for c, _, _ in resolved_filters), *column_stats.keys(), *columns]:
                if col and col not in picked:
                    picked.append(col)
                if len(picked) >= 12:
                    break
            selected_columns = picked

        projected_rows = [
            {col: row.get(col, "") for col in selected_columns}
            for row in matched[:top_k]
        ]
        sampled = truncated or total_rows > len(row_dicts)
        payload: dict[str, Any] = {
            "artifact_id": str(art_row.id),
            "version_id": str(ver_row.id),
            "name": art_row.name,
            "filename": ver_row.filename,
            "artifact_type": art_row.artifact_type,
            "total_rows": total_rows,
            "scanned_rows": len(row_dicts),
            "matched_rows": len(matched),
            "truncated": sampled,
            "total_rows_exact": not sampled,
            "all_columns": columns,
            "selected_columns": selected_columns,
            "rows": projected_rows,
            "column_stats": column_stats,
        }
        if sampled:
            payload["stats_note"] = (
                f"仅统计已扫描样本行（{len(row_dicts)}/{total_rows} 行），"
                "matched_rows 与 column_stats 不代表全表。"
            )

        # 分子坐标统一：输出行附 canonical_smiles，并给 SMILES 列附坐标系体检。
        # 只读增强，绝不改写产物原表；canonical 折叠出的重复即「同分子多身份」证据。
        smiles_columns = chem_mod.detect_smiles_columns(columns)
        if smiles_columns:
            primary = smiles_columns[0]
            if primary.strip().lower() != "canonical_smiles":
                chem_mod.enrich_rows_with_canonical(projected_rows, primary)
            payload["coordinate_check"] = [
                chem_mod.coordinate_audit(matched, col) for col in smiles_columns
            ]
        return payload


async def _tool_get_tool_schema(ctx: ToolContext, args: dict[str, Any]) -> dict[str, Any]:
    slug = str(args.get("tool_slug") or "").strip()
    catalog = [t for t in (ctx.project_context.get("tools") or []) if isinstance(t, dict)]
    meta = next((t for t in catalog if str(t.get("slug") or "") == slug), None)
    if meta is None:
        return {
            "error": f"工具不存在或不可用: {slug or '未填写'}",
            "available_slugs": [str(t.get("slug")) for t in catalog if t.get("slug")],
        }
    async with ctx.open_db() as db:
        full_schemas = await load_parameter_schemas(db, {slug})
    raw_schema = full_schemas.get(slug) if isinstance(full_schemas, dict) else None
    schema = raw_schema if isinstance(raw_schema, dict) else (meta.get("params_schema") or {})
    props = schema.get("properties") if isinstance(schema.get("properties"), dict) else {}
    param_count = len(props) if props else len(meta.get("params") or [])
    required = schema.get("required") if isinstance(schema.get("required"), list) else (meta.get("required") or [])
    return {
        "slug": slug,
        "name": meta.get("name") or slug,
        "stage": meta.get("stage"),
        "description": meta.get("description") or "",
        "required": [str(x) for x in required],
        "inputs": meta.get("inputs") or meta.get("input_types") or [],
        "outputs": meta.get("outputs") or meta.get("output_types") or [],
        "param_count": param_count,
        "parameters_schema": _clip_json(schema, 8000),
    }


async def _tool_propose_plan(ctx: ToolContext, args: dict[str, Any]) -> dict[str, Any]:
    raw_steps = args.get("steps")
    if not isinstance(raw_steps, list) or not raw_steps:
        raise ValueError("propose_plan 必须包含非空 steps 数组")
    raw_plan = {
        "mode": "plan",
        "intent": str(args.get("intent") or "").strip(),
        "narrative": str(args.get("narrative") or args.get("intent") or "").strip(),
        "protein_id": args.get("protein_id"),
        "steps": raw_steps,
    }
    async with ctx.open_db() as db:
        return await _validate_and_stage_plan(ctx, raw_plan, db)


async def _tool_propose_step_retry(ctx: ToolContext, args: dict[str, Any]) -> dict[str, Any]:
    raw_state, status = _session_snapshot(ctx)
    state = plan_mod.normalize_session_state(raw_state, status)
    plans = [p for p in (state.get("plans") or []) if isinstance(p, dict)]

    req_plan_id = str(args.get("plan_id") or "").strip()
    source_plan = None
    if req_plan_id:
        source_plan = next((p for p in plans if p.get("id") == req_plan_id), None)
        if source_plan is None:
            # 显式指定了 plan_id 却找不到时必须报错：静默换成 active/其他方案
            # 会让模型在错误的工作流上生成重跑方案。
            raise ValueError(
                f"未找到指定的方案: {req_plan_id}，请先调用 get_session_steps 确认 plan_id"
            )
    else:
        active_id = state.get("active_plan_id")
        source_plan = next((p for p in plans if p.get("id") == active_id), None)
        if source_plan is None:
            source_plan = next(
                (
                    p
                    for p in reversed(plans)
                    if any(
                        isinstance(s, dict) and s.get("status") == "failed"
                        for s in (p.get("steps") or [])
                    )
                ),
                plans[-1] if plans else None,
            )
    if source_plan is None:
        raise ValueError("当前会话尚无可供重跑的工作流方案")

    steps = [s for s in (source_plan.get("steps") or []) if isinstance(s, dict)]
    req_step_key = str(args.get("step_key") or "").strip()
    if req_step_key:
        target_idx = next(
            (idx for idx, step in enumerate(steps) if step.get("key") == req_step_key),
            None,
        )
        if target_idx is None:
            raise ValueError(
                f"方案 {source_plan.get('id')} 中未找到步骤: {req_step_key}"
            )
        if steps[target_idx].get("enabled") is False:
            raise ValueError(
                f"步骤「{req_step_key}」已被禁用，无法从其重跑；请先启用该步骤或选择其他步骤"
            )
    else:
        target_idx = next(
            (idx for idx, step in enumerate(steps) if step.get("status") == "failed"),
            None,
        )
        if target_idx is None:
            raise ValueError("未在方案中找到指定的或失败的步骤")
        # 默认重跑第一个失败步骤时，若它被禁用，跳过到下一个可用失败步骤。
        while target_idx is not None and steps[target_idx].get("enabled") is False:
            target_idx = next(
                (
                    idx
                    for idx, step in enumerate(steps[target_idx + 1 :], start=target_idx + 1)
                    if step.get("status") == "failed"
                ),
                None,
            )
        if target_idx is None:
            raise ValueError("未在方案中找到可重跑的失败步骤（失败步骤均已被禁用）")

    params_patch = args.get("params_patch")
    if params_patch is not None and not isinstance(params_patch, dict):
        raise ValueError("params_patch 必须是 JSON 对象")

    cloned_steps: list[dict[str, Any]] = []
    for offset, step in enumerate(steps[target_idx:]):
        if step.get("enabled") is False:
            continue
        merged_params = dict(step.get("params") or {})
        slug = str(step.get("tool_slug") or "").strip()
        if offset == 0:
            if args.get("tool_slug"):
                slug = str(args["tool_slug"]).strip()
            if params_patch:
                merged_params.update(params_patch)
        cloned_steps.append(
            {
                "key": step.get("key") or f"step_{offset + 1}",
                "tool_slug": slug,
                "title": step.get("title") or slug,
                "detail": step.get("detail") or "",
                "params": merged_params,
            }
        )
    if not cloned_steps:
        raise ValueError("目标步骤及其下游没有可重跑的步骤")

    reason = str(args.get("reason") or "").strip()
    target_title = steps[target_idx].get("title") or cloned_steps[0]["title"]
    narrative = (
        f"基于上一版方案生成从「{target_title}」开始的续跑/重跑方案：{reason}"
        if reason
        else f"基于上一版方案生成从「{target_title}」开始的续跑/重跑方案，确认后立即执行。"
    )
    raw_plan = {
        "mode": "plan",
        "intent": f"重跑「{target_title}」及下游步骤",
        "narrative": narrative,
        "protein_id": source_plan.get("protein_id"),
        "steps": cloned_steps,
    }

    async with ctx.open_db() as db:
        # 重跑必须钉住上游产物版本：run1 的步骤成功后可能又跑过 run2 并产出
        # 同名新版本，如果只按类型解析，重跑会静默改用最新版而不是当初的输入。
        # 若 source_plan 本身也是重跑方案（已带 pinned_versions），需先继承上游钉扎，
        # 再由本轮 steps[:target_idx] 新产出的成功版本覆盖对应键。
        pinned_versions: dict[str, str] = {}
        inherited_pinned = (source_plan.get("retry_source") or {}).get("pinned_versions")
        if isinstance(inherited_pinned, dict):
            for key, value in inherited_pinned.items():
                if key and value:
                    pinned_versions[str(key)] = str(value)
        for step in steps[:target_idx]:
            if not isinstance(step, dict) or step.get("status") != "success":
                continue
            task_id = str(step.get("task_id") or "").strip()
            if not task_id:
                continue
            produced = await produced_versions(db, task_id)
            if isinstance(produced, dict):
                for key, value in produced.items():
                    if value:
                        pinned_versions[str(key)] = str(value)
        raw_plan["retry_source"] = {
            "plan_id": source_plan.get("id"),
            "run_generation": source_plan.get("run_generation") or 1,
            "step_key": cloned_steps[0]["key"],
            "pinned_versions": pinned_versions,
        }
        return await _validate_and_stage_plan(ctx, raw_plan, db)


async def _tool_get_skill_doc(ctx: ToolContext, args: dict[str, Any]) -> dict[str, Any]:
    """按 name 返回技能方法论全文与结构化契约（只读，无项目数据访问）。"""
    wanted = str(args.get("name") or "").strip()
    spec = skills_mod.get_skill(wanted)
    if spec is None:
        return {
            "error": f"技能不存在或技能库未配置: {wanted or '(空)'}",
            "available": [item.name for item in skills_mod.load_skills()],
        }
    return {
        "name": spec.name,
        "title": spec.title or spec.name,
        "owner": spec.owner,
        "stage": spec.stage,
        "inputs": spec.inputs,
        "done_criteria": spec.done_criteria,
        "deliverables": spec.deliverables,
        "tool_deps": [dep.to_dict() for dep in spec.tool_deps],
        "install": spec.install.to_dict() if spec.install else {"method": "local"},
        "synced": spec.synced,
        "content": spec.body,
    }


async def _tool_get_run_manifest(ctx: ToolContext, args: dict[str, Any]) -> dict[str, Any]:
    plan_id = str(args.get("plan_id") or "").strip() or None
    async with ctx.open_db() as db:
        return await audit_mod.build_run_manifest(
            db, ctx.session_id or "", plan_id=plan_id
        )


_TOOL_HANDLERS = {
    "get_session_steps": _tool_get_session_steps,
    "get_task_detail": _tool_get_task_detail,
    "get_task_logs": _tool_get_task_logs,
    "get_compute_overview": _tool_get_compute_overview,
    "list_project_artifacts": _tool_list_project_artifacts,
    "inspect_artifact_table": _tool_inspect_artifact_table,
    "query_molecule_table": _tool_query_molecule_table,
    "get_tool_schema": _tool_get_tool_schema,
    "propose_plan": _tool_propose_plan,
    "propose_step_retry": _tool_propose_step_retry,
    "get_skill_doc": _tool_get_skill_doc,
    "get_run_manifest": _tool_get_run_manifest,
}


async def execute_tool(
    ctx: ToolContext, name: str, raw_arguments: str | dict[str, Any]
) -> dict[str, Any]:
    """统一分发并安全执行单个智能体工具，永不向上抛出未捕获异常中断对话循环。"""
    handler = _TOOL_HANDLERS.get(name)
    if handler is None:
        return {"error": f"未知工具: {name}"}

    if isinstance(raw_arguments, dict):
        args = raw_arguments
    elif isinstance(raw_arguments, str) and raw_arguments.strip():
        try:
            parsed = json.loads(raw_arguments, parse_constant=_reject_non_finite)
        except (ValueError, TypeError) as exc:
            return {"error": f"工具参数 JSON 解析失败: {exc}"}
        if not isinstance(parsed, dict):
            return {"error": "工具参数必须是 JSON 对象"}
        args = parsed
    else:
        args = {}

    try:
        result = await handler(ctx, args)
    except Exception as exc:  # noqa: BLE001 - 将报错结构化回传模型自纠
        return {"error": str(exc)}

    result = sanitize_json_value(result)
    serialized = json.dumps(result, ensure_ascii=False, default=str, allow_nan=False)
    if len(serialized) > MAX_TOOL_OUTPUT_CHARS:
        return {
            "truncated": True,
            "raw_preview": serialized[: MAX_TOOL_OUTPUT_CHARS - 200] + "...(truncated)",
        }
    return result
