"""执行引擎：把计划里的每一步变成平台上的真实任务，并逐步推进。

与产品线一致的做法（``app/agents/aidd/service.py::start_ready_steps`` 的简化版）：
- 一次只推进一步，上游 success 才提交下游；
- 下游输入通过 **ArtifactVersion 绑定**（``input_bindings``）传递，不传文件路径；
- LLM 不接触 task_id / 路径 / artifact id。

并发安全：
- 每次推进先对 ``agent_sessions`` 行加 ``SELECT ... FOR UPDATE``；
- 提交任务前先把该步置为 ``dispatching`` 并落库，任务创建成功后再写 ``task_id``。
  这两条保证「同一进程的轮询 / 多进程 / 人工刷新」都不会重复提交任务。
"""

from __future__ import annotations

import asyncio
import copy
import csv
import io
import json
import logging
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.attributes import flag_modified
from sqlalchemy.orm import selectinload

from app.agent.models import AgentSession
from app.models.tasks import Task
from app.models.tools import Tool
from app.schemas.tasks import TaskCreate
from app.services.artifact_outputs import artifact_outputs_for_task
from app.tasks.service import create_and_schedule_tool_task

logger = logging.getLogger(__name__)

TERMINAL_OK = {"SUCCESS"}
TERMINAL_BAD = {"FAILURE", "FAILED", "CANCELED", "CANCELLED", "TIMEOUT"}
SESSION_TERMINAL = {"success", "failed", "canceled"}

STAGE_OUTPUT_KIND = {
    "structure": "structure",
    "pocket": "pocket",
    "generation": "molecules",
    "admet": "properties",
}

_active_sessions: set[str] = set()


def _stage_of(step: dict[str, Any]) -> str:
    """按工具 slug 推断步骤所属阶段（计划不再固定四段，key 由模型自拟）。"""
    slug = str(step.get("tool_slug") or "")
    if slug.startswith("boltz2-structure"):
        return "structure"
    if slug.startswith("boltz2-affinity") or slug.startswith("msign"):
        return "affinity"
    if "pocket-prediction" in slug:
        return "pocket"
    if "ligand-generation" in slug:
        return "generation"
    if slug.startswith("molp-pc"):
        return "admet"
    if "docking" in slug:
        return "docking"
    return "other"


def _task_status(task: Task) -> str:
    raw = getattr(task.status, "value", task.status)
    return str(raw or "").upper()


async def load_tool(db: AsyncSession, slug: str) -> Tool | None:
    result = await db.execute(
        select(Tool).options(selectinload(Tool.current_version)).where(Tool.slug == slug)
    )
    return result.scalars().first()


def _tool_manifest(tool: Tool) -> dict[str, Any]:
    version = tool.current_version
    config = version.config if version is not None else None
    if isinstance(config, str):
        try:
            config = json.loads(config)
        except (ValueError, TypeError):
            return {}
    if not isinstance(config, dict):
        return {}
    manifest = config.get("tool_package_manifest") or {}
    return manifest if isinstance(manifest, dict) else {}


async def produced_versions(db: AsyncSession, task_id: str) -> dict[str, str]:
    """该任务产出的产物：``类型@版本`` → ArtifactVersion id（同类型取最高版本）。"""
    outputs = await artifact_outputs_for_task(db, task_id=task_id)
    best: dict[str, tuple[int, str]] = {}
    for output in outputs:
        if not output.standard_type:
            continue
        key = f"{output.standard_type}@{output.standard_version or 1}"
        rank = output.version or 0
        if key not in best or rank >= best[key][0]:
            best[key] = (rank, output.version_id)
    return {key: version_id for key, (_rank, version_id) in best.items()}


def _bind_inputs(tool: Tool, available: dict[str, str]) -> tuple[dict[str, str], list[str]]:
    manifest = _tool_manifest(tool)
    artifacts = manifest.get("artifacts") or {}
    bindings: dict[str, str] = {}
    missing: list[str] = []
    for item in artifacts.get("inputs") or []:
        name = item.get("name")
        type_key = str(item.get("type") or "")
        required = bool(item.get("required"))
        if not name:
            continue
        version_id = available.get(type_key)
        if version_id:
            bindings[name] = version_id
        elif required:
            missing.append(f"{name}({type_key})")
    return bindings, missing


def _filter_params(tool: Tool, params: dict[str, Any] | None) -> dict[str, Any]:
    manifest = _tool_manifest(tool)
    schema = manifest.get("parameters_schema") or {}
    properties = schema.get("properties") or {}
    if not isinstance(properties, dict) or not properties:
        return dict(params or {})
    return {k: v for k, v in (params or {}).items() if k in properties}


async def submit_step(
    db: AsyncSession,
    *,
    session_row: AgentSession,
    user,
    step: dict[str, Any],
    available: dict[str, str],
) -> None:
    """把一步提交成平台任务；失败时把错误写回 step（调用方负责落库）。"""
    tool = await load_tool(db, step["tool_slug"])
    if tool is None:
        step.update(status="failed", error=f"工具不存在: {step['tool_slug']}")
        return

    bindings, missing = _bind_inputs(tool, available)
    if missing:
        step.update(status="failed", error=f"缺少必需输入产物: {', '.join(missing)}")
        return

    params = _filter_params(tool, step.get("params"))
    schema_required = list((_tool_manifest(tool).get("parameters_schema") or {}).get("required") or [])
    if "sequence" in schema_required and not params.get("sequence"):
        protein_id = (session_row.state or {}).get("protein_id")
        sequence = None
        if protein_id:
            from app.agent.context import protein_sequence

            sequence = await protein_sequence(db, str(protein_id))
        if not sequence:
            step.update(status="failed", error="项目内没有可用的蛋白序列")
            return
        params["sequence"] = sequence
        params.setdefault("name", "agent_target")

    task_data = TaskCreate(
        name=f"智能体 · {step['title']}",
        project_id=str(session_row.project_id),
        tool_id=str(tool.id),
        params=params,
        input_bindings=bindings,
    )
    try:
        task = await create_and_schedule_tool_task(db=db, current_user=user, task_data=task_data)
    except Exception as exc:  # noqa: BLE001 - 建任务失败要回写，不能卡死会话
        logger.exception("智能体提交任务失败: %s", step["tool_slug"])
        step.update(status="failed", error=f"任务提交失败: {str(exc)[:400]}")
        return

    step.update(
        status="waiting",
        task_id=str(task.id),
        progress=0,
        message="已提交平台任务，等待调度",
        error=None,
    )


def _flatten_metrics(data: Any, prefix: str = "", depth: int = 0) -> list[tuple[str, str]]:
    pairs: list[tuple[str, str]] = []
    if depth > 2 or not isinstance(data, dict):
        return pairs
    for key, value in data.items():
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            pairs.append((f"{prefix}{key}", f"{value:.3g}" if isinstance(value, float) else str(value)))
        elif isinstance(value, dict):
            pairs.extend(_flatten_metrics(value, f"{prefix}{key}.", depth + 1))
    return pairs


async def _read_table(db: AsyncSession, version_id: str, max_rows: int = 30) -> tuple[list[str], list[list[str]]]:
    from app.models.artifacts import ArtifactVersion
    from app.storage.factory import get_storage_backend

    version = await db.get(ArtifactVersion, version_id)
    if version is None:
        return [], []
    try:
        backend = get_storage_backend()
        raw = await backend.download(version.storage_key)
    except Exception:  # noqa: BLE001 - 展示用，读不到就给空表
        logger.warning("读取产物文件失败: %s", version.storage_key, exc_info=True)
        return [], []
    text = raw.decode("utf-8", errors="replace")
    try:
        delimiter = "\t" if text.count("\t") > text.count(",") else ","
        rows = [row for row in csv.reader(io.StringIO(text), delimiter=delimiter) if row]
    except (csv.Error, ValueError):
        return [], []
    if not rows:
        return [], []
    header = [cell.strip() for cell in rows[0]]
    body = [[cell.strip() for cell in row] for row in rows[1 : max_rows + 1]]
    return header, body


STAGE_METRICS: dict[str, dict[str, str]] = {
    "structure": {
        "confidence_score": "置信度",
        "ptm": "pTM",
        "iptm": "ipTM",
        "complex_plddt": "pLDDT",
        "sequence_length": "序列长度",
    },
    "pocket": {
        "pocket_count": "口袋数",
        "residue_count": "口袋残基数",
        "score": "口袋评分",
    },
    "generation": {
        "generated_count": "生成分子数",
        "n_samples": "采样数",
        "batch_size": "批大小",
    },
    "admet": {},
}

METRIC_LABELS: dict[str, str] = {
    "confidence_score": "置信度",
    "ptm": "pTM",
    "iptm": "ipTM",
    "complex_plddt": "pLDDT",
    "sequence_length": "序列长度",
    "sampling_steps": "采样步数",
    "recycling_steps": "循环次数",
    "diffusion_samples": "扩散采样数",
    "pocket_count": "口袋数",
    "num_pockets": "口袋数",
    "molecule_count": "分子数",
    "generated_count": "生成数",
    "n_samples": "采样数",
    "duration_sec": "耗时(秒)",
    "elapsed_seconds": "耗时(秒)",
}


def _localize(label: str) -> str:
    return METRIC_LABELS.get(label, label)


async def summarize_step_outputs(db: AsyncSession, task: Task, step: dict[str, Any]) -> dict[str, Any]:
    """从任务结果里抽取给前端展示的摘要（指标 / 表格 / 深链）。"""
    outputs = await artifact_outputs_for_task(db, task_id=str(task.id))
    stage = _stage_of(step)
    kind = STAGE_OUTPUT_KIND.get(stage, "none")
    summary: dict[str, Any] = {"kind": kind}
    metrics: list[dict[str, str]] = []

    # 工具输出的顶层 metrics 才是「人类可读结论」（pLDDT / pTM / 分子数等），
    # 它们在 task_outputs.result.result.metrics，而不是 artifact_versions.metrics_json。
    raw: list[tuple[str, str]] = []
    result = getattr(task.outputs, "result", None) if task.outputs else None
    if isinstance(result, dict):
        # task_outputs.result 外面还包了一层 {"success": true, "result": {...}}
        payload = result.get("result") if isinstance(result.get("result"), dict) else result
        raw.extend(_flatten_metrics(payload.get("metrics") or {}))
        artifacts = payload.get("artifacts") or {}
        if isinstance(artifacts, dict):
            for artifact in artifacts.values():
                if isinstance(artifact, dict):
                    raw.extend(_flatten_metrics(artifact.get("metrics") or {}))
    for output in outputs:
        raw.extend(_flatten_metrics(output.metrics_json or {}))
        raw.extend(_flatten_metrics(output.summary_json or {}))

    # 每类步骤只展示有意义的指标；duration / 原子计数这类技术细节不进演示面板。
    allowed = STAGE_METRICS.get(stage, {})
    collected: dict[str, str] = {}
    for key, value in raw:
        short = key.rsplit(".", 1)[-1]
        if allowed and short not in allowed:
            continue
        if short in {"iptm", "iatm"} and value in {"0", "0.0"}:
            continue
        collected.setdefault(short, value)
    for key in (list(allowed) if allowed else list(collected)):
        if key in collected:
            metrics.append({"label": allowed.get(key, _localize(key)), "value": collected[key]})

    if kind in {"molecules", "properties"}:
        table_output = next(
            (output for output in outputs if output.standard_type == "molecule_table"), None
        )
        if table_output is not None:
            header, body = await _read_table(db, table_output.version_id)
            if header:
                if kind == "properties":
                    keep = min(8, len(header))
                    summary["columns"] = header[:keep]
                    summary["rows"] = [row[:keep] for row in body]
                    metrics.append({"label": "预测分子数", "value": str(len(body))})
                else:
                    index = {name.lower(): i for i, name in enumerate(header)}
                    smiles_idx = next((i for name, i in index.items() if "smiles" in name), 0)
                    summary["columns"] = ["#", "SMILES"]
                    summary["rows"] = [
                        [str(row_no + 1), row[smiles_idx] if smiles_idx < len(row) else ""]
                        for row_no, row in enumerate(body)
                    ]
                    metrics.append({"label": "分子数", "value": str(len(body))})

    deduped: list[dict[str, str]] = []
    seen_labels: set[str] = set()
    for item in metrics:
        if item["label"] in seen_labels:
            continue
        seen_labels.add(item["label"])
        deduped.append(item)
    summary["metrics"] = deduped[:8]
    summary["result_page"] = f"/tasks/{task.id}/result"
    if kind == "structure":
        structure = next(
            (output for output in outputs if output.standard_type == "protein_structure"), None
        )
        if structure is not None:
            summary["download_url"] = f"/api/v1/artifacts/versions/{structure.version_id}/download"
            summary["preview_url"] = f"/tasks/{task.id}/result"
    return summary


async def _load_user(db: AsyncSession, user_id: str):
    from app.models.users import User

    return await db.get(User, user_id)


async def advance_once(db: AsyncSession, session_id: str) -> bool:
    """推进一个会话；返回流程是否仍在进行。"""
    row = (
        await db.execute(select(AgentSession).where(AgentSession.id == session_id).with_for_update())
    ).scalars().first()
    if row is None or row.status in SESSION_TERMINAL or row.status == "awaiting_approval":
        return False

    # 深拷贝：JSON 列若共享嵌套对象，SQLAlchemy 会认为值没变而跳过 UPDATE，
    # 导致同一步被反复提交（已踩过，勿改回浅拷贝）。
    state = copy.deepcopy(row.state or {})
    steps = state.get("steps") or []
    if not steps:
        return False

    produced: dict[str, str] = {}
    for step in steps:
        if step.get("status") == "success" and step.get("task_id"):
            produced.update(await produced_versions(db, step["task_id"]))

    running = False
    handled = False
    for step in steps:
        status = step.get("status")
        if status in {"success", "failed", "skipped"}:
            continue

        if status == "dispatching":
            # 上一个推进者中途退出，占位符留在库里：重试提交（任务创建本身幂等由平台保证）。
            status = "pending"

        if status in {"waiting", "running"}:
            task = (
                await db.execute(
                    select(Task).options(selectinload(Task.outputs)).where(Task.id == step["task_id"])
                )
            ).scalars().first() if step.get("task_id") else None
            if task is None:
                step.update(status="failed", error="任务记录丢失")
            else:
                task_status = _task_status(task)
                if task_status == "RUNNING":
                    step.update(
                        status="running",
                        progress=float(task.progress or 0),
                        message=task.progress_message,
                    )
                    running = True
                elif task_status in TERMINAL_OK:
                    step.update(
                        status="success",
                        progress=100,
                        message="已完成",
                        finished_at=str(task.finished_at or ""),
                        outputs=await summarize_step_outputs(db, task, step),
                    )
                    produced.update(await produced_versions(db, str(task.id)))
                elif task_status in TERMINAL_BAD:
                    step.update(
                        status="failed",
                        message=task_status,
                        error=(task.error_message or f"任务结束状态 {task_status}")[:500],
                    )
                else:
                    step.update(status="waiting", message=task.progress_message or "排队中")
                    running = True
            handled = True
            break

        # 待提交：先占位落库，再提交任务，避免任何并发路径重复建任务。
        step["status"] = "dispatching"
        step["error"] = None
        state["steps"] = steps
        row.state = state
        flag_modified(row, "state")
        await db.commit()

        await submit_step(
            db,
            session_row=row,
            user=await _load_user(db, str(row.user_id)),
            step=step,
            available=produced,
        )
        handled = True
        running = step.get("status") in {"waiting", "running"}
        break

    # 汇总会话状态
    statuses = [step.get("status") for step in steps]
    if any(s == "failed" for s in statuses):
        for step in steps:
            if step.get("status") in {"pending", "dispatching", "waiting", "running"}:
                step.update(status="skipped", message="上游步骤失败，已跳过")
        row.status = "failed"
        running = False
    elif all(s == "success" for s in statuses):
        row.status = "success"
        running = False
    elif any(s in {"pending", "dispatching", "waiting", "running"} for s in statuses):
        row.status = "running"
        running = True

    state["steps"] = steps
    row.state = state
    flag_modified(row, "state")
    await db.commit()

    if handled:
        logger.info("智能体推进: session=%s running=%s", session_id, running)
    return running


async def run_until_done(session_id: str, *, interval: float = 3.0, max_minutes: float = 90.0) -> None:
    """后台推进协程：轮询任务状态直到流程结束。"""
    if session_id in _active_sessions:
        return
    _active_sessions.add(session_id)
    from app.database.session import async_session_factory

    loops = int(max_minutes * 60 / interval)
    try:
        for _ in range(loops):
            async with async_session_factory() as db:
                running = await advance_once(db, session_id)
                if not running:
                    return
            await asyncio.sleep(interval)
    except Exception:  # noqa: BLE001
        logger.exception("智能体会话后台推进异常: %s", session_id)
    finally:
        _active_sessions.discard(session_id)
