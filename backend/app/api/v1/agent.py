"""智能体（演示版）HTTP 接口。

与既有 API 保持同一套约定：JWT 鉴权、项目成员校验、``success_response`` 信封。
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agent import engine, llm, plan as plan_mod
from app.agent.context import build_project_context, build_tool_catalog
from app.agent.models import AgentMessage, AgentSession
from app.auth.dependencies import get_current_user
from app.common.responses import success_response
from app.database.session import get_db
from app.models.users import User
from app.services.project_access import require_project_role

logger = logging.getLogger(__name__)

router = APIRouter()
READ_ROLES = {"viewer", "runner", "editor", "owner"}


def _serialize_session(session_row: AgentSession, messages: list[AgentMessage] | None = None) -> dict[str, Any]:
    state = session_row.state or {}
    data: dict[str, Any] = {
        "id": session_row.id,
        "project_id": session_row.project_id,
        "title": session_row.title,
        "status": session_row.status,
        "created_at": session_row.created_at.isoformat() if session_row.created_at else None,
        "updated_at": session_row.updated_at.isoformat() if session_row.updated_at else None,
        "plan": None,
    }
    steps = state.get("steps") or []
    if steps:
        data["plan"] = {
            "intent": state.get("intent") or "",
            "narrative": state.get("narrative") or "",
            "steps": [
                {
                    "key": step.get("key"),
                    "title": step.get("title"),
                    "tool_slug": step.get("tool_slug"),
                    "tool_name": step.get("tool_name"),
                    "status": step.get("status") or "pending",
                    "detail": step.get("detail"),
                    "task_id": step.get("task_id"),
                    "progress": step.get("progress") or 0,
                    "message": step.get("message"),
                    "error": step.get("error"),
                    "outputs": step.get("outputs"),
                    "started_at": step.get("started_at"),
                    "finished_at": step.get("finished_at"),
                }
                for step in steps
            ],
        }
    if messages is not None:
        data["messages"] = [
            {
                "id": message.id,
                "role": message.role,
                "content": message.content,
                "created_at": message.created_at.isoformat() if message.created_at else None,
            }
            for message in messages
        ]
    return data


async def _load_session(db: AsyncSession, session_id: str, user: User) -> AgentSession:
    session_row = await db.get(AgentSession, session_id)
    if session_row is None:
        raise HTTPException(status_code=404, detail="会话不存在")
    await require_project_role(
        db, project_id=str(session_row.project_id), user=user, allowed_roles=READ_ROLES
    )
    return session_row


@router.get("/tools")
async def list_agent_tools(
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    return success_response(data={"items": await build_tool_catalog(db)})


@router.get("/context")
async def get_agent_context(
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
    await require_project_role(db, project_id=project_id, user=current_user, allowed_roles=READ_ROLES)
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
    else:
        query = select(AgentSession).where(AgentSession.user_id == str(current_user.id))
    query = query.order_by(AgentSession.updated_at.desc()).limit(max(1, min(page_size, 50)))
    rows = (await db.execute(query)).scalars().all()
    items = []
    for row in rows:
        steps = (row.state or {}).get("steps") or []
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
    # 自愈：后端重启会丢掉进程内的推进协程；前端轮询到这里时把推进重新挂起来。
    if session_row.status in {"planning", "running"}:
        asyncio.create_task(engine.run_until_done(str(session_row.id)))
    messages = (
        await db.execute(
            select(AgentMessage)
            .where(AgentMessage.session_id == str(session_row.id))
            .order_by(AgentMessage.created_at)
        )
    ).scalars().all()
    return success_response(data=_serialize_session(session_row, list(messages)))


@router.post("/sessions/{session_id}/messages")
async def post_message(
    session_id: str,
    payload: dict[str, Any],
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    session_row = await _load_session(db, session_id, current_user)
    content = str(payload.get("content") or "").strip()
    if not content:
        raise HTTPException(status_code=400, detail="消息不能为空")
    if session_row.status in {"planning", "running"}:
        raise HTTPException(status_code=409, detail="当前会话仍在执行，请等待完成或先取消")

    user_message = AgentMessage(session_id=str(session_row.id), role="user", content=content, meta={})
    db.add(user_message)
    auto_title = session_row.title in {"新会话", ""}
    if auto_title:
        session_row.title = content[:30]
    session_row.status = "planning"
    await db.commit()

    context = await build_project_context(db, str(session_row.project_id))
    issues: list[str] = []
    try:
        raw_text = await llm.chat(plan_mod.build_prompt(context, content))
        plan, issues = plan_mod.normalize_plan(llm.extract_json(raw_text), context)
    except Exception as exc:  # noqa: BLE001 - LLM 不可用时用确定性计划继续跑
        logger.warning("LLM 规划失败，降级为内置计划: %s", exc)
        plan = plan_mod.default_plan(context)
        issues = [f"大模型调用失败（{type(exc).__name__}），已使用平台内置计划继续执行"]

    if auto_title:
        # 用模型总结的意图做会话标题，比裸截用户原话更好认
        short = " ".join(str(plan.get("intent") or "").split())
        session_row.title = (short or content)[:40]

    steps = [
        {**step, "status": "pending", "task_id": None, "progress": 0, "outputs": None, "error": None}
        for step in plan["steps"]
    ]
    state = {
        "intent": plan["intent"],
        "narrative": plan["narrative"],
        "protein_id": plan.get("protein_id"),
        "steps": steps,
        "issues": issues,
        "_context": {"project": context.get("project")},
    }
    session_row.state = state
    session_row.status = "running"

    narrative = plan["narrative"] or plan["intent"]
    if issues:
        narrative += "\n\n（规划校验提示：" + "；".join(issues[:3]) + "）"
    assistant_message = AgentMessage(
        session_id=str(session_row.id),
        role="assistant",
        content=narrative,
        meta={"intent": plan["intent"], "issues": issues},
    )
    db.add(assistant_message)
    await db.commit()

    # 立刻推进一步，让前端拿到响应时第一步任务已经提交
    try:
        await engine.advance_once(db, str(session_row.id))
    except Exception:  # noqa: BLE001
        logger.exception("首步提交失败: %s", session_id)

    asyncio.create_task(engine.run_until_done(str(session_row.id)))

    messages = (
        await db.execute(
            select(AgentMessage)
            .where(AgentMessage.session_id == str(session_row.id))
            .order_by(AgentMessage.created_at)
        )
    ).scalars().all()
    return success_response(
        data={
            "message_id": user_message.id,
            "assistant_message_id": assistant_message.id,
            "session": _serialize_session(session_row, list(messages)),
        }
    )


@router.post("/sessions/{session_id}/cancel")
async def cancel_session(
    session_id: str,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    session_row = await _load_session(db, session_id, current_user)
    session_row.status = "canceled"
    state = dict(session_row.state or {})
    for step in state.get("steps") or []:
        if step.get("status") in {"pending", "waiting", "running"}:
            step["status"] = "skipped"
            step["message"] = "用户取消"
    session_row.state = state
    await db.commit()
    return success_response(data={"ok": True})
