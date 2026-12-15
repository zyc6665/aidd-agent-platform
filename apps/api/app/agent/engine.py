"""执行引擎：把「当前活跃计划」里的每一步变成平台真实任务，并逐步推进。

与产品线一致的做法（``app/agents/aidd/service.py::start_ready_steps`` 的简化版）：
- 一次只推进一步，上游 success 才提交下游；
- 下游输入通过 **ArtifactVersion 绑定**（``input_bindings``）传递，不传文件路径；
- LLM 不接触 task_id / 路径 / artifact id。

并发安全（硬约束）：
- 每次推进先对 ``agent_sessions`` 行加 ``SELECT ... FOR UPDATE``；
- 提交任务前先把该步置为 ``dispatching`` 并落库，任务创建成功后再写 ``task_id``；
- JSON 列一律 ``copy.deepcopy`` 后修改，赋值后 ``flag_modified``。

状态结构：``state["plans"]`` 为多版计划数组，``state["active_plan_id"]`` 指向当前计划；
顶层 ``steps/intent/narrative/approved/protein_id`` 是给老前端/老会话的兼容镜像。
"""

from __future__ import annotations

import asyncio
import codecs
import copy
import csv
import inspect
import io
import json
import logging
import re
import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any

from fastapi import HTTPException
from sqlalchemy import String, cast, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload
from sqlalchemy.orm.attributes import flag_modified

from app.agent.context import load_parameter_schemas
from app.agent.models import AgentMessage, AgentSession
from app.agent.plan import (
    StreamModeParser,
    build_summary_prompt,
    describe_session_results,
    normalize_session_state,
    validate_plan_definition,
)
from app.common.time import utcnow
from app.models.tasks import Task, TaskInput
from app.models.tools import Tool
from app.schemas.tasks import TaskCreate
from app.services.artifact_outputs import artifact_outputs_for_task
from app.services.project_access import require_project_role
from app.tasks.cancellation import cancel_platform_task
from app.tasks.direct_runner import direct_task_runner
from app.tasks.service import create_and_schedule_tool_task

logger = logging.getLogger(__name__)

TERMINAL_OK = {"SUCCESS"}
TERMINAL_BAD = {"FAILURE", "FAILED", "CANCELED", "CANCELLED", "TIMEOUT"}
SESSION_TERMINAL = {"success", "failed", "canceled"}
NON_RUNNING_STATUSES = {"pending", "dispatching", "waiting", "running"}
WRITE_ROLES = {"runner", "editor", "owner"}
# dispatching 租约：进程在「已占位、还没写 task_id」之间退出时，其他推进者
# 必须等租约过期才能回收，避免并发重复创建平台任务。
DISPATCH_LEASE_SECONDS = 120
# 单张表格最多读取的字节数，防止超大产物把进程内存打爆。
MAX_TABLE_BYTES = 8 * 1024 * 1024

STAGE_OUTPUT_KIND = {
    "structure": "structure",
    "pocket": "pocket",
    "generation": "molecules",
    "admet": "properties",
}

_active_sessions: set[str] = set()
# 本进程正在生成的 summary message id，用于崩溃残留占位的恢复判定。
_active_summaries: set[str] = set()


class EngineError(ValueError):
    """带 HTTP 语义的引擎错误，供 API 层映射 400/404/409。"""

    def __init__(self, message: str, status_code: int = 400):
        super().__init__(message)
        self.status_code = status_code


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _bump_revision(state: dict[str, Any]) -> int:
    revision = int(state.get("revision") or 0) + 1
    state["revision"] = revision
    return revision


def _parse_iso(value: Any) -> datetime | None:
    if value is None:
        return None
    try:
        parsed = value if isinstance(value, datetime) else datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def _dispatch_claim_expired(step: dict[str, Any], now: datetime | None = None) -> bool:
    claimed_at = _parse_iso(step.get("dispatch_claimed_at"))
    if claimed_at is None:
        return True
    current = now or datetime.now(timezone.utc)
    return current - claimed_at >= timedelta(seconds=DISPATCH_LEASE_SECONDS)


async def _find_task_by_dispatch_claim(
    db: AsyncSession,
    *,
    project_id: str,
    claim_id: str,
    session_id: str,
) -> Task | None:
    """按 dispatch claim 找回「已建任务但没来得及回填 task_id」的平台任务。

    崩溃窗口：``create_and_schedule_tool_task`` 已 commit 出 Task，但本进程在把
    ``task_id`` 写回会话状态前退出。租约过期后的推进者如果直接重提，就会为同
    一步再建一条任务、白跑一份算力。提交时已把 claim / session 写进
    ``Task.extra_data``，这里先在 SQL 侧按 claim 过滤，再在 Python 侧做精确
    的 dict 比对；不加条数上限，避免项目历史任务很多时漏掉较早的一条。
    """
    if not project_id or not claim_id:
        return None
    rows = (
        (
            await db.execute(
                select(Task)
                .where(
                    Task.project_id == str(project_id),
                    cast(Task.extra_data, String).contains(str(claim_id)),
                )
                .order_by(Task.created_at.desc())
            )
        )
        .scalars()
        .all()
    )
    for task in rows:
        extra = task.extra_data if isinstance(task.extra_data, dict) else None
        if not extra:
            continue
        if str(extra.get("agent_dispatch_claim_id") or "") != str(claim_id):
            continue
        bound_session = str(extra.get("agent_session_id") or "")
        if bound_session and bound_session != str(session_id):
            continue
        return task
    return None


async def _load_locked_session(db: AsyncSession, session_id: str) -> AgentSession | None:
    """重新取行锁，并强制从数据库刷新，避免 create_and_schedule 内部 commit 后读到旧对象。

    这里刻意不使用 ``db.expire_all()``：它会把调用方持有的真实 ``User`` /
    ``Task`` 一并置过期，之后访问属性会触发隐式异步懒加载并抛
    ``MissingGreenlet``。``populate_existing=True`` 只刷新本次查询的会话行。
    """
    result = await db.execute(
        select(AgentSession)
        .where(AgentSession.id == session_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    return result.scalars().first()


async def _resolve_actor(
    db: AsyncSession,
    session_row: AgentSession,
    plan: dict[str, Any] | None,
) -> Any:
    """加载真实操作人（审批/重跑者）并重新校验项目执行权限。"""
    from app.models.users import User

    actor_id = str((plan or {}).get("actor_user_id") or session_row.user_id)
    actor = await db.get(User, actor_id)
    if actor is None:
        raise EngineError("操作人不存在", status_code=403)
    await require_project_role(
        db,
        project_id=str(session_row.project_id),
        user=actor,
        allowed_roles=WRITE_ROLES,
    )
    return actor


def _as_iso(value: Any) -> str | None:
    if value is None:
        return None
    if hasattr(value, "isoformat"):
        try:
            return value.isoformat()
        except Exception:  # noqa: BLE001
            return str(value)
    text = str(value).strip()
    return text or None


def _duration_seconds(started: Any, finished: Any) -> float | None:
    if not started or not finished:
        return None
    try:
        start_dt = started if isinstance(started, datetime) else datetime.fromisoformat(str(started))
        finish_dt = finished if isinstance(finished, datetime) else datetime.fromisoformat(str(finished))
        if start_dt.tzinfo is None and finish_dt.tzinfo is not None:
            start_dt = start_dt.replace(tzinfo=finish_dt.tzinfo)
        if finish_dt.tzinfo is None and start_dt.tzinfo is not None:
            finish_dt = finish_dt.replace(tzinfo=start_dt.tzinfo)
        return round(max(0.0, (finish_dt - start_dt).total_seconds()), 1)
    except (TypeError, ValueError):
        return None


def _stage_of(step: dict[str, Any]) -> str:
    """按工具 slug 推断步骤所属阶段（计划不再固定四段，key 由模型自拟）。"""
    explicit = str(step.get("stage") or "")
    if explicit and explicit != "other":
        return explicit
    slug = str(step.get("tool_slug") or "")
    if slug.startswith("boltz2-structure") or "structure-prediction" in slug:
        return "structure"
    if slug.startswith("boltz2-affinity") or slug.startswith("msign") or "affinity" in slug:
        return "affinity"
    if "pocket-prediction" in slug:
        return "pocket"
    if "ligand-generation" in slug:
        return "generation"
    if slug.startswith("molp-pc") or "admet" in slug or "property-prediction" in slug:
        return "admet"
    if "docking" in slug or "vina" in slug:
        return "docking"
    return "other"


def _task_status(task: Task) -> str:
    raw = getattr(task.status, "value", task.status)
    return str(raw or "").upper()


def _active_plan(state: dict[str, Any]) -> dict[str, Any] | None:
    plans = state.get("plans") or []
    if not isinstance(plans, list) or not plans:
        return None
    active_id = state.get("active_plan_id")
    for plan in plans:
        if isinstance(plan, dict) and plan.get("id") == active_id:
            return plan
    return plans[0] if isinstance(plans[0], dict) else None


def _sync_plan_mirror(state: dict[str, Any], plan: dict[str, Any]) -> None:
    """把活跃计划的关键字段回写到拓扑兼容字段。"""
    state["steps"] = plan.get("steps") or []
    state["intent"] = plan.get("intent") or ""
    state["narrative"] = plan.get("narrative") or ""
    state["approved"] = bool(plan.get("approved"))
    state["protein_id"] = plan.get("protein_id")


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


_GENERIC_PROTEIN_TOKENS = {
    "domain",
    "kinase",
    "protein",
    "structure",
    "pdb",
    "cif",
}


def _extract_file_id(urn: Any) -> str | None:
    text = str(urn or "").strip()
    if not text:
        return None
    if text.startswith("file:"):
        text = text[5:].strip()
    return text or None


def _protein_match_tokens(target: Any, protein: Any) -> list[str]:
    raw_tokens: list[str] = []
    if target is not None:
        for field in (getattr(target, "gene_name", None), getattr(target, "uniprot_id", None)):
            if field:
                raw_tokens.extend(re.findall(r"[A-Za-z0-9_-]+", str(field)))
        target_name = getattr(target, "name", None)
        if target_name:
            raw_tokens.extend(re.findall(r"[A-Za-z0-9]+|[\u4e00-\u9fff]+", str(target_name)))
    protein_name = getattr(protein, "name", None) if protein is not None else None
    if protein_name:
        alnum = re.findall(r"[A-Za-z0-9]+", str(protein_name))
        if alnum:
            raw_tokens.append(alnum[0])
    seen: set[str] = set()
    tokens: list[str] = []
    for item in raw_tokens:
        tok = item.strip().lower()
        if len(tok) < 2 or tok.isdigit() or tok in _GENERIC_PROTEIN_TOKENS or tok in seen:
            continue
        seen.add(tok)
        tokens.append(tok)
    return tokens


async def _match_protein_structure_version(
    db: AsyncSession,
    *,
    project_id: str,
    protein_id: str | None,
    candidates: list[tuple[Any, Any]],
) -> str:
    """从项目 ``protein_structure@1`` 候选中挑选最匹配目标蛋白的 ArtifactVersion id。"""
    if not protein_id:
        return str(candidates[0][1].id)

    from app.models.artifacts import ArtifactVersionFile
    from app.models.targets import Protein, ProteinStructure, Target

    protein = await db.get(Protein, str(protein_id))
    target = (
        await db.get(Target, str(protein.target_id))
        if protein is not None and getattr(protein, "target_id", None)
        else None
    )
    ps_rows = (
        (
            await db.execute(
                select(ProteinStructure)
                .where(ProteinStructure.protein_id == str(protein_id))
                .order_by(ProteinStructure.created_at.desc())
            )
        )
        .scalars()
        .all()
    )

    # 1. ProteinStructure 直接关联的 file / task / sha256 命中。
    if ps_rows:
        cand_vids = [str(ver.id) for _, ver in candidates]
        rank_by_vid = {vid: idx for idx, vid in enumerate(cand_vids)}
        avf_rows = (
            (
                await db.execute(
                    select(ArtifactVersionFile).where(
                        ArtifactVersionFile.artifact_version_id.in_(cand_vids)
                    )
                )
            )
            .scalars()
            .all()
        )
        file_to_vid: dict[str, str] = {}
        for avf in sorted(
            avf_rows, key=lambda item: rank_by_vid.get(str(item.artifact_version_id), 999999)
        ):
            fid = str(avf.file_id)
            if fid not in file_to_vid:
                file_to_vid[fid] = str(avf.artifact_version_id)

        for ps in ps_rows:
            for urn in (ps.prepared_urn, ps.structure_urn):
                fid = _extract_file_id(urn)
                if fid and fid in file_to_vid:
                    return file_to_vid[fid]
            if ps.task_id:
                for art, ver in candidates:
                    ver_tid = ver.source_task_id or art.source_task_id
                    if ver_tid and str(ver_tid) == str(ps.task_id):
                        return str(ver.id)
            if ps.sha256:
                for _, ver in candidates:
                    if ver.sha256 and str(ver.sha256) == str(ps.sha256):
                        return str(ver.id)

    # 2. 产生结构产物的任务序列精确匹配。
    seq = (protein.sequence or "").strip() if protein is not None else ""
    if seq:
        task_ids = list(
            {
                str(tid)
                for art, ver in candidates
                if (tid := (ver.source_task_id or art.source_task_id))
            }
        )
        if task_ids:
            rows = (
                await db.execute(
                    select(Task.id, TaskInput.params)
                    .join(TaskInput, TaskInput.task_id == Task.id)
                    .where(
                        Task.id.in_(task_ids),
                        Task.project_id == str(project_id),
                    )
                )
            ).all()
            params_by_task_id = {
                str(tid): params for tid, params in rows if isinstance(params, dict)
            }
            for art, ver in candidates:
                tid = str((ver.source_task_id or art.source_task_id) or "")
                params = params_by_task_id.get(tid)
                if params and str(params.get("sequence") or "").strip() == seq:
                    return str(ver.id)

    # 3. 靶点/蛋白关键词匹配产物名或文件名（避免选到同项目其它蛋白如 stat6.pdb）。
    tokens = _protein_match_tokens(target, protein)
    if tokens:
        for art, ver in candidates:
            haystack = f"{art.name or ''} {ver.filename or ''}".lower()
            if any(token in haystack for token in tokens):
                return str(ver.id)

    # 4. 兜底取最新可用的 protein_structure@1 版本。
    return str(candidates[0][1].id)


async def _resolve_project_fallback_versions(
    db: AsyncSession,
    *,
    project_id: str,
    protein_id: str | None,
    needed_types: set[str],
) -> dict[str, str]:
    """当方案从中间步骤起跑时，从项目已有标准产物中解析兜底 ArtifactVersion id。"""
    if not project_id or not needed_types:
        return {}

    from app.models.artifacts import Artifact, ArtifactVersion

    rows = (
        await db.execute(
            select(Artifact, ArtifactVersion)
            .join(ArtifactVersion, ArtifactVersion.artifact_id == Artifact.id)
            .where(
                Artifact.project_id == str(project_id),
                Artifact.standard_type.isnot(None),
                ArtifactVersion.status == "available",
            )
            .order_by(ArtifactVersion.created_at.desc(), ArtifactVersion.version.desc())
        )
    ).all()

    now = _naive_utc(utcnow())
    candidates_by_type: dict[str, list[tuple[Artifact, ArtifactVersion]]] = {}
    for artifact, version in rows:
        if version.expires_at is not None:
            exp = _naive_utc(version.expires_at)
            if exp is not None and now is not None and exp <= now:
                continue
        type_key = f"{artifact.standard_type}@{artifact.standard_version or 1}"
        if type_key not in needed_types:
            continue
        candidates_by_type.setdefault(type_key, []).append((artifact, version))

    resolved: dict[str, str] = {}
    for type_key, items in candidates_by_type.items():
        if not items:
            continue
        if type_key == "protein_structure@1":
            resolved[type_key] = await _match_protein_structure_version(
                db,
                project_id=str(project_id),
                protein_id=protein_id,
                candidates=items,
            )
        else:
            preferred = next(
                (
                    ver
                    for art, ver in items
                    if art.latest_version_id and str(ver.id) == str(art.latest_version_id)
                ),
                items[0][1],
            )
            resolved[type_key] = str(preferred.id)
    return resolved


def _naive_utc(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    if value.tzinfo is not None:
        return value.astimezone(timezone.utc).replace(tzinfo=None)
    return value


async def validate_pinned_versions(
    db: AsyncSession,
    project_id: str,
    pinned_versions: dict[str, Any],
) -> str | None:
    """校验重跑方案钉住的上游产物版本；任一不可用即返回统一错误文案。

    校验口径与产物接口一致：版本存在、属于当前项目、``status == available``
    且未过期。校验失败时调用方必须显式失败，绝不能静默改用「项目里最新的
    同类产物」——那会把用户重跑的结果绑定到另一轮实验的输入上。
    """
    from app.models.artifacts import Artifact, ArtifactVersion

    if not isinstance(pinned_versions, dict) or not pinned_versions:
        return None
    for version_id in pinned_versions.values():
        cleaned = str(version_id or "").strip()
        if not cleaned:
            return "重跑绑定的上游产物版本不可用或已过期，请重新选择或重建工作流"
        pair = (
            await db.execute(
                select(ArtifactVersion, Artifact)
                .join(Artifact, ArtifactVersion.artifact_id == Artifact.id)
                .where(
                    ArtifactVersion.id == cleaned,
                    Artifact.project_id == str(project_id),
                )
            )
        ).first()
        if pair is None:
            return "重跑绑定的上游产物版本不可用或已过期，请重新选择或重建工作流"
        version, artifact = pair
        if str(version.status or "") != "available":
            return "重跑绑定的上游产物版本不可用或已过期，请重新选择或重建工作流"
        if str(version.artifact_id) != str(artifact.id):
            return "重跑绑定的上游产物版本不可用或已过期，请重新选择或重建工作流"
        expires_at = _naive_utc(version.expires_at)
        if expires_at is not None and expires_at <= _naive_utc(utcnow()):
            return "重跑绑定的上游产物版本不可用或已过期，请重新选择或重建工作流"
    return None


def _bind_inputs(
    tool: Tool,
    available: dict[str, str],
    *,
    fallback: dict[str, str] | None = None,
    params: dict[str, Any] | None = None,
) -> tuple[dict[str, str], list[str]]:
    manifest = _tool_manifest(tool)
    artifacts = manifest.get("artifacts") or {}
    bindings: dict[str, str] = {}
    missing: list[str] = []
    has_manual_center = bool(params) and any(
        params.get(key) is not None for key in ("center_x", "center_y", "center_z")
    )
    for item in artifacts.get("inputs") or []:
        name = item.get("name")
        type_key = str(item.get("type") or "")
        required = bool(item.get("required"))
        if not name:
            continue
        version_id = available.get(type_key)
        if not version_id and fallback:
            if required or (type_key == "binding_pocket@1" and not has_manual_center):
                version_id = fallback.get(type_key)
        if version_id:
            bindings[name] = version_id
        elif required:
            missing.append(f"{name}({type_key})")
    return bindings, missing


async def submit_step(
    db: AsyncSession,
    *,
    session_row: AgentSession,
    user=None,
    step: dict[str, Any],
    available: dict[str, str],
    actor_user_id: str | None = None,
) -> Task | None:
    """把一步提交成平台任务；失败时把错误写回 step（调用方负责重新加锁落库）。

    真正提交人取计划里的 ``actor_user_id``（审批/重跑者），而不是会话创建者；
    提交前重新校验其项目执行权限，避免「会话创建者已被移出项目但审批人仍能借
    旧会话提任务」。返回平台 Task，调用方必须在提交后重新取行锁校验 claim。
    """
    from app.models.users import User

    actor_id = str(actor_user_id or (session_row.state or {}).get("actor_user_id") or session_row.user_id)
    actor = await db.get(User, actor_id)
    if actor is None:
        step.update(status="failed", error="操作人不存在")
        return None
    try:
        await require_project_role(
            db,
            project_id=str(session_row.project_id),
            user=actor,
            allowed_roles=WRITE_ROLES,
        )
    except HTTPException:
        step.update(status="failed", error="当前操作人没有该项目的执行权限")
        return None

    tool = await load_tool(db, step["tool_slug"])
    if tool is None:
        step.update(status="failed", error=f"工具不存在: {step['tool_slug']}")
        return None

    agent_state = session_row.state if isinstance(session_row.state, dict) else {}
    plan_id = str(agent_state.get("active_plan_id") or "")
    active_plan_dict = next(
        (
            item
            for item in (agent_state.get("plans") or [])
            if isinstance(item, dict) and str(item.get("id") or "") == plan_id
        ),
        None,
    )
    protein_id = (
        active_plan_dict.get("protein_id")
        if isinstance(active_plan_dict, dict) and "protein_id" in active_plan_dict
        else agent_state.get("protein_id")
    )

    # 参数已在审批/PATCH/重跑时按真实 schema 校验过；这里原样提交，
    # 不再静默过滤（只有 LLM 输出的 ``plan._clean_steps`` 允许过滤）。
    params = dict(step.get("params") or {})
    retry_source = (
        active_plan_dict.get("retry_source")
        if isinstance(active_plan_dict, dict)
        else None
    )
    pinned_versions = (
        retry_source.get("pinned_versions")
        if isinstance(retry_source, dict)
        else None
    )
    if isinstance(pinned_versions, dict) and pinned_versions:
        pinned_error = await validate_pinned_versions(
            db, str(session_row.project_id), pinned_versions
        )
        if pinned_error:
            step.update(status="failed", error=pinned_error)
            return None
        # 钉住的版本作为初始可用基线；本方案中真实执行产出的同名类型在
        # ``available`` 里，会覆盖基线，保证下游仍用本轮新产物。
        available = {
            **{str(k): str(v) for k, v in pinned_versions.items() if v},
            **{str(k): str(v) for k, v in available.items() if v},
        }
    bindings, missing = _bind_inputs(tool, available, params=params)
    manifest = _tool_manifest(tool)
    manifest_inputs = (manifest.get("artifacts") or {}).get("inputs") or []
    has_manual_center = any(
        params.get(key) is not None for key in ("center_x", "center_y", "center_z")
    )
    needed_fallback_types: set[str] = set()
    for item in manifest_inputs:
        if not isinstance(item, dict):
            continue
        type_key = str(item.get("type") or "")
        if not item.get("name") or not type_key or available.get(type_key):
            continue
        if item.get("required") or (type_key == "binding_pocket@1" and not has_manual_center):
            needed_fallback_types.add(type_key)
    if needed_fallback_types:
        fallback = await _resolve_project_fallback_versions(
            db,
            project_id=str(session_row.project_id),
            protein_id=str(protein_id) if protein_id else None,
            needed_types=needed_fallback_types,
        )
        if fallback:
            bindings, missing = _bind_inputs(tool, available, fallback=fallback, params=params)
    if missing:
        step.update(status="failed", error=f"缺少必需输入产物: {', '.join(missing)}")
        return None

    schema_required = list((manifest.get("parameters_schema") or {}).get("required") or [])
    if "sequence" in schema_required and not params.get("sequence"):
        sequence = None
        if protein_id:
            from app.agent.context import protein_sequence

            sequence = await protein_sequence(db, str(protein_id))
        if not sequence:
            step.update(status="failed", error="项目内没有可用的蛋白序列")
            return None
        params["sequence"] = sequence
        params.setdefault("name", "agent_target")

    task_data = TaskCreate(
        name=f"智能体 · {step['title']}",
        project_id=str(session_row.project_id),
        tool_id=str(tool.id),
        params=params,
        input_bindings=bindings,
    )
    # 把 dispatch claim 写进任务元数据：若本进程在回填 task_id 前退出，租约
    # 过期后的推进者可以按 claim 找回这条任务，而不是重提第二条。
    run_generation = 0
    for plan_item in agent_state.get("plans") or []:
        if not isinstance(plan_item, dict):
            continue
        if str(plan_item.get("id") or "") == plan_id:
            run_generation = int(plan_item.get("run_generation") or 0)
            break
    agent_meta = {
        "agent_dispatch_claim_id": str(step.get("dispatch_claim_id") or ""),
        "agent_session_id": str(session_row.id),
        "agent_plan_id": plan_id,
        "agent_step_key": str(step.get("key") or ""),
        "agent_run_generation": run_generation,
    }
    submit_kwargs: dict[str, Any] = {
        "db": db,
        "current_user": actor,
        "task_data": task_data,
    }
    # 测试替身可能不接受 extra_data；真实实现必须收到 claim 元数据。
    try:
        accepts_extra_data = "extra_data" in inspect.signature(
            create_and_schedule_tool_task
        ).parameters
    except (TypeError, ValueError):
        accepts_extra_data = False
    if accepts_extra_data:
        submit_kwargs["extra_data"] = agent_meta
    try:
        return await create_and_schedule_tool_task(**submit_kwargs)
    except Exception as exc:  # noqa: BLE001 - 建任务失败要回写，不能卡死会话
        logger.exception("智能体提交任务失败: %s", step["tool_slug"])
        step.update(status="failed", error=f"任务提交失败: {str(exc)[:400]}")
        return None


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


def _has_unterminated_quote(text: str) -> bool:
    """判断 CSV 文本末尾是否有未闭合的引号（``""`` 转义不计入）。"""
    in_quotes = False
    index = 0
    length = len(text)
    while index < length:
        char = text[index]
        if char == '"':
            if in_quotes and index + 1 < length and text[index + 1] == '"':
                index += 2
                continue
            in_quotes = not in_quotes
        index += 1
    return in_quotes


async def _read_table(
    db: AsyncSession, version_id: str, max_rows: int = 50
) -> tuple[list[str], list[list[str]], int, bool]:
    """读取表格产物，返回 ``(header, 预览行, 真实总数据行数, 是否被截断)``。

    大文件不能整体 ``download`` 进内存：按块累积并设置总字节上限。解析必须对
    「完整文本」用 ``csv.reader``，不能按 ``\\n`` 切行——带引号的单元格里可以
    包含换行（SMILES/备注常见），按行切会把一行拆成多行、把总行数算错。
    超过上限时 ``truncated=True``，此时 ``total_rows`` 只是「已扫描到的行数」，
    调用方不得把它当作准确总数展示。
    """
    from app.models.artifacts import ArtifactVersion
    from app.storage.factory import get_storage_backend

    version = await db.get(ArtifactVersion, version_id)
    if version is None:
        return [], [], 0, False
    backend = get_storage_backend()
    header: list[str] = []
    body: list[list[str]] = []
    total_rows = 0
    chunks: list[str] = []
    first_text = ""
    bytes_read = 0
    truncated = False
    decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")

    try:
        stream = backend.open_stream(version.storage_key, chunk_size=64 * 1024)
        async for chunk in stream:
            if not isinstance(chunk, (bytes, bytearray)):
                continue
            bytes_read += len(chunk)
            if bytes_read > MAX_TABLE_BYTES:
                logger.warning("产物表格超过读取上限，已截断: %s", version.storage_key)
                truncated = True
                break
            # 中文等多字节字符可能跨 64KB chunk 边界：按 chunk 独立 decode 会在
            # 边界产生替换字符，导致列名/分子名损坏。用增量解码器跨块续接。
            text = decoder.decode(bytes(chunk))
            if not first_text:
                first_text = text
            chunks.append(text)
        text = decoder.decode(b"", final=True)
        if text:
            if not first_text:
                first_text = text
            chunks.append(text)
    except Exception:  # noqa: BLE001 - 展示用，读不到就给空表
        logger.warning("读取产物文件失败: %s", version.storage_key, exc_info=True)
        return [], [], 0, False

    text = "".join(chunks)
    if truncated and text and not text.endswith(("\n", "\r")):
        # 字节上限可能正好切在一行中间：残行必须丢弃，否则它会被当成一条
        # 完整记录计入 total_rows / 预览表。
        text = text.rsplit("\n", 1)[0]
    if not text.strip():
        return [], [], 0, truncated
    delimiter = "\t" if first_text.count("\t") > first_text.count(",") else ","
    try:
        reader = csv.reader(io.StringIO(text), delimiter=delimiter)
        last_parsed_counted = False
        last_parsed_in_body = False
        for parsed in reader:
            last_parsed_counted = False
            last_parsed_in_body = False
            if not parsed or all(not str(cell).strip() for cell in parsed):
                continue
            if not header:
                header = [str(cell).strip() for cell in parsed]
                continue
            total_rows += 1
            last_parsed_counted = True
            if len(body) < max_rows:
                body.append([str(cell).strip() for cell in parsed])
                last_parsed_in_body = True
    except (csv.Error, ValueError):
        # 解析中断时 ``total_rows`` 只是已读到的行数，不能再当作准确总数。
        # 异常发生在产出「下一条」残缺/超长字段时，上一条完整记录仍在
        # ``body`` / ``total_rows`` 里；必须复位末条标记，避免下面的截断
        # 收尾把它误减或误删。
        logger.warning("解析产物表格失败: %s", version.storage_key, exc_info=True)
        truncated = True
        last_parsed_counted = False
        last_parsed_in_body = False
    if truncated and _has_unterminated_quote(text):
        # 字节上限可能正好切在带引号的多行单元格中间：此时按 ``\n`` 回退仍会
        # 留下一个「看起来完整、实际是半条」的记录，csv.reader 不会报错。
        # 只丢弃「最后一条确实被计入」的记录：超过 max_rows 时预览里没有它，
        # 不能误 pop 第 max_rows 条完整行；空白残行被 continue 跳过时没有计入，
        # 也不能误减前面完整记录的 total_rows。``truncated`` 始终为 True。
        if last_parsed_counted and total_rows > 0:
            total_rows -= 1
        if last_parsed_in_body and body:
            body.pop()
    return header, body, total_rows, truncated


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

_MOLECULE_KEEP_HINTS = (
    "smiles",
    "score",
    "qed",
    "sa",
    "mw",
    "molecular_weight",
    "logp",
    "logP",
    "affinity",
    "docking",
    "confidence",
    "rmsd",
    "name",
)


def _localize(label: str) -> str:
    return METRIC_LABELS.get(label, label)


def _molecule_table(header: list[str], body: list[list[str]]) -> tuple[list[str], list[list[str]]]:
    """分子表：保留 SMILES + 评分/QED/SA/MW/LogP 等关键列，最多 8 列、50 行。"""
    smiles_index = next(
        (index for index, name in enumerate(header) if "smiles" in name.lower()), None
    )
    if smiles_index is None:
        return header[:8], body
    keep_indexes = [smiles_index]
    for index, name in enumerate(header):
        if index == smiles_index:
            continue
        lowered = name.lower()
        if any(hint.lower() in lowered for hint in _MOLECULE_KEEP_HINTS):
            keep_indexes.append(index)
        if len(keep_indexes) >= 7:
            break
    columns = ["#", *[header[index] for index in keep_indexes]]
    rows = []
    for row_no, row in enumerate(body, start=1):
        rows.append(
            [f"{row_no}", *[row[index] if index < len(row) else "" for index in keep_indexes]]
        )
    return columns, rows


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
            table = await _read_table(db, table_output.version_id, max_rows=50)
            # 兼容测试/旧存储实现可能返回二元组或三元组。
            if len(table) == 4:
                header, body, total_rows, truncated = table
            elif len(table) == 3:
                header, body, total_rows = table
                truncated = False
            else:
                header, body = table
                total_rows = len(body) if len(table) > 1 else 0
                truncated = False
            if header:
                # 截断时 ``total_rows`` 只是已扫描行数，不能当作准确总数；
                # 此时更可信的是工具自己上报的 metrics（如 generated_count）。
                count = total_rows if total_rows > 0 else len(body)
                if kind == "properties":
                    keep = min(12, len(header))
                    summary["columns"] = header[:keep]
                    summary["rows"] = [row[:keep] for row in body]
                    if not truncated:
                        metrics.append({"label": "预测分子数", "value": str(count)})
                else:
                    columns, rows = _molecule_table(header, body)
                    summary["columns"] = columns
                    summary["rows"] = rows
                    if not truncated:
                        metrics.append({"label": "分子数", "value": str(count)})
                if truncated:
                    summary["total_rows_truncated"] = True
                    summary["scanned_rows"] = count
                else:
                    summary["total_rows"] = count
                summary["preview_row_count"] = len(body)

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
    if kind == "pocket":
        pocket = next(
            (output for output in outputs if output.standard_type == "binding_pocket"), None
        )
        if pocket is not None:
            summary["download_url"] = f"/api/v1/artifacts/versions/{pocket.version_id}/download"
    if outputs:
        # 步骤事件带上产物 id，前端/工具轨迹可据此精确跳转到结果页的具体产物。
        # 真实 ORM 行带全部字段；单元测试的轻量输出对象可能只有 version_id，
        # 因此按字段存在性裁剪，避免把摘要函数绑死在完整模型上。
        artifact_refs: list[dict[str, Any]] = []
        for output in outputs[:8]:
            artifact_id = getattr(output, "artifact_id", None)
            version_id = getattr(output, "version_id", None)
            item: dict[str, Any] = {
                "version_id": str(version_id) if version_id else None,
                "artifact_type": getattr(output, "artifact_type", None),
                "version": getattr(output, "version", None),
            }
            if artifact_id:
                item["artifact_id"] = str(artifact_id)
            artifact_refs.append(item)
        summary["artifacts"] = artifact_refs
    return summary


def _step_event_payload(plan: dict[str, Any], step: dict[str, Any], index: int) -> dict[str, Any]:
    outputs = step.get("outputs") or {}
    return {
        "plan_id": plan.get("id"),
        "step_key": step.get("key"),
        "step_index": index,
        "total_steps": len(plan.get("steps") or []),
        "title": step.get("title") or "",
        "tool_name": step.get("tool_name") or step.get("tool_slug") or "",
        "stage": step.get("stage") or _stage_of(step),
        "status": step.get("status"),
        "metrics": outputs.get("metrics") or [],
        "duration_sec": step.get("duration_sec"),
        "error": step.get("error"),
        "task_id": step.get("task_id"),
        "result_page": outputs.get("result_page"),
    }


def _emit_milestones(
    db: AsyncSession, session_row: AgentSession, plan: dict[str, Any]
) -> datetime | None:
    """为首次进入 success/failed 的步骤写一条 kind=step_event 里程碑消息（幂等）。"""
    steps = plan.get("steps") or []
    base_ts = utcnow()
    emitted_count = 0
    last_ts: datetime | None = None
    for index, step in enumerate(steps, start=1):
        if step.get("status") not in {"success", "failed"}:
            continue
        if step.get("milestone_emitted"):
            continue
        step["milestone_emitted"] = True
        payload = _step_event_payload(plan, step, index)
        status_cn = "已完成" if step.get("status") == "success" else "执行失败"
        content = f"步骤 {index}/{len(steps)}「{step.get('title') or step.get('key')}」{status_cn}"
        metrics = payload.get("metrics") or []
        if metrics:
            content += "：" + "、".join(
                f"{item.get('label')}={item.get('value')}"
                for item in metrics
                if isinstance(item, dict) and item.get("label")
            )
        if payload.get("error"):
            content += f"（{payload['error']}）"
        ts = base_ts + timedelta(milliseconds=emitted_count)
        emitted_count += 1
        last_ts = ts
        db.add(
            AgentMessage(
                session_id=str(session_row.id),
                role="assistant",
                content=content,
                created_at=ts,
                updated_at=ts,
                meta={"kind": "step_event", "plan_id": plan.get("id"), "step_event": payload},
            )
        )
    return last_ts


def _handle_task_progress(step: dict[str, Any], task: Task) -> str:
    """根据平台任务状态更新 step，返回 running/success/failed/waiting 之一。"""
    task_status = _task_status(task)
    if task_status == "RUNNING":
        step.update(
            status="running",
            progress=float(task.progress or 0),
            message=task.progress_message,
        )
        return "running"
    if task_status in TERMINAL_OK:
        started = task.started_at or step.get("started_at")
        finished = task.finished_at or datetime.now(timezone.utc)
        step.update(
            status="success",
            progress=100,
            message="已完成",
            started_at=_as_iso(started) or step.get("started_at"),
            finished_at=_as_iso(finished),
            duration_sec=_duration_seconds(started, finished),
        )
        return "success"
    if task_status in TERMINAL_BAD:
        started = task.started_at or step.get("started_at")
        finished = task.finished_at or datetime.now(timezone.utc)
        step.update(
            status="failed",
            message=task_status,
            error=(task.error_message or f"任务结束状态 {task_status}")[:500],
            started_at=_as_iso(started) or step.get("started_at"),
            finished_at=_as_iso(finished),
            duration_sec=_duration_seconds(started, finished),
        )
        return "failed"
    step.update(status="waiting", message=task.progress_message or "排队中")
    return "waiting"


def _summary_placeholder(
    *,
    session_id: str,
    plan: dict[str, Any],
    model_id: str,
    run_generation: int,
    created_at: datetime | None = None,
) -> AgentMessage:
    now = _now_iso()
    extra_ts = (
        {"created_at": created_at, "updated_at": created_at}
        if created_at is not None
        else {}
    )
    return AgentMessage(
        session_id=session_id,
        role="assistant",
        content="",
        **extra_ts,
        meta={
            "kind": "summary",
            "streaming": True,
            "stopped": False,
            "plan_id": plan.get("id"),
            "model": model_id,
            "run_generation": run_generation,
            "thinking": {
                "status": "thinking",
                "started_at": now,
                "duration_ms": 0,
                "duration_sec": 0.0,
                "steps": [
                    {
                        "id": "context",
                        "label": "汇总全流程结果",
                        "detail": "",
                        "status": "running",
                    }
                ],
                "reasoning": "",
            },
            "suggestions": [],
            "issues": [],
        },
    )


async def _finalize_plan_state(
    db: AsyncSession,
    row: AgentSession,
    state: dict[str, Any],
    plan: dict[str, Any],
) -> tuple[bool, tuple[str, str, str, int, str] | None]:
    """把计划/会话状态落到终态或运行态，并在同一事务里创建 summary 占位。

    返回 ``(是否仍在运行, summary 调度参数)``。summary 参数只在本次首次创建
    占位消息时返回，调用方必须在 commit 之后才调度后台生成。
    """
    active_steps = plan.get("steps") or []
    statuses = [step.get("status") for step in active_steps]
    running = False
    if any(s == "failed" for s in statuses):
        for step in active_steps:
            if step.get("status") in NON_RUNNING_STATUSES and step.get("enabled") is not False:
                step.update(status="skipped", message="上游步骤失败，已跳过")
        plan["status"] = "failed"
        row.status = "failed"
    elif statuses and all(s in {"success", "skipped"} for s in statuses) and any(
        s == "success" for s in statuses
    ):
        plan["status"] = "success"
        row.status = "success"
    elif any(s in NON_RUNNING_STATUSES for s in statuses):
        plan["status"] = "running"
        row.status = "running"
        running = True
    elif statuses and all(s in {"success", "skipped"} for s in statuses):
        # 一步都没成功（例如全部被用户禁用），按失败收尾，避免卡在 running。
        plan["status"] = "failed"
        row.status = "failed"

    last_milestone_ts = _emit_milestones(db, row, plan)
    _sync_plan_mirror(state, plan)

    summary_trigger: tuple[str, str, str, int, str] | None = None
    if plan.get("status") in {"success", "failed"}:
        run_generation = int(plan.get("run_generation") or 0)
        has_success = any(status == "success" for status in statuses)
        existing_message_id = str(plan.get("summary_message_id") or "")
        needs_summary = (
            has_success
            and (
                int(plan.get("summary_generation") or 0) != run_generation
                or not existing_message_id
            )
        )
        if needs_summary:
            model_id = str(state.get("model") or "")
            if not model_id:
                from app.agent import llm

                model_id = llm.llm_settings()["model"]
            summary_ts = utcnow()
            if last_milestone_ts is not None and summary_ts <= last_milestone_ts:
                summary_ts = last_milestone_ts + timedelta(milliseconds=1)
            message = _summary_placeholder(
                session_id=str(row.id),
                plan=plan,
                model_id=model_id,
                run_generation=run_generation,
                created_at=summary_ts,
            )
            db.add(message)
            await db.flush()
            plan["summary_generated"] = True
            plan["summary_generation"] = run_generation
            plan["summary_message_id"] = str(message.id)
            summary_trigger = (
                str(row.id),
                str(plan.get("id")),
                str(message.id),
                run_generation,
                model_id,
            )

    _bump_revision(state)
    state["plans"] = state.get("plans") or []
    state["active_plan_id"] = plan.get("id")
    row.state = state
    flag_modified(row, "state")
    await db.commit()
    return running, summary_trigger


def _schedule_summary(trigger: tuple[str, str, str, int, str] | None) -> None:
    if trigger is None:
        return
    try:
        asyncio.get_running_loop()
        asyncio.create_task(generate_plan_summary(*trigger))
    except RuntimeError:
        logger.warning("没有运行中的事件循环，跳过自动总结调度: %s", trigger[0])


async def _cancel_task_best_effort(
    db: AsyncSession,
    task: Task | None,
    session_row: AgentSession | None,
    plan: dict[str, Any] | None,
    *,
    actor_user_id: str | None = None,
    project_id: str | None = None,
) -> None:
    """尽力回收孤儿任务；会话已被删除时用纯值兜底解析操作人。"""
    if task is None:
        return
    try:
        if session_row is not None:
            actor = await _resolve_actor(db, session_row, plan)
        else:
            from app.models.users import User

            actor = await db.get(User, str(actor_user_id or ""))
            if actor is None:
                logger.warning("孤儿任务回收失败：操作人不存在 %s", actor_user_id)
                return
            if project_id:
                await require_project_role(
                    db,
                    project_id=str(project_id),
                    user=actor,
                    allowed_roles=WRITE_ROLES,
                )
        await cancel_platform_task(
            db,
            task=task,
            current_user=actor,
            direct_runner=direct_task_runner,
        )
        await db.commit()
    except Exception:  # noqa: BLE001 - 回收孤儿任务失败只记录，不影响会话状态
        logger.exception("回收智能体孤儿任务失败: %s", getattr(task, "id", None))


async def advance_once(db: AsyncSession, session_id: str) -> bool:
    """推进一个会话；返回流程是否仍在进行。"""
    row = await _load_locked_session(db, session_id)
    if row is None or row.status in SESSION_TERMINAL:
        return False
    if row.status in {"awaiting_approval", "planning"}:
        return False

    # 深拷贝：JSON 列若共享嵌套对象，SQLAlchemy 会认为值没变而跳过 UPDATE，
    # 导致同一步被反复提交（已踩过，勿改回浅拷贝）。
    state = normalize_session_state(copy.deepcopy(row.state or {}), row.status)
    plan = _active_plan(state)
    if plan is None:
        return False
    steps = plan.get("steps") or []
    if not steps:
        return False

    produced: dict[str, str] = {}
    for step in steps:
        if step.get("status") == "success" and step.get("task_id"):
            produced.update(await produced_versions(db, step["task_id"]))

    running = False
    finalized = False
    for step in steps:
        if step.get("enabled") is False:
            if step.get("status") != "skipped":
                step.update(status="skipped", message="用户跳过此步骤")
            continue
        status = step.get("status")
        if status in {"success", "failed", "skipped"}:
            continue

        if status == "dispatching":
            if step.get("task_id"):
                # 已创建任务但还没回写 task_id 之前的崩溃残留：转入正常轮询。
                step["status"] = "waiting"
                status = "waiting"
            elif _dispatch_claim_expired(step):
                # 租约过期不代表任务没建出来：先按 claim 找回崩溃窗口里已经
                # commit 的 Task。命中就直接回填 task_id 转 waiting，绝不能再
                # 提交第二条任务；确实没有才允许回收重提。
                recovered = await _find_task_by_dispatch_claim(
                    db,
                    project_id=str(row.project_id),
                    claim_id=str(step.get("dispatch_claim_id") or ""),
                    session_id=str(row.id),
                )
                if recovered is not None:
                    step["task_id"] = str(recovered.id)
                    step["status"] = "waiting"
                    step["started_at"] = step.get("started_at") or _now_iso()
                    status = "waiting"
                else:
                    step["status"] = "pending"
                    status = "pending"
            else:
                # 其他推进者的提交仍在进行，不能重复建任务。
                running = True
                break

        if status in {"waiting", "running"}:
            task = None
            if step.get("task_id"):
                task = (
                    await db.execute(
                        select(Task)
                        .options(selectinload(Task.outputs))
                        .where(Task.id == step["task_id"])
                    )
                ).scalars().first()
            if task is None:
                step.update(
                    status="failed",
                    error="任务记录丢失",
                    finished_at=_now_iso(),
                )
                break

            outcome = _handle_task_progress(step, task)
            if outcome == "success":
                # Major 10：存储下载/CSV 解析必须在行锁外完成。先提交（释放锁），
                # 读完后重新加锁并校验 run_generation / 步骤状态，防止取消或重跑
                # 期间把旧结果写回新计划。
                run_generation = int(plan.get("run_generation") or 0)
                step_key = str(step.get("key") or "")
                await db.commit()
                summary = await summarize_step_outputs(db, task, step)
                # 行锁外读完产物后，Task 可能随会话刷新被过期；把判断所需字段
                # 先固化成纯值，重锁后绝不再碰 ORM 的隐式懒加载。
                task_snapshot = SimpleNamespace(
                    status=_task_status(task),
                    progress=task.progress,
                    progress_message=task.progress_message,
                    error_message=task.error_message,
                    started_at=task.started_at,
                    finished_at=task.finished_at,
                )
                row = await _load_locked_session(db, session_id)
                if row is None or row.status in SESSION_TERMINAL:
                    return False
                state = normalize_session_state(copy.deepcopy(row.state or {}), row.status)
                plan = _active_plan(state)
                if plan is None:
                    return False
                fresh_step = next(
                    (
                        item
                        for item in (plan.get("steps") or [])
                        if str(item.get("key") or "") == step_key
                    ),
                    None,
                )
                if (
                    fresh_step is None
                    or int(plan.get("run_generation") or 0) != run_generation
                    or fresh_step.get("status") not in {"waiting", "running", "success"}
                ):
                    # 会话/计划已取消或已换代：丢弃本次旧结果。
                    return False
                # 行锁外重读期间任务可能已再次变化；以最新 Task 状态为准落 success。
                if _handle_task_progress(fresh_step, task_snapshot) != "success":
                    return False
                fresh_step["outputs"] = summary
                fresh_step["summary_generation"] = run_generation
                running, trigger = await _finalize_plan_state(db, row, state, plan)
                _schedule_summary(trigger)
                logger.info("智能体推进: session=%s running=%s", session_id, running)
                return running

            if outcome in {"running", "waiting"}:
                running = True
            break

        # 待提交：先占位落库（含唯一 claim / attempt / 时间），再提交任务。
        claim_id = str(uuid.uuid4())
        attempt = int(step.get("attempt") or 0) + 1
        step.update(
            status="dispatching",
            message="正在派发平台任务...",
            error=None,
            dispatch_claim_id=claim_id,
            attempt=attempt,
            dispatch_claimed_at=_now_iso(),
        )
        _sync_plan_mirror(state, plan)
        _bump_revision(state)
        state["plans"] = state.get("plans") or []
        row.state = state
        flag_modified(row, "state")
        await db.commit()

        expected_generation = int(plan.get("run_generation") or 0)
        actor_id_for_submit = str(plan.get("actor_user_id") or row.user_id)
        try:
            submitted_task = await submit_step(
                db,
                session_row=row,
                step=step,
                available=produced,
                actor_user_id=actor_id_for_submit,
            )
            # submit_step 只在失败时改本地 step；保留错误给重新加锁后的落库。
            submit_error = step.get("error") if step.get("status") == "failed" else None
        except Exception as exc:  # noqa: BLE001 - 任何提交期异常都必须收敛为失败，防止卡在 dispatching
            logger.exception(
                "智能体步骤提交异常: session=%s step=%s", session_id, step.get("key")
            )
            await db.rollback()
            submitted_task = None
            submit_error = f"任务提交异常: {str(exc)[:400]}"

        # create_and_schedule_tool_task 内部 commit 会释放行锁；重新加锁前必须把
        # Task 上的字段读成纯值，避免之后 ORM 对象被刷新/过期时再触发懒加载。
        submitted_task_id = str(submitted_task.id) if submitted_task is not None else None
        submitted_task_project_id = (
            str(getattr(submitted_task, "project_id", "") or "")
            if submitted_task is not None
            else None
        )

        # 必须重新取锁并校验「会话未取消、计划仍是 running、步骤仍是同一个
        # dispatching claim」。
        row = await _load_locked_session(db, session_id)
        if row is None:
            # 提交期间会话被删除：新建的任务已成为孤儿，必须尽力回收，不能
            # 直接返回把它留在平台上白跑算力。
            await _cancel_task_best_effort(
                db,
                submitted_task,
                None,
                None,
                actor_user_id=actor_id_for_submit,
                project_id=submitted_task_project_id,
            )
            return False
        state = normalize_session_state(copy.deepcopy(row.state or {}), row.status)
        plan = _active_plan(state)
        if plan is None:
            return False
        fresh_step = next(
            (
                item
                for item in (plan.get("steps") or [])
                if str(item.get("key") or "") == step.get("key")
            ),
            None,
        )
        valid_claim = (
            row.status != "canceled"
            and plan.get("status") == "running"
            and int(plan.get("run_generation") or 0) == expected_generation
            and fresh_step is not None
            and fresh_step.get("status") == "dispatching"
            and str(fresh_step.get("dispatch_claim_id") or "") == claim_id
        )
        # 租约恢复者可能在本进程 submit 返回前，已经按 claim 找回了同一条任务
        # 并绑到 fresh_step 上。此时这张任务正是「本次 submit 建出来的那条」，
        # 取消它等于把一条已经在跑的任务杀掉，必须放行。
        already_bound_same_task = (
            fresh_step is not None
            and submitted_task_id is not None
            and str(fresh_step.get("task_id") or "") == str(submitted_task_id)
        )
        if not valid_claim:
            if already_bound_same_task:
                return plan.get("status") == "running"
            # submit 已经成功建出任务时，当前推进者已无权把它绑定到新状态，必须回收。
            await _cancel_task_best_effort(db, submitted_task, row, plan)
            return False

        if submitted_task is not None and submit_error is None:
            fresh_step.update(
                status="waiting",
                task_id=submitted_task_id,
                progress=0,
                message="已提交平台任务，等待调度",
                error=None,
                started_at=fresh_step.get("started_at") or _now_iso(),
            )
        else:
            fresh_step.update(
                status="failed",
                message=submit_error or "任务提交失败",
                error=submit_error or "任务提交失败",
                finished_at=_now_iso(),
            )
        running, trigger = await _finalize_plan_state(db, row, state, plan)
        _schedule_summary(trigger)
        finalized = True
        break

    if not finalized:
        # 失败/等待/无步骤可推进时也要统一收尾：落计划状态、写里程碑、
        # 在终态时原子创建 summary 占位消息。
        running, trigger = await _finalize_plan_state(db, row, state, plan)
        _schedule_summary(trigger)
    logger.info("智能体推进: session=%s running=%s", session_id, running)
    return running


async def retry_step_from(
    db: AsyncSession,
    session_id: str,
    plan_id: str,
    step_key: str,
    *,
    tool_slug: str | None = None,
    params: dict[str, Any] | None = None,
    actor_user_id: str | None = None,
) -> dict[str, Any]:
    """从指定步骤起重跑：保留目标步之前已成功步骤的产物，重置目标步及下游。"""
    row = await _load_locked_session(db, session_id)
    if row is None:
        raise EngineError("会话不存在", status_code=404)
    if row.status in {"planning", "running", "awaiting_approval"}:
        raise EngineError("当前会话仍在执行，请等待完成或先停止", status_code=409)

    state = normalize_session_state(copy.deepcopy(row.state or {}), row.status)
    plans = state.get("plans") or []
    plan = next((item for item in plans if item.get("id") == plan_id), None)
    if plan is None:
        raise EngineError("计划不存在", status_code=404)
    if any(
        item.get("id") != plan_id and item.get("status") == "running"
        for item in plans
        if isinstance(item, dict)
    ):
        raise EngineError("其他计划仍在执行，请先停止或等待完成", status_code=409)
    if plan.get("approved") is not True or plan.get("rejected") is True:
        raise EngineError("计划尚未审批通过，不能重跑", status_code=409)
    if plan.get("status") not in {"success", "failed", "canceled"}:
        raise EngineError("计划当前状态不允许重跑", status_code=409)

    steps = plan.get("steps") or []
    target_index = next(
        (index for index, step in enumerate(steps) if step.get("key") == step_key), None
    )
    if target_index is None:
        raise EngineError("步骤不存在", status_code=404)
    target = steps[target_index]
    if target.get("status") not in {"success", "failed", "canceled"}:
        raise EngineError("目标步骤当前状态不允许重跑", status_code=409)

    catalog = {item["slug"]: item for item in await _tool_catalog(db)}
    new_slug = str(tool_slug or target.get("tool_slug") or "")
    meta = catalog.get(new_slug)
    if meta is None:
        raise EngineError(f"工具不存在或不可用: {new_slug}", status_code=400)

    # 用户显式传入的参数原样保留，未知键交给统一 schema 校验返回 400。
    # 在这里静默过滤会让用户以为参数已生效，实际却悄悄丢失。
    if params is not None:
        target["params"] = dict(params)
    target["tool_slug"] = new_slug
    target["tool_name"] = meta.get("name") or new_slug
    target["stage"] = meta.get("stage") or _stage_of(target)
    target["inputs_types"] = [
        item.get("type") for item in (meta.get("inputs") or []) if isinstance(item, dict) and item.get("type")
    ]
    target["outputs_types"] = [
        item.get("type") for item in (meta.get("outputs") or []) if isinstance(item, dict) and item.get("type")
    ]

    # 统一计划/参数校验：PATCH、approve、retry 共用同一套 schema 校验。
    protein_ids = {str(item.get("id")) for item in (await _project_proteins(db, row.project_id))}
    retry_slugs = {
        str(step.get("tool_slug") or "")
        for step in (plan.get("steps") or [])
        if isinstance(step, dict) and str(step.get("tool_slug") or "").strip()
    }
    # 校验用真实工具版本的完整 schema，而不是目录里被截断到 20 个字段的副本。
    param_schemas = await load_parameter_schemas(db, retry_slugs)
    plan_errors = validate_plan_definition(
        plan,
        await _tool_catalog(db),
        protein_ids=protein_ids,
        param_schemas=param_schemas,
    )
    if plan_errors:
        raise EngineError("；".join(plan_errors), status_code=400)

    actor = None
    if actor_user_id:
        from app.models.users import User

        actor = await db.get(User, str(actor_user_id))
        if actor is None:
            raise EngineError("操作人不存在", status_code=403)
        await require_project_role(
            db,
            project_id=str(row.project_id),
            user=actor,
            allowed_roles=WRITE_ROLES,
        )
    else:
        actor = await _resolve_actor(db, row, plan)
    plan["actor_user_id"] = str(actor.id)

    run_generation = int(plan.get("run_generation") or 0) + 1
    for index in range(target_index, len(steps)):
        step = steps[index]
        if step.get("enabled") is False:
            step.update(status="skipped", message="用户跳过此步骤")
        else:
            step.update(status="pending", message="等待重跑")
        step.update(
            task_id=None,
            progress=0,
            outputs=None,
            error=None,
            started_at=None,
            finished_at=None,
            duration_sec=None,
            milestone_emitted=False,
            dispatch_claim_id=None,
            dispatch_claimed_at=None,
            attempt=0,
        )

    plan["summary_generated"] = False
    plan["summary_generation"] = None
    plan["summary_message_id"] = None
    plan["run_generation"] = run_generation
    plan["status"] = "running"
    plan["approved"] = True
    plan["rejected"] = False
    state["active_plan_id"] = plan_id
    state["approved"] = True
    _sync_plan_mirror(state, plan)
    state["plans"] = plans
    _bump_revision(state)
    row.state = state
    row.status = "running"
    flag_modified(row, "state")

    db.add(
        AgentMessage(
            session_id=str(row.id),
            role="assistant",
            content=(
                f"将从第 {target_index + 1} 步「{target.get('title') or target.get('key')}」开始重跑，"
                "之前已完成的步骤结果会保留。"
            ),
            meta={"kind": "text", "plan_id": plan_id, "run_generation": run_generation},
        )
    )
    await db.commit()
    return {
        "session_id": str(row.id),
        "plan_id": plan_id,
        "step_key": step_key,
        "run_generation": run_generation,
    }


async def _project_proteins(db: AsyncSession, project_id: Any) -> list[dict[str, Any]]:
    from app.models.targets import Protein, Target

    rows = await db.execute(
        select(Protein.id)
        .join(Target, Target.id == Protein.target_id)
        .where(Target.project_id == str(project_id))
    )
    return [{"id": str(item[0])} for item in rows.all()]


async def _tool_catalog(db: AsyncSession) -> list[dict[str, Any]]:
    from app.agent.context import build_tool_catalog

    return await build_tool_catalog(db)


def is_summary_active(message_id: str | None) -> bool:
    """本进程是否仍在生成指定 summary 消息（供 API 做崩溃残留自愈判定）。"""
    return bool(message_id) and str(message_id) in _active_summaries


async def _flush_summary_progress(
    *,
    session_id: str,
    plan_id: str,
    summary_message_id: str,
    run_generation: int,
    content: str,
    reasoning: str,
    started_at: datetime,
) -> bool:
    """节流写回总结进度；返回 True 表示该消息已被用户停止或已失效。"""
    from app.database.session import async_session_factory

    async with async_session_factory() as db:
        row = await _load_locked_session(db, session_id)
        if row is None:
            return True
        state = normalize_session_state(copy.deepcopy(row.state or {}), row.status)
        plan = next(
            (item for item in (state.get("plans") or []) if item.get("id") == plan_id), None
        )
        if (
            plan is None
            or int(plan.get("run_generation") or 0) != int(run_generation)
            or str(plan.get("summary_message_id") or "") != str(summary_message_id)
        ):
            return True
        message = await db.get(AgentMessage, summary_message_id)
        if message is None:
            return True
        meta = copy.deepcopy(message.meta or {})
        if meta.get("stopped") is True or meta.get("streaming") is False:
            return True
        thinking = meta.get("thinking") or {}
        duration_ms = int(
            (datetime.now(timezone.utc) - started_at).total_seconds() * 1000
        )
        thinking.update(
            status="thinking",
            reasoning=reasoning[-20000:],
            duration_ms=duration_ms,
            duration_sec=round(duration_ms / 1000, 1),
        )
        meta["thinking"] = thinking
        message.content = content
        message.meta = meta
        flag_modified(message, "meta")
        _bump_revision(state)
        row.state = state
        flag_modified(row, "state")
        await db.commit()
        return False


async def _finalize_summary_message(
    *,
    session_id: str,
    plan_id: str,
    summary_message_id: str,
    run_generation: int,
    content: str,
    reasoning: str,
    suggestions: list[str],
    started_at: datetime,
) -> None:
    """无论成功、异常还是取消，summary 消息都不能永久停留在 streaming。"""
    from app.database.session import async_session_factory

    async with async_session_factory() as db:
        row = await _load_locked_session(db, session_id)
        state = normalize_session_state(copy.deepcopy(row.state or {}), row.status) if row else None
        message = await db.get(AgentMessage, summary_message_id)
        if message is None:
            return
        meta = copy.deepcopy(message.meta or {})
        was_stopped = bool(meta.get("stopped"))
        thinking = meta.get("thinking") or {}
        duration_ms = int(
            (datetime.now(timezone.utc) - started_at).total_seconds() * 1000
        )
        thinking.update(
            status="done",
            duration_ms=duration_ms,
            duration_sec=round(duration_ms / 1000, 1),
            reasoning=reasoning[-20000:],
        )
        for step in thinking.get("steps") or []:
            if isinstance(step, dict):
                step["status"] = "done"
        meta["thinking"] = thinking
        meta["streaming"] = False
        meta["stopped"] = was_stopped
        meta["suggestions"] = suggestions
        meta["run_generation"] = int(run_generation)
        message.content = content or ("已停止生成。" if was_stopped else "全流程已完成。")
        message.meta = meta
        flag_modified(message, "meta")
        if row is not None and state is not None:
            _bump_revision(state)
            row.state = state
            flag_modified(row, "state")
        await db.commit()


async def generate_plan_summary(
    session_id: str,
    plan_id: str,
    summary_message_id: str,
    run_generation: int,
    model_id: str,
) -> None:
    """全流程完成后生成科研总结（流式更新预先创建的 summary 占位消息）。

    占位消息由 ``advance_once`` 在同一事务里创建，这里只负责填充内容；无论
    流式失败、抛异常还是被停止，``finally`` 都会把消息置为非 streaming 并
    递增会话 revision。
    """
    from app.agent import llm
    from app.agent.context import build_project_context
    from app.database.session import async_session_factory

    if not summary_message_id:
        return
    _active_summaries.add(str(summary_message_id))
    started = datetime.now(timezone.utc)
    prompt = ""
    try:
        async with async_session_factory() as db:
            row = await _load_locked_session(db, session_id)
            if row is None:
                _active_summaries.discard(str(summary_message_id))
                return
            state = normalize_session_state(copy.deepcopy(row.state or {}), row.status)
            plan = next(
                (item for item in (state.get("plans") or []) if item.get("id") == plan_id), None
            )
            if (
                plan is None
                or int(plan.get("run_generation") or 0) != int(run_generation)
                or str(plan.get("summary_message_id") or "") != str(summary_message_id)
            ):
                # 计划已换代/被重跑/占位消息已被替换：本次总结作废。必须先在
                # 锁内把僵尸占位消息的 streaming 收尾并落库，否则它会永远
                # 阻塞 SSE 退出。
                stale = await db.get(AgentMessage, summary_message_id)
                if stale is not None:
                    stale_meta = copy.deepcopy(stale.meta or {})
                    if stale_meta.get("streaming") or not stale_meta.get("stopped"):
                        stale_meta["streaming"] = False
                        stale_meta["stopped"] = True
                        stale_thinking = stale_meta.get("thinking")
                        if isinstance(stale_thinking, dict):
                            stale_thinking["status"] = "done"
                            for step in stale_thinking.get("steps") or []:
                                if isinstance(step, dict):
                                    step["status"] = "done"
                            stale_meta["thinking"] = stale_thinking
                        stale.meta = stale_meta
                        flag_modified(stale, "meta")
                        _bump_revision(state)
                        row.state = state
                        flag_modified(row, "state")
                        await db.commit()
                _active_summaries.discard(str(summary_message_id))
                return
            context = await build_project_context(db, str(row.project_id))
            results = describe_session_results(plan.get("steps") or [], max_rows=6)
            prompt = build_summary_prompt(context, plan, results)
            message = await db.get(AgentMessage, summary_message_id)
            if message is None:
                _active_summaries.discard(str(summary_message_id))
                return
            meta = copy.deepcopy(message.meta or {})
            meta["model"] = model_id
            thinking = meta.get("thinking") or {}
            thinking["started_at"] = started.isoformat()
            thinking["duration_ms"] = 0
            thinking["duration_sec"] = 0.0
            meta["thinking"] = thinking
            message.meta = meta
            flag_modified(message, "meta")
            _bump_revision(state)
            row.state = state
            flag_modified(row, "state")
            await db.commit()
    except Exception:  # noqa: BLE001 - 总结准备失败不能影响会话收尾
        logger.exception("科研总结准备失败: session=%s plan=%s", session_id, plan_id)
        await _finalize_summary_message(
            session_id=session_id,
            plan_id=plan_id,
            summary_message_id=summary_message_id,
            run_generation=run_generation,
            content="全流程已完成，但自动科研总结生成失败。请到各步骤结果页查看详细数据。",
            reasoning="",
            suggestions=[],
            started_at=started,
        )
        _active_summaries.discard(str(summary_message_id))
        return

    content = ""
    reasoning = ""
    suggestions: list[str] = []
    parser = StreamModeParser()
    last_flush = 0.0
    try:
        async for event in llm.chat_stream_events(prompt, model=model_id):
            if event["type"] == "stream_reset":
                # llm 层流中断后整轮重发：回退本轮累积，快照式写回不会产生重复正文。
                content = ""
                reasoning = ""
                parser = StreamModeParser()
                continue
            if event["type"] == "reasoning":
                reasoning += event["text"]
            else:
                visible = parser.feed(event["text"])
                if visible:
                    content += visible
            now = asyncio.get_running_loop().time()
            if now - last_flush >= 0.25:
                last_flush = now
                stopped = await _flush_summary_progress(
                    session_id=session_id,
                    plan_id=plan_id,
                    summary_message_id=summary_message_id,
                    run_generation=run_generation,
                    content=content,
                    reasoning=reasoning,
                    started_at=started,
                )
                if stopped:
                    return
        tail = parser.finish()
        if tail:
            content += tail
        suggestions = parser.suggestions
    except Exception:  # noqa: BLE001 - 网关失败时退回一次性调用
        logger.warning("科研总结流式失败，退回一次性生成", exc_info=True)
        try:
            text = await llm.chat(prompt, model=model_id)
            fallback_parser = StreamModeParser()
            content = fallback_parser.feed(text) + fallback_parser.finish()
            suggestions = fallback_parser.suggestions
        except Exception:  # noqa: BLE001
            content = content or "全流程已完成，但自动科研总结生成失败。请到各步骤结果页查看详细数据。"
    finally:
        try:
            await _finalize_summary_message(
                session_id=session_id,
                plan_id=plan_id,
                summary_message_id=summary_message_id,
                run_generation=run_generation,
                content=content,
                reasoning=reasoning,
                suggestions=suggestions,
                started_at=started,
            )
        except Exception:  # noqa: BLE001
            logger.exception("科研总结收尾失败: %s", summary_message_id)
        finally:
            _active_summaries.discard(str(summary_message_id))


async def _load_user(db: AsyncSession, user_id: str):
    from app.models.users import User

    return await db.get(User, user_id)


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
