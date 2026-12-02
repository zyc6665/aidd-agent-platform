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
from dataclasses import dataclass, field
import inspect
import json
import math
import re
import statistics
from typing import Any

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agent import plan as plan_mod
from app.agent.context import load_parameter_schemas
from app.agent.engine import _read_table
from app.models.artifacts import Artifact, ArtifactVersion
from app.models.tasks import Task, TaskInput, TaskLog, TaskOutput
from app.models.tools import Tool
from app.services.k8s_compute import build_k8s_compute_overview

MAX_TOOL_OUTPUT_CHARS = 16_000
MAX_TRACE_PREVIEW_CHARS = 240
MAX_QUERY_ROWS = 5_000
_TASK_PREFIX_RE = re.compile(r"^[0-9a-fA-F-]{6,36}$")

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
]


@dataclass
class ToolContext:
    """单轮智能体工具调用共享上下文（严格限定在当前会话所属项目内）。"""

    db: AsyncSession
    project_id: str
    session_id: str
    session: Any
    project_context: dict[str, Any]
    user_message: str = ""
    staged_plan: dict[str, Any] | None = None
    staged_issues: list[str] = field(default_factory=list)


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
) -> dict[str, Any]:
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
    raw_schemas = await load_parameter_schemas(ctx.db, raw_slugs)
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
        else await load_parameter_schemas(ctx.db, slugs)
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
    raw_state = copy.deepcopy(getattr(ctx.session, "state", None) or {})
    status = str(getattr(ctx.session, "status", None) or "idle")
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
    task = await _resolve_project_task(ctx.db, ctx.project_id, str(args.get("task_id") or ""))
    tool_row = await ctx.db.get(Tool, task.tool_id) if task.tool_id else None
    input_row = (
        await ctx.db.execute(select(TaskInput).where(TaskInput.task_id == task.id))
    ).scalar_one_or_none()
    output_row = (
        await ctx.db.execute(select(TaskOutput).where(TaskOutput.task_id == task.id))
    ).scalar_one_or_none()
    artifacts = list(
        (
            await ctx.db.execute(
                select(Artifact)
                .where(Artifact.project_id == ctx.project_id, Artifact.source_task_id == task.id)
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


async def _tool_get_task_logs(ctx: ToolContext, args: dict[str, Any]) -> dict[str, Any]:
    task = await _resolve_project_task(ctx.db, ctx.project_id, str(args.get("task_id") or ""))
    tail_lines = _clamp_int(args.get("tail_lines"), 80, 1, 300)
    level_filter = str(args.get("level") or "").strip().upper()

    stmt = select(TaskLog).where(TaskLog.task_id == task.id)
    if level_filter:
        stmt = stmt.where(TaskLog.level == level_filter)
    stmt = stmt.order_by(TaskLog.timestamp.desc()).limit(tail_lines)
    rows = list((await ctx.db.execute(stmt)).scalars().all())

    note: str | None = None
    if level_filter == "ERROR" and not any(
        isinstance(row.log_data, dict) and row.log_data.get("source") == "runtime"
        for row in rows
    ):
        all_rows = list(
            (
                await ctx.db.execute(
                    select(TaskLog)
                    .where(TaskLog.task_id == task.id)
                    .order_by(TaskLog.timestamp.desc())
                    .limit(tail_lines)
                )
            )
            .scalars()
            .all()
        )
        if any(
            isinstance(row.log_data, dict) and row.log_data.get("source") == "runtime"
            for row in all_rows
        ):
            rows = all_rows
            note = "容器 stdout/stderr 与堆栈归档为 INFO 级别，已自动返回全部级别日志尾部以便排障。"

    rows.reverse()

    formatted_lines = [
        f"[{row.timestamp.isoformat() if row.timestamp else ''}] {row.level or 'INFO'}: {row.message}"
        for row in rows
    ]
    joined = "\n".join(formatted_lines)
    truncated = False
    if len(joined) > 12_000:
        joined = "...(truncated)\n" + joined[-12_000:]
        truncated = True
    payload: dict[str, Any] = {
        "task_id": str(task.id),
        "task_status": task.status,
        "error_message": task.error_message,
        "line_count": len(rows),
        "truncated": truncated,
        "logs": joined,
    }
    if note:
        payload["note"] = note
    return payload


async def _tool_get_compute_overview(_ctx: ToolContext, _args: dict[str, Any]) -> dict[str, Any]:
    raw = await asyncio.to_thread(build_k8s_compute_overview)
    if inspect.isawaitable(raw):
        raw = await raw
    data = raw if isinstance(raw, dict) else {}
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
    artifacts = list((await ctx.db.execute(stmt)).scalars().all())

    version_ids = [str(a.latest_version_id) for a in artifacts if a.latest_version_id]
    versions_by_id: dict[str, ArtifactVersion] = {}
    if version_ids:
        ver_rows = (
            await ctx.db.execute(
                select(ArtifactVersion).where(ArtifactVersion.id.in_(version_ids))
            )
        ).scalars().all()
        versions_by_id = {str(v.id): v for v in ver_rows}

    items = []
    for art in artifacts:
        ver = versions_by_id.get(str(art.latest_version_id)) if art.latest_version_id else None
        items.append(
            {
                "id": str(art.id),
                "name": art.name,
                "artifact_type": art.artifact_type,
                "semantic_type": art.semantic_type,
                "source_task_id": art.source_task_id,
                "latest_version_id": art.latest_version_id,
                "version": ver.version if ver else None,
                "filename": ver.filename if ver else None,
                "size_bytes": ver.size_bytes if ver else None,
                "validation_status": ver.validation_status if ver else None,
                "metrics": ver.metrics_json if ver else {},
                "summary": _clip_json(ver.summary_json if ver else {}, 800),
            }
        )
    return {"project_id": ctx.project_id, "artifacts": items}


async def _resolve_project_artifact_version(
    ctx: ToolContext, artifact_id: str, version_id: str
) -> tuple[Artifact, ArtifactVersion]:
    cleaned_art = str(artifact_id or "").strip()
    cleaned_ver = str(version_id or "").strip()
    if not cleaned_art and not cleaned_ver:
        raise ValueError("必须提供 artifact_id 或 version_id")

    art_row: Artifact | None = None
    ver_row: ArtifactVersion | None = None
    if cleaned_ver:
        pair = (
            await ctx.db.execute(
                select(ArtifactVersion, Artifact)
                .join(Artifact, ArtifactVersion.artifact_id == Artifact.id)
                .where(ArtifactVersion.id == cleaned_ver, Artifact.project_id == ctx.project_id)
            )
        ).first()
        if pair is None:
            raise ValueError(f"当前项目中未找到产物版本: {cleaned_ver}")
        ver_row, art_row = pair[0], pair[1]
    else:
        art_row = (
            await ctx.db.execute(
                select(Artifact).where(
                    Artifact.id == cleaned_art, Artifact.project_id == ctx.project_id
                )
            )
        ).scalar_one_or_none()
        if art_row is None:
            raise ValueError(f"当前项目中未找到产物: {cleaned_art}")
        target_vid = art_row.latest_version_id
        if target_vid:
            ver_row = await ctx.db.get(ArtifactVersion, target_vid)
        else:
            ver_row = (
                await ctx.db.execute(
                    select(ArtifactVersion)
                    .where(ArtifactVersion.artifact_id == art_row.id)
                    .order_by(ArtifactVersion.version.desc())
                    .limit(1)
                )
            ).scalar_one_or_none()
    if ver_row is None:
        raise ValueError("该产物尚未生成任何可用版本")
    return art_row, ver_row


async def _tool_inspect_artifact_table(
    ctx: ToolContext, args: dict[str, Any]
) -> dict[str, Any]:
    artifact_id = str(args.get("artifact_id") or "").strip()
    version_id = str(args.get("version_id") or "").strip()
    max_rows = _clamp_int(args.get("max_rows"), 20, 1, 50)
    art_row, ver_row = await _resolve_project_artifact_version(ctx, artifact_id, version_id)

    try:
        columns, rows, total_rows, truncated = await _read_table(
            ctx.db, str(ver_row.id), max_rows=max_rows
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
    try:
        parsed = float(str(value).strip().replace(",", ""))
    except (TypeError, ValueError):
        return None
    if math.isnan(parsed) or math.isinf(parsed):
        return None
    return parsed


def _matches_filter(cell: Any, op: str, expected: Any) -> bool:
    if op == "contains":
        return str(expected or "").strip().lower() in str(cell or "").lower()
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
    art_row, ver_row = await _resolve_project_artifact_version(ctx, artifact_id, version_id)

    columns, raw_rows, total_rows, truncated = await _read_table(
        ctx.db, str(ver_row.id), max_rows=MAX_QUERY_ROWS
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
            raise ValueError(f"过滤列名不存在: {cond.get('column')}（可用列: {', '.join(columns[:20])}）")
        op = str(cond.get("op") or "==").strip()
        resolved_filters.append((col, op, cond.get("value")))

    matched = [
        row
        for row in row_dicts
        if all(_matches_filter(row.get(col), op, val) for col, op, val in resolved_filters)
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
            elif str(raw_val or "").strip():
                text_sortable.append((str(raw_val).strip().lower(), row))
            else:
                missing_rows.append(row)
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
            if col not in ordered_candidates and any(tok in col.lower() for tok in _PRIORITY_METRIC_TOKENS):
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
            if col.lower() in {"id", "mol_id", "molecule_id", "name", "smiles"} and col not in picked:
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
    return {
        "artifact_id": str(art_row.id),
        "version_id": str(ver_row.id),
        "name": art_row.name,
        "filename": ver_row.filename,
        "total_rows": total_rows,
        "scanned_rows": len(row_dicts),
        "matched_rows": len(matched),
        "truncated": truncated or total_rows > len(row_dicts),
        "all_columns": columns,
        "selected_columns": selected_columns,
        "rows": projected_rows,
        "column_stats": column_stats,
    }


async def _tool_get_tool_schema(ctx: ToolContext, args: dict[str, Any]) -> dict[str, Any]:
    slug = str(args.get("tool_slug") or "").strip()
    catalog = [t for t in (ctx.project_context.get("tools") or []) if isinstance(t, dict)]
    meta = next((t for t in catalog if str(t.get("slug") or "") == slug), None)
    if meta is None:
        return {
            "error": f"工具不存在或不可用: {slug or '未填写'}",
            "available_slugs": [str(t.get("slug")) for t in catalog if t.get("slug")],
        }
    full_schemas = await load_parameter_schemas(ctx.db, {slug})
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
        "inputs": meta.get("input_types") or [],
        "outputs": meta.get("output_types") or [],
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
    return await _validate_and_stage_plan(ctx, raw_plan)


async def _tool_propose_step_retry(ctx: ToolContext, args: dict[str, Any]) -> dict[str, Any]:
    raw_state = copy.deepcopy(getattr(ctx.session, "state", None) or {})
    status = str(getattr(ctx.session, "status", None) or "idle")
    state = plan_mod.normalize_session_state(raw_state, status)
    plans = [p for p in (state.get("plans") or []) if isinstance(p, dict)]

    req_plan_id = str(args.get("plan_id") or "").strip()
    source_plan = None
    if req_plan_id:
        source_plan = next((p for p in plans if p.get("id") == req_plan_id), None)
    if source_plan is None:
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
    target_idx = None
    if req_step_key:
        target_idx = next(
            (idx for idx, step in enumerate(steps) if step.get("key") == req_step_key),
            None,
        )
    else:
        target_idx = next(
            (idx for idx, step in enumerate(steps) if step.get("status") == "failed"),
            None,
        )
    if target_idx is None:
        raise ValueError("未在方案中找到指定的或失败的步骤")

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
    return await _validate_and_stage_plan(ctx, raw_plan)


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
            parsed = json.loads(raw_arguments)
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

    serialized = json.dumps(result, ensure_ascii=False, default=str)
    if len(serialized) > MAX_TOOL_OUTPUT_CHARS:
        return {
            "truncated": True,
            "raw_preview": serialized[: MAX_TOOL_OUTPUT_CHARS - 200] + "...(truncated)",
        }
    return result
