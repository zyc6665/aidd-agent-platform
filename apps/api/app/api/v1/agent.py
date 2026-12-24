"""智能体（工作台）HTTP 接口。

与既有 API 保持同一套约定：JWT 鉴权、项目成员校验、``success_response`` 信封。

交互形态（与 WorkBuddy 一致）：
- 对话：``POST /agent/sessions/{id}/messages`` —— 模型判断是「聊天」还是「排方案」；
  管线完全异步，HTTP 在 100ms 内返回 ``mode="pending"``，前端靠 SSE 看流式增量；
- 审批：``POST /agent/sessions/{id}/approve`` —— 方案要人工确认后才提交真实任务；
- 流式：``GET /agent/sessions/{id}/events`` —— SSE 推送消息增量、Thinking 与步骤状态。

状态全部保存在既有 ``agent_sessions.state`` / ``agent_messages.meta`` JSON 列里，
零数据库迁移，并兼容只有 ``state.steps`` 的历史会话（自动合成为 plan_legacy_1）。
"""

from __future__ import annotations

import asyncio
import copy
import inspect
import json
import logging
import math
import re
import time
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import StreamingResponse
from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.attributes import flag_modified

from app.agent import audit as audit_mod, engine, harness, llm, plan as plan_mod, tools as tools_mod
from app.agent.context import (
    build_project_context,
    build_tool_catalog,
    load_parameter_schemas,
)
from app.agent.models import AgentMessage, AgentSession
from app.auth.dependencies import get_current_user, security
from app.common.responses import success_response
from app.common.time import utcnow
from app.database.session import async_session_factory, get_db
from app.models.projects import ProjectMember
from app.models.tasks import Task
from app.models.users import User
from app.services.project_access import require_project_role
from app.services.task_access import ensure_task_operation_access
from app.tasks.cancellation import cancel_platform_task
from app.tasks.direct_runner import direct_task_runner

logger = logging.getLogger(__name__)

router = APIRouter()
READ_ROLES = {"viewer", "runner", "editor", "owner"}
WRITE_ROLES = {"runner", "editor", "owner"}
BUSY_STATUSES = {"planning", "running"}
TITLE_PLACEHOLDERS = {"新会话", "未命名任务", ""}
_MODEL_PATTERN = re.compile(r"^[A-Za-z0-9._:/-]+$")
_CONTEXT_REF_TYPES = {"target", "protein", "artifact", "task"}
STALE_TURN_SECONDS = 180
SSE_MAX_FRAMES = 9000

# 每个会话当前正在跑的生成协程取消事件（仅进程内，进程重启后由 SSE/状态兜底）。
_cancel_events: dict[str, asyncio.Event] = {}


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _bump_revision(state: dict[str, Any]) -> int:
    revision = int(state.get("revision") or 0) + 1
    state["revision"] = revision
    return revision


def _sanitize_json_value(value: Any, *, _depth: int = 0) -> Any:
    """递归清洗模型/工具产出的 JSON 值，保证 ``allow_nan=False`` 永远可序列化。

    Python 的 ``json.loads`` 默认接受 ``NaN`` / ``Infinity``，模型若把这类字面量
    塞进 tool_calls.arguments 就会原样进入 ``agent_messages.meta``；随后前端
    SSE 的 ``json.dumps``、审计导出都会产出非法 JSON。统一在落库前归一。
    """
    if _depth > 24:
        return None
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, dict):
        cleaned: dict[str, Any] = {}
        for index, (key, item) in enumerate(value.items()):
            if index >= 5_000:
                break
            cleaned[str(key)[:200]] = _sanitize_json_value(item, _depth=_depth + 1)
        return cleaned
    if isinstance(value, (list, tuple)):
        return [
            _sanitize_json_value(item, _depth=_depth + 1) for item in list(value)[:5_000]
        ]
    if isinstance(value, str):
        return value if len(value) <= 200_000 else value[:200_000] + "...(truncated)"
    if isinstance(value, (int, bool)) or value is None:
        return value
    return str(value)[:200_000]


def _supports_native_tools() -> bool:
    """判断当前 LLM 客户端是否支持原生 tool-calling。

    既接受显式 ``tools`` 形参，也接受 ``**kwargs`` 包装（测试/适配层常用），
    否则包一层 ``async def fake(messages, **kwargs)`` 就会被误判为不支持。
    """
    try:
        params = inspect.signature(llm.chat_stream_events).parameters
    except (TypeError, ValueError):  # pragma: no cover - 内建/不可反射对象
        return False
    if "tools" in params:
        return True
    return any(
        param.kind is inspect.Parameter.VAR_KEYWORD for param in params.values()
    )


def _finalize_running_tool_calls(meta: dict[str, Any], reason: str = "已停止") -> int:
    """把仍处于 running 的工具轨迹收敛成 error，避免前端一直转圈。"""
    tool_calls = meta.get("tool_calls")
    if not isinstance(tool_calls, list):
        return 0
    changed = 0
    for item in tool_calls:
        if not isinstance(item, dict) or item.get("status") != "running":
            continue
        item["status"] = "error"
        item["finished_at"] = _now_iso()
        if not item.get("duration_ms"):
            item["duration_ms"] = 0
        item["result_preview"] = reason
        changed += 1
    return changed


def _serialize_step(step: dict[str, Any]) -> dict[str, Any]:
    return {
        "key": step.get("key"),
        "title": step.get("title"),
        "tool_slug": step.get("tool_slug"),
        "tool_name": step.get("tool_name"),
        "stage": step.get("stage") or "other",
        "status": step.get("status") or "pending",
        "enabled": step.get("enabled") is not False,
        "detail": step.get("detail") or "",
        "params": step.get("params") or {},
        "task_id": step.get("task_id"),
        "progress": step.get("progress") or 0,
        "message": step.get("message") or "",
        "error": step.get("error"),
        "inputs_types": step.get("inputs_types") or [],
        "outputs_types": step.get("outputs_types") or [],
        "outputs": step.get("outputs"),
        "started_at": step.get("started_at"),
        "finished_at": step.get("finished_at"),
        "duration_sec": step.get("duration_sec"),
    }


def _serialize_plan(plan: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": plan.get("id"),
        "version": plan.get("version"),
        "intent": plan.get("intent") or "",
        "narrative": plan.get("narrative") or "",
        "protein_id": plan.get("protein_id"),
        "status": plan.get("status") or "awaiting_approval",
        "approved": bool(plan.get("approved")),
        "rejected": bool(plan.get("rejected")),
        "issues": plan.get("issues") or [],
        "created_at": plan.get("created_at"),
        "steps": [_serialize_step(step) for step in (plan.get("steps") or []) if isinstance(step, dict)],
    }


def _normalize_thinking(thinking: Any) -> Any:
    """保证 thinking 同时带 ``duration_ms`` 与 ``duration_sec``。

    历史消息可能只写了其中一个字段；前端两种单位都在用，缺一个就会显示
    「0 秒」或空。这里按已有字段互相推导，只补齐缺失的那个。
    """
    if not isinstance(thinking, dict):
        return thinking
    result = dict(thinking)
    has_ms = isinstance(result.get("duration_ms"), (int, float))
    has_sec = isinstance(result.get("duration_sec"), (int, float))
    if has_ms and not has_sec:
        result["duration_sec"] = round(float(result["duration_ms"]) / 1000, 1)
    elif has_sec and not has_ms:
        result["duration_ms"] = int(round(float(result["duration_sec"]) * 1000))
    return result


def _serialize_message(message: AgentMessage) -> dict[str, Any]:
    meta = message.meta or {}
    return {
        "id": message.id,
        "role": message.role,
        "content": message.content,
        "created_at": message.created_at.isoformat() if message.created_at else None,
        "streaming": bool(meta.get("streaming")),
        "stopped": bool(meta.get("stopped")),
        "kind": meta.get("kind") or "text",
        "model": meta.get("model") or "",
        "plan_id": meta.get("plan_id"),
        "thinking": _normalize_thinking(meta.get("thinking")),
        "step_event": meta.get("step_event"),
        "suggestions": meta.get("suggestions") or [],
        "issues": meta.get("issues") or [],
        "context_refs": meta.get("context_refs") or [],
        "tool_calls": meta.get("tool_calls") or [],
    }


def _serialize_session(
    session_row: AgentSession, messages: list[AgentMessage] | None = None
) -> dict[str, Any]:
    state = session_row.state or {}
    normalized = plan_mod.normalize_session_state(state, session_row.status)
    plans = [_serialize_plan(plan) for plan in (normalized.get("plans") or []) if isinstance(plan, dict)]
    active_id = normalized.get("active_plan_id")
    active = next((plan for plan in plans if plan.get("id") == active_id), plans[0] if plans else None)
    data: dict[str, Any] = {
        "id": session_row.id,
        "project_id": session_row.project_id,
        "title": session_row.title,
        "status": session_row.status,
        "revision": int(normalized.get("revision") or 0),
        "approved": bool(normalized.get("approved") or (active or {}).get("approved")),
        "selected_model": normalized.get("model") or llm.llm_settings()["model"],
        "active_plan_id": active.get("id") if active else None,
        "plan": active,
        "plans": plans,
        "created_at": session_row.created_at.isoformat() if session_row.created_at else None,
        "updated_at": session_row.updated_at.isoformat() if session_row.updated_at else None,
    }
    if messages is not None:
        serialized = [_serialize_message(message) for message in messages]
        # 老会话（只有 state.steps）合成 plan_legacy_1 后，若没有任何消息带 plan_id，
        # 自动把该计划绑定到最合适的一条历史助手消息，保证前端能定位计划卡片。
        if plans and not any(item.get("plan_id") for item in serialized):
            candidate = next(
                (
                    item
                    for item in serialized
                    if item.get("role") == "assistant" and item.get("kind") == "plan"
                ),
                None,
            )
            if candidate is None:
                candidate = next(
                    (
                        item
                        for item in reversed(serialized)
                        if item.get("role") == "assistant"
                        and "方案已确认" in str(item.get("content") or "")
                    ),
                    None,
                )
            if candidate is not None:
                candidate["plan_id"] = plans[0].get("id")
        data["messages"] = serialized
    return data


def _is_research_session(session_row: AgentSession | None) -> bool:
    """判断会话是否为研究任务模式（Campaign）主线程。

    研究线程复用 ``agent_sessions`` 表，但属于 Campaign 域；旧快捷会话接口
    必须把它视为不存在，避免两个入口互相读写同一线程。
    """
    if session_row is None:
        return False
    if str(session_row.status) == "research":
        return True
    state = session_row.state or {}
    return bool(state.get("research_mode"))


async def _load_session(
    db: AsyncSession,
    session_id: str,
    user: User,
    *,
    allowed_roles: set[str] | None = None,
) -> AgentSession:
    session_row = await db.get(AgentSession, session_id)
    if session_row is None or _is_research_session(session_row):
        raise HTTPException(status_code=404, detail="会话不存在")
    await require_project_role(
        db,
        project_id=str(session_row.project_id),
        user=user,
        allowed_roles=allowed_roles or READ_ROLES,
    )
    return session_row


async def _lock_session_row(db: AsyncSession, session_id: str) -> AgentSession | None:
    # 不要用 ``db.expire_all()``：它会把同一会话里已加载的 ``current_user``、
    # ``Task`` 等对象一起置过期，随后在纯异步上下文访问 ``user.id`` /
    # ``submitted_task.id`` 会触发隐式懒加载并抛 ``MissingGreenlet``。
    # ``populate_existing=True`` 已经把目标 ``AgentSession`` 行从数据库刷新。
    result = await db.execute(
        select(AgentSession)
        .where(AgentSession.id == session_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    return result.scalars().first()


async def _load_session_locked(
    db: AsyncSession,
    session_id: str,
    user: User,
    *,
    allowed_roles: set[str] | None = None,
) -> AgentSession:
    """行锁加载会话，并完成项目角色校验；所有写路径都必须走这里。"""
    session_row = await _lock_session_row(db, session_id)
    if session_row is None or _is_research_session(session_row):
        raise HTTPException(status_code=404, detail="会话不存在")
    await require_project_role(
        db,
        project_id=str(session_row.project_id),
        user=user,
        allowed_roles=allowed_roles or READ_ROLES,
    )
    return session_row


def _active_turn(state: dict[str, Any]) -> dict[str, Any] | None:
    turn = state.get("active_turn")
    if not isinstance(turn, dict) or not turn.get("id"):
        return None
    return turn


def _turn_started(turn: dict[str, Any]) -> datetime | None:
    value = turn.get("started_at")
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def _turn_heartbeat(turn: dict[str, Any]) -> datetime | None:
    """优先用最近一次成功落库的 heartbeat 判断存活，回退 started_at。

    长轮次（多工具 + 长推理）可能合法地超过 ``STALE_TURN_SECONDS``；只要
    ``_persist_message`` 还在推进 heartbeat，就不能被其他 worker 误判为崩溃。
    """
    for key in ("heartbeat_at", "started_at"):
        value = turn.get(key)
        if not value:
            continue
        try:
            parsed = datetime.fromisoformat(str(value))
        except (TypeError, ValueError):
            continue
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed
    return None


def _turn_is_stale(session_id: str, turn: dict[str, Any] | None) -> bool:
    if not turn:
        return False
    heartbeat = _turn_heartbeat(turn)
    if heartbeat is None:
        return True
    if _cancel_events.get(session_id) is not None:
        return False
    return (datetime.now(timezone.utc) - heartbeat).total_seconds() > STALE_TURN_SECONDS


def _message_age_seconds(message: AgentMessage) -> float:
    created = message.created_at
    if created is None:
        return 0.0
    if created.tzinfo is None:
        created = created.replace(tzinfo=timezone.utc)
    return max(0.0, (datetime.now(timezone.utc) - created).total_seconds())


def _session_age_seconds(session_row: AgentSession) -> float:
    stamp = session_row.updated_at or session_row.created_at
    if stamp is None:
        return 0.0
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=timezone.utc)
    return max(0.0, (datetime.now(timezone.utc) - stamp).total_seconds())


def _mark_streaming_stopped(messages: list[AgentMessage]) -> int:
    """把所有 streaming 消息统一收尾；返回改动数量。"""
    changed = 0
    for message in messages:
        if message.role != "assistant":
            continue
        meta = copy.deepcopy(message.meta or {})
        if not meta.get("streaming"):
            continue
        meta["streaming"] = False
        meta["stopped"] = True
        _finalize_running_tool_calls(meta)
        thinking = _thinking_of(meta)
        thinking["status"] = "done"
        if "duration_ms" in thinking:
            thinking["duration_sec"] = round(float(thinking.get("duration_ms") or 0) / 1000, 1)
        for step in thinking.get("steps") or []:
            if isinstance(step, dict) and step.get("status") == "running":
                step["status"] = "done"
        meta["thinking"] = thinking
        message.meta = _sanitize_json_value(meta)
        flag_modified(message, "meta")
        changed += 1
    return changed


async def _heal_stale_turn(db: AsyncSession, session_row: AgentSession) -> None:
    """清理进程崩溃留下的 active_turn / streaming 残影。

    必须在行锁内判断与写回：自愈本身也是状态修改，不能与发送/停止/后台
    收尾互相覆盖。只清超过租期的消息，正在生成的总结（即使没有内存
    cancel event）不能被误伤。
    """
    locked = await _lock_session_row(db, str(session_row.id))
    if locked is None:
        return
    session_row = locked
    state = copy.deepcopy(session_row.state or {})
    turn = _active_turn(state)
    messages = await _messages(db, str(session_row.id))
    turn_active_in_process = _cancel_events.get(str(session_row.id)) is not None
    stale_turn = _turn_is_stale(str(session_row.id), turn)
    stale_streaming = []
    if not turn_active_in_process and (turn is None or stale_turn):
        stale_streaming = [
            message
            for message in messages
            if message.role == "assistant"
            and (message.meta or {}).get("streaming")
            and _message_age_seconds(message) > STALE_TURN_SECONDS
            and not engine.is_summary_active(str(message.id))
        ]
    # 历史会话/进程崩溃可能留下「status=planning、但 active_turn 已为空」的
    # 残影：没有本轮生成协程、且会话超过租期仍未变化时也要恢复状态，
    # 否则前端会永远显示「生成中」。
    stale_planning = (
        session_row.status == "planning"
        and not turn_active_in_process
        and turn is None
        and _session_age_seconds(session_row) > STALE_TURN_SECONDS
    )
    if not stale_turn and not stale_streaming and not stale_planning:
        return
    if stale_turn:
        state["active_turn"] = None
        if session_row.status == "planning":
            session_row.status = str(state.get("previous_status") or "idle")
    elif stale_planning:
        session_row.status = str(state.get("previous_status") or "idle")
    changed = _mark_streaming_stopped(stale_streaming)
    if changed or stale_turn or stale_planning:
        _bump_revision(state)
        session_row.state = state
        flag_modified(session_row, "state")
        await db.commit()


def _naive_utc(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    if value.tzinfo is not None:
        return value.astimezone(timezone.utc).replace(tzinfo=None)
    return value


def _message_sort_key(message: AgentMessage) -> tuple[datetime, int, int, str]:
    """同时间戳消息的确定性次序：user → step_event → 回复/方案 → summary。"""
    stamp = _naive_utc(message.created_at) or datetime.min
    meta = message.meta if isinstance(message.meta, dict) else {}
    kind = str(meta.get("kind") or "text")
    if message.role == "user":
        rank, sub_rank = 0, 0
    elif kind == "step_event":
        step_event = meta.get("step_event")
        raw_index = step_event.get("step_index") if isinstance(step_event, dict) else 0
        try:
            sub_rank = int(raw_index or 0)
        except (TypeError, ValueError):
            sub_rank = 0
        rank = 1
    elif kind == "summary":
        rank, sub_rank = 3, 0
    else:
        rank, sub_rank = 2, 0
    return (stamp, rank, sub_rank, str(message.id))


async def _messages(db: AsyncSession, session_id: str) -> list[AgentMessage]:
    rows = (
        await db.execute(
            select(AgentMessage)
            .where(AgentMessage.session_id == session_id)
            .order_by(AgentMessage.created_at, AgentMessage.id)
        )
    ).scalars().all()
    return sorted(rows, key=_message_sort_key)


async def _history(db: AsyncSession, session_id: str) -> list[dict[str, str]]:
    rows = await _messages(db, session_id)
    history: list[dict[str, str]] = []
    for row in rows:
        if row.role not in {"user", "assistant"} or not row.content:
            continue
        kind = (row.meta or {}).get("kind") or "text"
        if kind == "step_event":
            continue
        history.append({"role": row.role, "content": row.content})
    return history


async def _load_message(db: AsyncSession, message_id: str) -> AgentMessage | None:
    return await db.get(AgentMessage, message_id)


async def _persist_message(
    message_id: str,
    content: str,
    meta: dict[str, Any],
    *,
    session_id: str | None = None,
    turn_id: str | None = None,
) -> bool:
    """节流写入消息；传入 turn_id 时必须在会话行锁内核对活动轮次未变。"""
    async with async_session_factory() as db:
        session_row = None
        state: dict[str, Any] | None = None
        if session_id is not None and turn_id is not None:
            session_row = await _lock_session_row(db, session_id)
            if session_row is None:
                return False
            state = copy.deepcopy(session_row.state or {})
            active = _active_turn(state)
            if active is None or str(active.get("id")) != str(turn_id):
                return False
        row = await _load_message(db, message_id)
        if row is None:
            return False
        if session_row is not None and (row.meta or {}).get("stopped") is True:
            return False
        row.content = content
        sanitized_meta = _sanitize_json_value(meta)
        row.meta = sanitized_meta if isinstance(sanitized_meta, dict) else {}
        flag_modified(row, "meta")
        if state is not None:
            active = _active_turn(state)
            if active is not None and str(active.get("id")) == str(turn_id):
                # 心跳成功写回 = 本 worker 仍持有有效轮次；跨 worker 自愈据此
                # 区分「长轮次仍在推进」与「进程已崩溃」。
                active["heartbeat_at"] = _now_iso()
            _bump_revision(state)
            session_row.state = state
            flag_modified(session_row, "state")
        await db.commit()
        return True


def _thinking_of(meta: dict[str, Any]) -> dict[str, Any]:
    thinking = meta.get("thinking")
    if not isinstance(thinking, dict):
        thinking = {
            "status": "thinking",
            "started_at": _now_iso(),
            "duration_ms": 0,
            "duration_sec": 0.0,
            "steps": [],
            "reasoning": "",
        }
        meta["thinking"] = thinking
    if not isinstance(thinking.get("steps"), list):
        thinking["steps"] = []
    if "duration_sec" not in thinking:
        thinking["duration_sec"] = round(float(thinking.get("duration_ms") or 0) / 1000, 1)
    return thinking


def _upsert_thinking_step(
    thinking: dict[str, Any], step_id: str, label: str, status: str, detail: str = ""
) -> dict[str, Any]:
    for step in thinking.get("steps") or []:
        if isinstance(step, dict) and step.get("id") == step_id:
            step.update(label=label, status=status)
            if detail:
                step["detail"] = detail
            return step
    step = {"id": step_id, "label": label, "detail": detail, "status": status}
    thinking.setdefault("steps", []).append(step)
    return step


def _validate_model(requested: Any, fallback: str) -> str:
    """模型必须以 GET /agent/models 的清单为准，未知模型明确 400。"""
    text = str(requested or "").strip()
    if not text:
        return fallback
    # 白名单必须与 ``GET /agent/models`` 逐字一致：包括通过 AGENT_LLM_MODEL
    # 配置的自定义模型（list_curated_models 会把它追加进清单）。清单命中要
    # 先于长度/字符规则，否则超长的部署模型会被前置规则误杀。
    curated_ids = {
        str(item.get("id"))
        for item in llm.list_curated_models(llm.llm_settings()["model"])
    }
    if text in curated_ids:
        return text
    if len(text) > 80 or not _MODEL_PATTERN.match(text):
        raise HTTPException(status_code=400, detail="不支持的模型")
    raise HTTPException(status_code=400, detail=f"不支持的模型: {text}")


def _sanitize_context_refs(raw: Any) -> list[dict[str, str]]:
    if not isinstance(raw, list):
        return []
    result: list[dict[str, str]] = []
    for item in raw[:20]:
        if not isinstance(item, dict):
            continue
        ref_type = str(item.get("type") or "").strip()
        ref_id = str(item.get("id") or "").strip()
        if ref_type not in _CONTEXT_REF_TYPES or not ref_id:
            continue
        result.append(
            {
                "type": ref_type,
                "id": ref_id,
                "label": str(item.get("label") or "")[:120],
            }
        )
    return result


def _sync_state_mirror(state: dict[str, Any], plan: dict[str, Any]) -> None:
    state["steps"] = plan.get("steps") or []
    state["intent"] = plan.get("intent") or ""
    state["narrative"] = plan.get("narrative") or ""
    state["protein_id"] = plan.get("protein_id")
    state["approved"] = bool(plan.get("approved"))


def _new_plan(plan_data: dict[str, Any], version: int, issues: list[str]) -> dict[str, Any]:
    steps = []
    for step in plan_data.get("steps") or []:
        item = dict(step)
        item.update(
            status="pending",
            enabled=True,
            task_id=None,
            progress=0,
            outputs=None,
            error=None,
            message="等待确认",
            started_at=None,
            finished_at=None,
            duration_sec=None,
            milestone_emitted=False,
        )
        steps.append(item)
    plan = {
        "id": f"plan_{version}",
        "version": version,
        "intent": plan_data.get("intent") or "",
        "narrative": plan_data.get("reply") or plan_data.get("narrative") or "",
        "protein_id": plan_data.get("protein_id"),
        "status": "awaiting_approval",
        "approved": False,
        "rejected": False,
        "issues": issues or [],
        "created_at": _now_iso(),
        "summary_generated": False,
        "steps": steps,
    }
    # 重跑方案的 retry_source 是上游版本钉扎契约，必须随计划一起持久化；
    # 丢掉它会让审批后的提交退回「项目最新产物」兜底。
    if isinstance(plan_data.get("retry_source"), dict):
        plan["retry_source"] = copy.deepcopy(plan_data["retry_source"])
    return plan


def _catalog_meta(catalog: list[dict[str, Any]], slug: str) -> dict[str, Any] | None:
    return next((item for item in catalog if item.get("slug") == slug), None)


def _apply_plan_edits(
    plan: dict[str, Any],
    payload: dict[str, Any],
    catalog: list[dict[str, Any]],
    protein_ids: set[str],
) -> None:
    """原子地把 PATCH/approve 里的 protein_id/steps 编辑应用到计划上。"""
    if "protein_id" in payload:
        protein_id = payload.get("protein_id")
        if protein_id:
            protein_id = str(protein_id)
            if protein_id not in protein_ids:
                raise HTTPException(status_code=400, detail="protein_id 不在本项目蛋白集合内")
            plan["protein_id"] = protein_id
        else:
            plan["protein_id"] = None
    step_map = {
        str(step.get("key")): step
        for step in (plan.get("steps") or [])
        if isinstance(step, dict)
    }
    edits = payload.get("steps")
    if not isinstance(edits, list):
        return
    for edit in edits:
        if not isinstance(edit, dict):
            continue
        step = step_map.get(str(edit.get("key") or ""))
        if step is None:
            continue
        if edit.get("tool_slug") is not None:
            slug = str(edit.get("tool_slug") or "").strip()
            meta = _catalog_meta(catalog, slug)
            if meta is None:
                raise HTTPException(status_code=400, detail=f"工具不存在或不可用: {slug}")
            step["tool_slug"] = slug
            step["tool_name"] = meta.get("name") or slug
            step["stage"] = meta.get("stage") or "other"
            step["inputs_types"] = [
                item.get("type")
                for item in (meta.get("inputs") or [])
                if isinstance(item, dict) and item.get("type")
            ]
            step["outputs_types"] = [
                item.get("type")
                for item in (meta.get("outputs") or [])
                if isinstance(item, dict) and item.get("type")
            ]
        if edit.get("title") is not None:
            step["title"] = str(edit.get("title") or step.get("title") or "")[:60]
        if "params" in edit:
            if not isinstance(edit["params"], dict):
                # 静默当作 ``{}`` 会让用户以为参数已生效、实际却被清空。
                # 显式传 ``"params": null`` 同样是非法输入，必须 400。
                raise HTTPException(status_code=400, detail="params 必须是 JSON 对象")
            # 保留用户原始参数，未知键交给 ``_validate_plan_or_400`` 显式 400；
            # 在这里静默过滤会让用户以为参数已生效、实际却被悄悄丢掉。
            step["params"] = dict(edit["params"])
        if edit.get("enabled") is not None:
            enabled = bool(edit.get("enabled"))
            step["enabled"] = enabled
            if not enabled:
                step["status"] = "skipped"
                step["message"] = "用户跳过此步骤"
            elif step.get("status") == "skipped":
                step["status"] = "pending"
                step["message"] = "等待确认"
    if not any(step.get("enabled") is not False for step in plan.get("steps") or []):
        raise HTTPException(status_code=400, detail="至少需要保留一个启用的步骤")


@router.get("/models")
async def list_models(
    current_user: User = Depends(get_current_user),
):
    cfg = llm.llm_settings()
    items = llm.list_curated_models(cfg["model"])
    default_model = cfg["model"]
    return success_response(data={"default_model": default_model, "items": items})


@router.get("/tools")
async def list_agent_tools(
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    return success_response(data={"items": await build_tool_catalog(db)})


@router.get("/context")
async def get_context(
    project_id: str,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    await require_project_role(db, project_id=project_id, user=current_user, allowed_roles=READ_ROLES)
    return success_response(data=await build_project_context(db, project_id))


@router.get("/health")
async def agent_health(
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    cfg = llm.llm_settings()
    tools = await build_tool_catalog(db)
    return success_response(
        data={
            "llm": {"base_url": cfg["base_url"], "model": cfg["model"]},
            "tool_count": len(tools),
            "slugs": [item["slug"] for item in tools],
        }
    )


@router.post("/sessions")
async def create_session(
    payload: dict[str, Any],
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    project_id = str(payload.get("project_id") or "").strip()
    if not project_id:
        raise HTTPException(status_code=400, detail="缺少 project_id")
    await require_project_role(db, project_id=project_id, user=current_user, allowed_roles=WRITE_ROLES)
    session_row = AgentSession(
        project_id=project_id,
        user_id=str(current_user.id),
        title=str(payload.get("title") or "新会话")[:200],
        status="idle",
        state={},
    )
    db.add(session_row)
    await db.commit()
    await db.refresh(session_row)
    return success_response(data=_serialize_session(session_row, []))


@router.get("/sessions")
async def list_sessions(
    project_id: str | None = None,
    page_size: int = 20,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    if project_id:
        # 项目内共享：同一项目的成员都能看到该项目下的智能体会话（与平台任务/产物的可见性一致）
        await require_project_role(
            db, project_id=project_id, user=current_user, allowed_roles=READ_ROLES
        )
        query = select(AgentSession).where(AgentSession.project_id == project_id)
    elif getattr(current_user, "role", None) == "admin":
        query = select(AgentSession)
    else:
        # 没有指定项目时也只能看到「自己仍有 READ_ROLES 成员资格」的项目会话，
        # 不能因为会话创建者是本人就绕过成员资格校验。
        member_projects = (
            select(ProjectMember.project_id)
            .where(
                ProjectMember.user_id == str(current_user.id),
                ProjectMember.role.in_(READ_ROLES),
            )
        )
        query = select(AgentSession).where(AgentSession.project_id.in_(member_projects))
    query = (
        query.where(AgentSession.status != "research")
        .order_by(AgentSession.updated_at.desc())
        .limit(max(1, min(page_size, 50)))
    )
    rows = (await db.execute(query)).scalars().all()
    items = []
    for row in rows:
        if _is_research_session(row):
            continue
        normalized = plan_mod.normalize_session_state(row.state or {}, row.status)
        steps = normalized.get("steps") or []
        done = sum(1 for step in steps if step.get("status") == "success")
        items.append(
            {
                "id": row.id,
                "project_id": row.project_id,
                "title": row.title,
                "status": row.status,
                "step_summary": f"{done}/{len(steps)}" if steps else "—",
                "created_at": row.created_at.isoformat() if row.created_at else None,
                "updated_at": row.updated_at.isoformat() if row.updated_at else None,
            }
        )
    return success_response(data={"items": items})


@router.get("/sessions/{session_id}")
async def get_session(
    session_id: str,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    session_row = await _load_session(db, session_id, current_user)
    # 自愈：后端重启会丢掉进程内的推进协程，超过租期的 active_turn / streaming
    # 残影必须清掉，否则会话会永远显示「生成中」。
    await _heal_stale_turn(db, session_row)
    await db.refresh(session_row)
    normalized = plan_mod.normalize_session_state(session_row.state or {}, session_row.status)
    if session_row.status in BUSY_STATUSES and normalized.get("approved"):
        try:
            asyncio.get_running_loop()
            asyncio.create_task(engine.run_until_done(str(session_row.id)))
        except RuntimeError:
            pass
    return success_response(data=_serialize_session(session_row, await _messages(db, session_id)))


@router.patch("/sessions/{session_id}")
async def rename_session(
    session_id: str,
    payload: dict[str, Any],
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    session_row = await _load_session_locked(
        db, session_id, current_user, allowed_roles=WRITE_ROLES
    )
    title = str(payload.get("title") or "").strip()
    if not 1 <= len(title) <= 200:
        raise HTTPException(status_code=400, detail="标题长度需为 1..200 个字符")
    session_row.title = title
    # 重命名也算会话内容变更：递增 revision，避免前端旧快照或 revision 比对
    # 把标题覆盖回旧值。
    state = copy.deepcopy(session_row.state or {})
    _bump_revision(state)
    session_row.state = state
    flag_modified(session_row, "state")
    await db.commit()
    return success_response(data=_serialize_session(session_row, await _messages(db, session_id)))


@router.get("/sessions/{session_id}/events")
async def stream_session_events(
    session_id: str,
    request: Request,
):
    """SSE：推送会话快照（消息增量 + Thinking + 步骤状态），前端用它替代轮询。

    这里不能依赖 ``db: AsyncSession = Depends(get_db)`` 或
    ``current_user=Depends(get_current_user)``：FastAPI 的 yield 依赖会在整个
    StreamingResponse 生命周期内持有数据库连接。鉴权放在短生命期 session 里，
    鉴权完成即释放连接。
    """
    async with async_session_factory() as auth_db:
        credentials = await security(request)
        auth_user = await get_current_user(request, credentials, auth_db)
        await _load_session(auth_db, session_id, auth_user)

    async def event_source():
        # 轻量指纹：会话状态 + revision + updated_at。三者任一变化才去查消息并
        # 序列化整份快照；否则只发心跳。这样 0.2s 一帧不会每帧都全量扫消息表。
        last_signature: tuple[str, int, str] | None = None
        last_streaming = False
        # 0.2s 一帧；只有「会话不在 planning/running 且没有任何消息还在 streaming」时
        # 才在推送完这一帧快照后退出，避免总结/聊天流式输出被提前掐断。
        for _ in range(SSE_MAX_FRAMES):
            if await request.is_disconnected():
                return
            async with async_session_factory() as session:
                row = await session.get(AgentSession, session_id)
                if row is None:
                    yield "event: error\ndata: {\"detail\":\"会话不存在\"}\n\n"
                    return
                state = row.state or {}
                status = str(row.status)
                updated_at = row.updated_at.isoformat() if row.updated_at else ""
                signature = (status, int(state.get("revision") or 0), updated_at)
                if last_signature is not None and signature == last_signature:
                    payload = ""
                    streaming = last_streaming
                else:
                    messages = await _messages(session, session_id)
                    streaming = any(
                        bool((message.meta or {}).get("streaming")) for message in messages
                    )
                    payload = json.dumps(
                        _serialize_session(row, messages),
                        ensure_ascii=False,
                    )
                    last_signature = signature
                    last_streaming = streaming
            should_exit = status not in {"planning", "running"} and not streaming
            if payload:
                yield f"event: snapshot\ndata: {payload}\n\n"
            else:
                yield ": ping\n\n"
            if should_exit:
                yield 'event: done\ndata: {"reason":"completed"}\n\n'
                return
            await asyncio.sleep(0.2)
        yield 'event: done\ndata: {"reason":"timeout_reconnect"}\n\n'

    return StreamingResponse(
        event_source(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


async def _attach_plan(
    session_id: str,
    message_id: str,
    plan_data: dict[str, Any],
    issues: list[str],
    content: str,
    meta: dict[str, Any],
    turn_id: str | None = None,
) -> None:
    """把解析出的计划追加为新版本并切换到它，同时收尾助手消息。"""
    async with async_session_factory() as db:
        row = await _lock_session_row(db, session_id)
        if row is None:
            return
        state = plan_mod.normalize_session_state(copy.deepcopy(row.state or {}), row.status)
        if turn_id is not None:
            active = _active_turn(state)
            if active is None or str(active.get("id")) != str(turn_id):
                return
        message = await _load_message(db, message_id)
        if message is not None and (message.meta or {}).get("stopped") is True:
            return
        plans = state.get("plans") or []
        version = max([int(plan.get("version") or 0) for plan in plans] + [0]) + 1
        existing_ids = {plan.get("id") for plan in plans}
        while f"plan_{version}" in existing_ids:
            version += 1
        new_plan = _new_plan(plan_data, version, issues)
        plans.append(new_plan)
        state["plans"] = plans
        state["active_plan_id"] = new_plan["id"]
        _sync_state_mirror(state, new_plan)
        state["active_turn"] = None
        _bump_revision(state)
        row.state = state
        row.status = "awaiting_approval"
        flag_modified(row, "state")

        if message is not None:
            meta = copy.deepcopy(meta)
            meta.update(
                kind="plan",
                plan_id=new_plan["id"],
                issues=issues,
                streaming=False,
                stopped=False,
                suggestions=[],
            )
            _finalize_running_tool_calls(meta)
            thinking = _thinking_of(meta)
            thinking["status"] = "done"
            if "duration_ms" in thinking:
                thinking["duration_sec"] = round(float(thinking.get("duration_ms") or 0) / 1000, 1)
            for step in thinking.get("steps") or []:
                if isinstance(step, dict) and step.get("status") == "running":
                    step["status"] = "done"
            meta["thinking"] = thinking
            message.content = content or new_plan["narrative"]
            sanitized_meta = _sanitize_json_value(meta)
            message.meta = sanitized_meta if isinstance(sanitized_meta, dict) else {}
            flag_modified(message, "meta")
        await db.commit()


async def _finalize_chat(
    session_id: str,
    message_id: str,
    content: str,
    meta: dict[str, Any],
    suggestions: list[str],
    previous_status: str,
    stopped: bool = False,
    turn_id: str | None = None,
) -> None:
    async with async_session_factory() as db:
        row = await _lock_session_row(db, session_id)
        state = copy.deepcopy(row.state or {}) if row is not None else None
        if turn_id is not None:
            active = _active_turn(state or {})
            if active is None or str(active.get("id")) != str(turn_id):
                return
        message = await _load_message(db, message_id)
        if message is not None and (message.meta or {}).get("stopped") is True:
            return
        if row is not None and row.status == "planning":
            row.status = previous_status or "idle"
        if state is not None:
            state["active_turn"] = None
            _bump_revision(state)
            row.state = state
            flag_modified(row, "state")
        meta = copy.deepcopy(meta)
        meta.update(
            kind="chat",
            streaming=False,
            stopped=stopped,
            suggestions=suggestions,
        )
        _finalize_running_tool_calls(meta)
        thinking = _thinking_of(meta)
        thinking["status"] = "done"
        if "duration_ms" in thinking:
            thinking["duration_sec"] = round(float(thinking.get("duration_ms") or 0) / 1000, 1)
        for step in thinking.get("steps") or []:
            if isinstance(step, dict) and step.get("status") == "running":
                step["status"] = "done"
        meta["thinking"] = thinking
        if message is not None:
            message.content = content or ("已停止生成。" if stopped else "抱歉，这次没能生成回复，请稍后再试。")
            sanitized_meta = _sanitize_json_value(meta)
            message.meta = sanitized_meta if isinstance(sanitized_meta, dict) else {}
            flag_modified(message, "meta")
        await db.commit()


async def _process_message_turn(
    session_id: str,
    message_id: str,
    user_message: str,
    context_refs: list[dict[str, str]],
    model: str,
    cancel_event: asyncio.Event,
    turn_id: str,
    *,
    inline_skills: list[dict[str, str]] | None = None,
) -> None:
    """后台异步管线：读取上下文 → 匹配工具 → 流式推理 → CHAT/PLAN 落库。"""
    started_ms = time.monotonic()
    parser = plan_mod.StreamModeParser()
    content = ""
    reasoning_text = ""
    context: dict[str, Any] = {}
    history: list[dict[str, str]] = []
    results = ""
    previous_status = "idle"
    prompt: list[dict[str, str]] = []
    meta: dict[str, Any] = {}
    last_flush = 0.0

    async def _flush(force: bool = False) -> None:
        nonlocal last_flush
        now = time.monotonic()
        if not force and now - last_flush < 0.18:
            return
        last_flush = now
        thinking = _thinking_of(meta)
        thinking["duration_ms"] = int((now - started_ms) * 1000)
        thinking["duration_sec"] = round(thinking["duration_ms"] / 1000, 1)
        thinking["reasoning"] = reasoning_text[-20000:]
        meta["thinking"] = thinking
        saved = await _persist_message(
            message_id,
            content,
            meta,
            session_id=session_id,
            turn_id=turn_id,
        )
        if not saved:
            # active_turn 已被其他 worker / 停止接口清除，本进程的生成协程
            # 必须尽快收敛，否则会继续白跑模型与工具并覆盖已停止的消息。
            logger.info("轮次已失效，取消本地生成: session=%s turn=%s", session_id, turn_id)
            cancel_event.set()

    try:
        # 上下文与会话状态只读一次并固化成纯快照；随后立即关闭 DB 会话。
        # Harness 可能跑数十秒（多轮 LLM + 工具），绝不能把 AsyncSession
        # 跨 await 持在手里，否则行锁/连接会被整轮生成独占。
        async with async_session_factory() as db:
            session_row = await db.get(AgentSession, session_id)
            if session_row is None:
                return
            project_id = str(session_row.project_id)
            session_status_snapshot = str(session_row.status or "idle")
            state_snapshot = copy.deepcopy(session_row.state or {})
            owner_user_id = str(session_row.user_id or "")
            context = await build_project_context(db, project_id)
            history = await _history(db, session_id)
            previous_status = str(state_snapshot.get("previous_status") or "idle")
            normalized = plan_mod.normalize_session_state(
                state_snapshot, session_status_snapshot
            )
            results = plan_mod.describe_session_results(normalized.get("steps") or [])
            history_step_count = len(normalized.get("steps") or [])
            active_turn_snapshot = _active_turn(state_snapshot) or {}
            actor_user_id = (
                str(active_turn_snapshot.get("actor_user_id") or owner_user_id) or None
            )

        async with async_session_factory() as db:
            message_row = await _load_message(db, message_id)
            if message_row is None:
                return
            meta = copy.deepcopy(message_row.meta or {})
        thinking = _thinking_of(meta)
        artifact_total = sum(int(value or 0) for value in (context.get("artifact_summary") or {}).values())
        _upsert_thinking_step(
            thinking,
            "context",
            "读取项目上下文",
            "done",
            (
                f"读取到 {len(context.get('targets') or [])} 个靶点 / "
                f"{len(context.get('proteins') or [])} 个蛋白 / {artifact_total} 条历史产物"
            ),
        )
        if results:
            _upsert_thinking_step(
                thinking,
                "history",
                "解析本会话已有步骤产物",
                "done",
                f"共 {history_step_count} 个步骤",
            )
        _upsert_thinking_step(
            thinking,
            "tools",
            "匹配平台工具目录",
            "done",
            f"{len(context.get('tools') or [])} 个可用工具",
        )
        _upsert_thinking_step(
            thinking, "reasoning", "模型推理与方案编排", "running", "正在生成方案…"
        )
        meta["thinking"] = thinking
        await _flush(force=True)

        prompt = plan_mod.build_prompt(
            context,
            user_message,
            history,
            results,
            context_refs,
            inline_skills=inline_skills,
        )
        supports_tools = _supports_native_tools()
        try:
            used_legacy_stream = True
            if supports_tools:
                harness_messages = harness.build_harness_messages(
                    context,
                    user_message,
                    history,
                    results,
                    context_refs,
                    inline_skills=inline_skills,
                )
                last_tool_sig: tuple[int, int] = (0, 0)
                # 工具只拿到短会话工厂 + 纯快照；每个工具自己开关会话。
                tool_ctx = tools_mod.ToolContext(
                    project_id=project_id,
                    session_id=str(session_id),
                    session_state=state_snapshot,
                    session_status=session_status_snapshot,
                    project_context=context,
                    user_message=user_message,
                    actor_user_id=actor_user_id,
                    session_factory=async_session_factory,
                )

                async def _on_harness_progress(snap: dict[str, Any]) -> None:
                    nonlocal content, reasoning_text, last_tool_sig
                    reasoning_text = str(snap.get("reasoning") or "")
                    new_content = str(snap.get("content") or "")
                    if len(new_content) >= len(content):
                        content = new_content
                    tcs = snap.get("tool_calls")
                    if isinstance(tcs, list):
                        meta["tool_calls"] = tcs
                    sig = (
                        len(tcs) if isinstance(tcs, list) else 0,
                        sum(
                            1
                            for item in (tcs or [])
                            if isinstance(item, dict)
                            and item.get("status") in {"done", "error"}
                        ),
                    )
                    force_flush = sig != last_tool_sig
                    last_tool_sig = sig
                    current = _thinking_of(meta)
                    if content and current.get("status") != "done":
                        current["status"] = "done"
                        for step in current.get("steps") or []:
                            if isinstance(step, dict) and step.get("status") == "running":
                                step["status"] = "done"
                        meta["thinking"] = current
                    await _flush(force=force_flush)

                h_result = await harness.run_agent_turn(
                    tool_ctx,
                    harness_messages,
                    model=model,
                    max_tokens=4096,
                    cancel_event=cancel_event,
                    on_progress=_on_harness_progress,
                )
                if not h_result.unsupported_tools:
                    used_legacy_stream = False
                    content = h_result.content
                    reasoning_text = h_result.reasoning
                    meta["tool_calls"] = h_result.tool_calls
                    thinking_final = _thinking_of(meta)
                    thinking_final["duration_ms"] = int((time.monotonic() - started_ms) * 1000)
                    thinking_final["duration_sec"] = round(thinking_final["duration_ms"] / 1000, 1)
                    thinking_final["reasoning"] = reasoning_text[-20000:]
                    meta["thinking"] = thinking_final
                    if h_result.stopped or cancel_event.is_set():
                        await _finalize_chat(
                            session_id,
                            message_id,
                            content or "已停止生成。",
                            meta,
                            h_result.suggestions,
                            previous_status,
                            stopped=True,
                            turn_id=turn_id,
                        )
                        return
                    if h_result.kind == "plan" and h_result.plan_data is not None:
                        await _attach_plan(
                            session_id,
                            message_id,
                            h_result.plan_data,
                            h_result.issues,
                            content or str(h_result.plan_data.get("narrative") or ""),
                            meta,
                            turn_id=turn_id,
                        )
                        return
                    await _finalize_chat(
                        session_id,
                        message_id,
                        content,
                        meta,
                        h_result.suggestions,
                        previous_status,
                        turn_id=turn_id,
                    )
                    return

            if used_legacy_stream:
                async for event in llm.chat_stream_events(
                    prompt, model=model, max_tokens=4096, cancel_event=cancel_event
                ):
                    if cancel_event.is_set():
                        break
                    if event.get("type") == "stream_reset":
                        # llm 层流中断后整轮重发：回退本轮正文/思考与解析器状态。
                        content = ""
                        reasoning_text = ""
                        parser = plan_mod.StreamModeParser()
                        await _flush()
                        continue
                    if event.get("type") == "reasoning":
                        reasoning_text += event.get("text") or ""
                    else:
                        visible = parser.feed(event.get("text") or "")
                        if visible:
                            content += visible
                            current = _thinking_of(meta)
                            if current.get("status") != "done":
                                current["status"] = "done"
                                for step in current.get("steps") or []:
                                    if isinstance(step, dict) and step.get("status") == "running":
                                        step["status"] = "done"
                                meta["thinking"] = current
                    await _flush()
                tail = parser.finish()
                if tail:
                    content += tail
        except Exception as exc:  # noqa: BLE001 - 网关不可达时走稳健兜底
            logger.warning("智能体流式生成失败，尝试一次性兜底: %s", exc)
            plan_data, issues = await _fallback_generation(prompt, context, user_message, model)
            await _finish_plan_or_chat(
                session_id,
                message_id,
                plan_data,
                issues,
                content,
                meta,
                previous_status,
                cancel_event,
                parser,
                turn_id=turn_id,
            )
            return

        if cancel_event.is_set():
            await _finalize_chat(
                session_id,
                message_id,
                content or "已停止生成。",
                meta,
                parser.suggestions,
                previous_status,
                stopped=True,
                turn_id=turn_id,
            )
            return

        if parser.mode == "plan":
            cleaned_visible = parser.visible_text.strip() or content.strip()
            raw = llm.extract_json(parser.plan_json) if parser.plan_json else None
            if isinstance(raw, dict):
                raw.setdefault("mode", "plan")
                if cleaned_visible:
                    raw.setdefault("reply", cleaned_visible)
            plan_data, issues = plan_mod.normalize_plan(raw, context, user_message)
            if plan_data.get("mode") != "plan" and plan_mod.looks_like_run(user_message):
                fallback = plan_mod.default_plan(context)
                fallback["reply"] = fallback.pop("narrative", "")
                fallback["mode"] = "plan"
                plan_data, issues = fallback, issues + ["模型未按计划协议输出，已使用平台内置方案"]
            if plan_data.get("mode") == "plan":
                await _attach_plan(
                    session_id,
                    message_id,
                    plan_data,
                    issues,
                    cleaned_visible or plan_data.get("reply") or "",
                    meta,
                    turn_id=turn_id,
                )
                return
            await _finalize_chat(
                session_id,
                message_id,
                plan_data.get("reply") or cleaned_visible,
                meta,
                [],
                previous_status,
                turn_id=turn_id,
            )
            return

        # CHAT（含模型完全没打标签、按普通文本处理的情况）
        await _finalize_chat(
            session_id,
            message_id,
            content,
            meta,
            parser.suggestions,
            previous_status,
            turn_id=turn_id,
        )
    except Exception:  # noqa: BLE001 - 任何异常都不能让会话卡在 planning
        logger.exception("智能体消息处理异常: session=%s message=%s", session_id, message_id)
        try:
            await _finalize_chat(
                session_id,
                message_id,
                content or "抱歉，这次没能生成回复，请稍后再试。",
                meta,
                [],
                previous_status,
                turn_id=turn_id,
            )
        except Exception:  # noqa: BLE001
            logger.exception("智能体消息异常收尾失败: %s", message_id)
    finally:
        if _cancel_events.get(session_id) is cancel_event:
            _cancel_events.pop(session_id, None)


async def _fallback_generation(
    prompt: list[dict[str, str]], context: dict[str, Any], user_message: str, model: str
) -> tuple[dict[str, Any], list[str]]:
    """流式失败后的兜底：一次性调用 → 默认计划/错误提示。"""
    try:
        raw_text = await llm.chat(prompt, model=model, max_tokens=4096)
        raw = llm.extract_json(raw_text)
        if raw is not None:
            return plan_mod.normalize_plan(raw, context, user_message)
        if plan_mod.looks_like_run(user_message):
            fallback = plan_mod.default_plan(context)
            fallback["reply"] = fallback.pop("narrative", "")
            fallback["mode"] = "plan"
            return fallback, ["流式生成失败，已使用平台内置方案"]
        return (
            {"mode": "chat", "reply": raw_text or "抱歉，这次没能生成回复，请稍后再试。", "steps": []},
            ["流式生成失败，已退回一次性回答"],
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning("LLM 一次性兜底也失败: %s", exc)
        if plan_mod.looks_like_run(user_message):
            fallback = plan_mod.default_plan(context)
            fallback["reply"] = fallback.pop("narrative", "")
            fallback["mode"] = "plan"
            return fallback, [f"大模型不可用（{type(exc).__name__}），已使用平台内置方案"]
        return (
            {
                "mode": "chat",
                "reply": "抱歉，大模型服务暂时不可用，请稍后再试。",
                "steps": [],
            },
            [f"大模型调用失败（{type(exc).__name__}）"],
        )


async def _finish_plan_or_chat(
    session_id: str,
    message_id: str,
    plan_data: dict[str, Any],
    issues: list[str],
    content: str,
    meta: dict[str, Any],
    previous_status: str,
    cancel_event: asyncio.Event,
    parser: plan_mod.StreamModeParser,
    turn_id: str | None = None,
) -> None:
    if cancel_event.is_set():
        await _finalize_chat(
            session_id,
            message_id,
            content or "已停止生成。",
            meta,
            [],
            previous_status,
            stopped=True,
            turn_id=turn_id,
        )
        return
    if plan_data.get("mode") == "plan":
        await _attach_plan(
            session_id,
            message_id,
            plan_data,
            issues,
            content or plan_data.get("reply") or "",
            meta,
            turn_id=turn_id,
        )
        return
    await _finalize_chat(
        session_id,
        message_id,
        plan_data.get("reply") or content,
        meta,
        parser.suggestions,
        previous_status,
        turn_id=turn_id,
    )


@router.post("/sessions/{session_id}/messages")
async def post_message(
    session_id: str,
    payload: dict[str, Any],
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    session_row = await _load_session_locked(
        db, session_id, current_user, allowed_roles=WRITE_ROLES
    )
    content = str(payload.get("content") or "").strip()
    if not content:
        raise HTTPException(status_code=400, detail="消息不能为空")

    state = copy.deepcopy(session_row.state or {})
    active_turn = _active_turn(state)
    if active_turn is not None and _turn_is_stale(session_id, active_turn):
        # 崩溃残留：清掉旧轮次与 streaming 残影后允许新消息进入。
        state["active_turn"] = None
        _mark_streaming_stopped(await _messages(db, session_id))
        if session_row.status == "planning":
            session_row.status = str(state.get("previous_status") or "idle")
        active_turn = None
        _bump_revision(state)
    if session_row.status in BUSY_STATUSES or active_turn is not None:
        raise HTTPException(status_code=409, detail="当前会话仍在执行，请等待完成或先停止")

    selected_model = _validate_model(
        payload.get("model"), str(state.get("model") or llm.llm_settings()["model"])
    )
    context_refs = _sanitize_context_refs(payload.get("context_refs"))
    # 前端本地技能随请求透传：只在本轮注入提示词，不入库、不写 message meta。
    inline_skills = plan_mod.sanitize_inline_skills(payload.get("inline_skills"))
    previous_status = session_row.status
    auto_title = session_row.title in TITLE_PLACEHOLDERS
    turn_id = str(uuid.uuid4())
    latest_ts = (
        await db.execute(
            select(func.max(AgentMessage.created_at)).where(
                AgentMessage.session_id == str(session_row.id)
            )
        )
    ).scalar_one_or_none()
    user_created_at = utcnow()
    latest_naive = _naive_utc(latest_ts)
    if latest_naive is not None and user_created_at <= latest_naive:
        user_created_at = latest_naive + timedelta(milliseconds=1)
    assistant_created_at = user_created_at + timedelta(milliseconds=1)

    db.add(
        AgentMessage(
            session_id=str(session_row.id),
            role="user",
            content=content,
            created_at=user_created_at,
            updated_at=user_created_at,
            meta={"kind": "text", "context_refs": context_refs},
        )
    )
    assistant_message = AgentMessage(
        session_id=str(session_row.id),
        role="assistant",
        content="",
        created_at=assistant_created_at,
        updated_at=assistant_created_at,
        meta={
            "kind": "chat",
            "streaming": True,
            "stopped": False,
            "model": selected_model,
            "turn_id": turn_id,
            "thinking": {
                "status": "thinking",
                "started_at": _now_iso(),
                "duration_ms": 0,
                "duration_sec": 0.0,
                "steps": [
                    {
                        "id": "context",
                        "label": "读取项目上下文",
                        "detail": "",
                        "status": "running",
                    }
                ],
                "reasoning": "",
            },
            "suggestions": [],
            "issues": [],
            "context_refs": context_refs,
        },
    )
    db.add(assistant_message)
    await db.flush()
    if auto_title:
        session_row.title = content[:30]
    session_row.status = "planning"
    state["model"] = selected_model
    state["previous_status"] = previous_status
    state["active_turn"] = {
        "id": turn_id,
        "message_id": str(assistant_message.id),
        "previous_status": previous_status,
        "started_at": _now_iso(),
        # 生成协程跨 worker 恢复时用它判定管理员视角（get_compute_overview）。
        "actor_user_id": str(current_user.id),
    }
    _bump_revision(state)
    session_row.state = state
    flag_modified(session_row, "state")
    await db.commit()
    await db.refresh(assistant_message)

    cancel_event = asyncio.Event()
    _cancel_events[session_id] = cancel_event
    asyncio.create_task(
        _process_message_turn(
            str(session_row.id),
            str(assistant_message.id),
            content,
            context_refs,
            selected_model,
            cancel_event,
            turn_id,
            inline_skills=inline_skills,
        )
    )
    return success_response(
        data={
            "mode": "pending",
            "message_id": str(assistant_message.id),
            "session": _serialize_session(session_row, await _messages(db, session_id)),
        }
    )


@router.post("/sessions/{session_id}/stop")
async def stop_generation(
    session_id: str,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    session_row = await _load_session_locked(
        db, session_id, current_user, allowed_roles=WRITE_ROLES
    )
    event = _cancel_events.get(session_id)
    if event is not None:
        event.set()

    state = copy.deepcopy(session_row.state or {})
    previous_status = str(state.get("previous_status") or "idle")
    state["active_turn"] = None
    _bump_revision(state)
    messages = await _messages(db, session_id)
    _mark_streaming_stopped(messages)
    if session_row.status == "planning":
        session_row.status = previous_status or "idle"
    session_row.state = state
    flag_modified(session_row, "state")
    await db.commit()
    return success_response(
        data={"ok": True, "session": _serialize_session(session_row, await _messages(db, session_id))}
    )


async def _validate_plan_or_400(
    db: AsyncSession,
    row: AgentSession,
    plan: dict[str, Any],
) -> dict[str, Any]:
    context = await build_project_context(db, str(row.project_id))
    catalog = context.get("tools") or []
    protein_ids = {str(item.get("protein_id")) for item in (context.get("proteins") or []) if item.get("protein_id")}
    slugs = {
        str(step.get("tool_slug") or "")
        for step in (plan.get("steps") or [])
        if isinstance(step, dict) and str(step.get("tool_slug") or "").strip()
    }
    # 目录里的 ``params_schema`` 为控制 prompt 体积只保留前 20 个字段，
    # 校验必须用真实工具版本里的完整 schema。
    param_schemas = await load_parameter_schemas(db, slugs)
    errors = plan_mod.validate_plan_definition(
        plan, catalog, protein_ids=protein_ids, param_schemas=param_schemas
    )
    if errors:
        raise HTTPException(status_code=400, detail="；".join(errors))
    # 重跑方案钉住的上游版本在审批/改参时必须仍然可用，避免执行时才失败。
    retry_source = plan.get("retry_source")
    if isinstance(retry_source, dict):
        pinned_versions = retry_source.get("pinned_versions")
        if isinstance(pinned_versions, dict) and pinned_versions:
            pinned_error = await engine.validate_pinned_versions(
                db, str(row.project_id), pinned_versions
            )
            if pinned_error:
                raise HTTPException(status_code=400, detail=pinned_error)
    return context


def _find_plan(state: dict[str, Any], plan_id: str) -> dict[str, Any] | None:
    plans = [item for item in (state.get("plans") or []) if isinstance(item, dict)]
    exact = next((item for item in plans if item.get("id") == plan_id), None)
    if exact is not None:
        return exact
    if (
        plan_id in {"legacy", "legacy-plan-0"}
        and len(plans) == 1
        and plans[0].get("id") == "plan_legacy_1"
    ):
        return plans[0]
    return None


@router.patch("/sessions/{session_id}/plans/{plan_id}")
async def patch_plan(
    session_id: str,
    plan_id: str,
    payload: dict[str, Any],
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    row = await _load_session_locked(db, session_id, current_user, allowed_roles=WRITE_ROLES)
    if row.status in BUSY_STATUSES:
        raise HTTPException(status_code=409, detail="当前会话仍在执行，无法修改计划")

    state = plan_mod.normalize_session_state(copy.deepcopy(row.state or {}), row.status)
    plan = _find_plan(state, plan_id)
    if plan is None:
        raise HTTPException(status_code=404, detail="计划不存在")
    if plan.get("status") != "awaiting_approval" or plan.get("approved"):
        raise HTTPException(status_code=409, detail="仅待确认且未审批的计划可以修改")

    context = await build_project_context(db, str(row.project_id))
    catalog = context.get("tools") or []
    protein_ids = {str(item.get("protein_id")) for item in (context.get("proteins") or []) if item.get("protein_id")}
    _apply_plan_edits(plan, payload, catalog, protein_ids)
    await _validate_plan_or_400(db, row, plan)
    if state.get("active_plan_id") == plan.get("id"):
        _sync_state_mirror(state, plan)
    _bump_revision(state)
    row.state = state
    flag_modified(row, "state")
    await db.commit()
    return success_response(
        data={"session": _serialize_session(row, await _messages(db, session_id))}
    )


@router.post("/sessions/{session_id}/approve")
async def approve_plan(
    session_id: str,
    payload: dict[str, Any] | None = None,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """人工确认方案：确认后才把真实任务提交到平台。"""
    body = payload or {}
    # 严格校验 action：``body.get("action") or "approve"`` 会把 False / "" / 0
    # 这类 falsy 值误当成 approve，等于「传错也批准」。
    raw_action = body.get("action", "approve") if "action" in body else "approve"
    if not isinstance(raw_action, str) or raw_action.strip() not in {"approve", "reject"}:
        raise HTTPException(status_code=400, detail="action 只支持 approve / reject")
    action = raw_action.strip()

    row = await _load_session_locked(db, session_id, current_user, allowed_roles=WRITE_ROLES)
    if row.status in BUSY_STATUSES:
        raise HTTPException(status_code=409, detail="当前会话仍在执行，请等待完成或先停止")
    state = plan_mod.normalize_session_state(copy.deepcopy(row.state or {}), row.status)
    target_id = str(body.get("plan_id") or state.get("active_plan_id") or "")
    plan = _find_plan(state, target_id)
    resolved_target_id = str(plan.get("id")) if plan is not None else target_id
    if any(
        item.get("id") != resolved_target_id and item.get("status") == "running"
        for item in (state.get("plans") or [])
        if isinstance(item, dict)
    ):
        raise HTTPException(status_code=409, detail="其他计划仍在执行，请先停止或等待完成")

    if plan is None:
        raise HTTPException(status_code=404, detail="计划不存在")
    if plan.get("status") != "awaiting_approval" or plan.get("approved"):
        raise HTTPException(status_code=409, detail="当前计划不在待确认状态")
    if plan.get("rejected"):
        raise HTTPException(status_code=409, detail="计划已被拒绝")

    if action == "approve":
        if "protein_id" in body or "steps" in body:
            context = await build_project_context(db, str(row.project_id))
            catalog = context.get("tools") or []
            protein_ids = {
                str(item.get("protein_id"))
                for item in (context.get("proteins") or [])
                if item.get("protein_id")
            }
            _apply_plan_edits(plan, body, catalog, protein_ids)
        # 纯审批也必须按真实工具 schema 再校验一次，禁止非法计划进入执行态。
        # 驳回不执行计划，即使方案本身已不可运行也必须允许用户取消。
        await _validate_plan_or_400(db, row, plan)

    if action == "reject":
        plan["rejected"] = True
        plan["approved"] = False
        plan["status"] = "canceled"
        if str(plan.get("id")) != str(state.get("active_plan_id") or ""):
            # 驳回的是非活跃的旧待确认版本：只把该版本标记为已拒绝，
            # 不改 active_plan_id、不覆盖镜像字段、不动会话状态。
            await audit_mod.append_event(
                db,
                session_id=str(row.id),
                project_id=str(row.project_id),
                kind=audit_mod.KIND_PLAN_REJECTED,
                plan_id=str(plan.get("id") or ""),
                actor_user_id=str(current_user.id),
                payload={"scope": "inactive_version", "reason": str(body.get("reason") or "")[:200]},
            )
            _bump_revision(state)
            row.state = state
            flag_modified(row, "state")
            await db.commit()
            return success_response(
                data={"session": _serialize_session(row, await _messages(db, session_id))}
            )
        previous_success = next(
            (
                item
                for item in reversed(state.get("plans") or [])
                if item.get("id") != plan.get("id") and item.get("status") == "success"
            ),
            None,
        )
        if previous_success is not None:
            state["active_plan_id"] = previous_success.get("id")
            _sync_state_mirror(state, previous_success)
            row.status = "success"
        else:
            state["active_plan_id"] = plan.get("id")
            state["approved"] = False
            _sync_state_mirror(state, plan)
            row.status = "canceled"
        state["active_turn"] = None
        _bump_revision(state)
        row.state = state
        flag_modified(row, "state")
        await audit_mod.append_event(
            db,
            session_id=str(row.id),
            project_id=str(row.project_id),
            kind=audit_mod.KIND_PLAN_REJECTED,
            plan_id=str(plan.get("id") or ""),
            actor_user_id=str(current_user.id),
            payload={
                "scope": "active_version",
                "steps": len(plan.get("steps") or []),
                "reason": str(body.get("reason") or "")[:200],
            },
        )
        db.add(
            AgentMessage(
                session_id=str(row.id),
                role="assistant",
                content="方案已取消。你可以告诉我要调整哪一步，我再给一版。",
                meta={"kind": "text", "plan_id": plan.get("id")},
            )
        )
        await db.commit()
        return success_response(
            data={"session": _serialize_session(row, await _messages(db, session_id))}
        )

    for step in plan.get("steps") or []:
        if step.get("enabled") is False:
            step["status"] = "skipped"
            step["message"] = "用户跳过此步骤"

    plan["approved"] = True
    plan["rejected"] = False
    plan["status"] = "running"
    plan["actor_user_id"] = str(current_user.id)
    plan["run_generation"] = int(plan.get("run_generation") or 0) or 1
    plan["summary_generated"] = False
    plan["summary_generation"] = None
    plan["summary_message_id"] = None
    state["approved"] = True
    state["active_plan_id"] = plan.get("id")
    state["active_turn"] = None
    _sync_state_mirror(state, plan)
    _bump_revision(state)
    row.state = state
    row.status = "running"
    flag_modified(row, "state")
    await audit_mod.append_event(
        db,
        session_id=str(row.id),
        project_id=str(row.project_id),
        kind=audit_mod.KIND_PLAN_APPROVED,
        plan_id=str(plan.get("id") or ""),
        actor_user_id=str(current_user.id),
        payload={
            "run_generation": plan.get("run_generation"),
            "steps_edited": bool("protein_id" in body or "steps" in body),
            "tool_slugs": [
                str(step.get("tool_slug"))
                for step in (plan.get("steps") or [])
                if isinstance(step, dict) and step.get("enabled") is not False
            ][:30],
        },
    )
    db.add(
        AgentMessage(
            session_id=str(row.id),
            role="assistant",
            content="方案已确认，开始提交平台任务，我会逐步汇报每一步结果。",
            meta={"kind": "text", "plan_id": plan.get("id")},
        )
    )
    await db.commit()

    try:
        await engine.advance_once(db, str(row.id))
    except Exception:  # noqa: BLE001
        logger.exception("首步提交失败: %s", session_id)
    asyncio.create_task(engine.run_until_done(str(row.id)))
    return success_response(
        data={"session": _serialize_session(row, await _messages(db, session_id))}
    )


@router.post("/sessions/{session_id}/plans/{plan_id}/steps/{step_key}/retry")
async def retry_plan_step(
    session_id: str,
    plan_id: str,
    step_key: str,
    payload: dict[str, Any] | None = None,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    await _load_session(db, session_id, current_user, allowed_roles=WRITE_ROLES)
    body = payload or {}
    if "params" in body:
        retry_params = body["params"]
        if not isinstance(retry_params, dict):
            # 显式传 ``null`` / 列表等非法形态一律 400；只有没传该键才表示沿用原参数。
            raise HTTPException(status_code=400, detail="params 必须是 JSON 对象")
    else:
        retry_params = None
    try:
        await engine.retry_step_from(
            db,
            session_id,
            plan_id,
            step_key,
            tool_slug=body.get("tool_slug"),
            params=retry_params,
            actor_user_id=str(current_user.id),
        )
    except engine.EngineError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
    try:
        await engine.advance_once(db, session_id)
    except Exception:  # noqa: BLE001
        logger.exception("重跑首步提交失败: %s", session_id)
    asyncio.create_task(engine.run_until_done(session_id))
    # 只刷新会话行本身：``db.expire_all()`` 会连当前用户一起置过期，
    # 后续访问 ``current_user`` 属性会触发异步隐式懒加载（MissingGreenlet）。
    row = await db.get(AgentSession, session_id, populate_existing=True)
    return success_response(
        data={"session": _serialize_session(row, await _messages(db, session_id))}
    )


@router.post("/sessions/{session_id}/cancel")
async def cancel_session(
    session_id: str,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    row = await _load_session_locked(db, session_id, current_user, allowed_roles=WRITE_ROLES)
    event = _cancel_events.get(session_id)
    if event is not None:
        event.set()

    state = plan_mod.normalize_session_state(copy.deepcopy(row.state or {}), row.status)
    previous_status = str(state.get("previous_status") or "idle")
    status_before_cancel = row.status
    state["active_turn"] = None
    messages = await _messages(db, session_id)
    _mark_streaming_stopped(messages)
    plan = next(
        (item for item in (state.get("plans") or []) if item.get("id") == state.get("active_plan_id")),
        None,
    )
    canceled_plan = False
    if plan is not None and plan.get("status") in {"running", "awaiting_approval"}:
        canceled_plan = True
        for step in plan.get("steps") or []:
            if step.get("status") in {"pending", "waiting", "running", "dispatching"}:
                task_id = step.get("task_id")
                if task_id and step.get("status") in {"dispatching", "waiting", "running"}:
                    try:
                        task = (await db.execute(select(Task).where(Task.id == task_id))).scalar_one_or_none()
                        if task is None or str(task.project_id) != str(row.project_id):
                            logger.warning("跳过不属于当前项目的智能体任务回收: %s", task_id)
                        else:
                            await ensure_task_operation_access(
                                db, task=task, current_user=current_user
                            )
                            await cancel_platform_task(
                                db,
                                task=task,
                                current_user=current_user,
                                direct_runner=direct_task_runner,
                            )
                    except Exception:  # noqa: BLE001
                        logger.exception("取消智能体任务失败: %s", task_id)
                step["status"] = "skipped"
                step["message"] = "用户取消"
                step["dispatch_claim_id"] = None
                step["dispatch_claimed_at"] = None
        plan["status"] = "canceled"
        plan["approved"] = False
        state["approved"] = False
        _sync_state_mirror(state, plan)
    _bump_revision(state)
    if canceled_plan:
        row.status = "canceled"
    elif status_before_cancel == "planning":
        # 只取消了正在生成的对话/方案，历史 success 计划不受影响：恢复原状态。
        row.status = previous_status or "idle"
    else:
        row.status = "canceled"
    row.state = state
    flag_modified(row, "state")
    await db.commit()
    return success_response(
        data={"ok": True, "session": _serialize_session(row, await _messages(db, session_id))}
    )


@router.delete("/sessions/{session_id}")
async def delete_session(
    session_id: str,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """删除会话。

    删除前先尽力取消仍在排队/运行的平台任务，避免留下算力孤儿；取消失败不阻塞删除
    （任务本身仍可在任务页单独处理）。
    """
    session_row = await _load_session_locked(
        db, session_id, current_user, allowed_roles=WRITE_ROLES
    )
    event = _cancel_events.pop(session_id, None)
    if event is not None:
        event.set()
    normalized = plan_mod.normalize_session_state(session_row.state or {}, session_row.status)
    for plan in normalized.get("plans") or []:
        for step in plan.get("steps") or []:
            task_id = step.get("task_id")
            if not task_id or step.get("status") not in {"dispatching", "waiting", "running"}:
                continue
            try:
                task = (
                    await db.execute(select(Task).where(Task.id == task_id))
                ).scalar_one_or_none()
                if task is None or str(task.project_id) != str(session_row.project_id):
                    logger.warning("跳过不属于当前项目的智能体任务回收: %s", task_id)
                    continue
                await ensure_task_operation_access(db, task=task, current_user=current_user)
                await cancel_platform_task(
                    db, task=task, current_user=current_user, direct_runner=direct_task_runner
                )
            except Exception:  # noqa: BLE001
                logger.exception("删除会话时取消任务失败: %s", task_id)

    await db.execute(delete(AgentMessage).where(AgentMessage.session_id == session_id))
    await db.delete(session_row)
    await db.commit()
    return success_response(data={"ok": True, "deleted": session_id}, message="会话已删除")
