"""智能体（演示版）HTTP 接口。

与既有 API 保持同一套约定：JWT 鉴权、项目成员校验、``success_response`` 信封。

交互形态（与 WorkBuddy 一致）：
- 对话：``POST /agent/sessions/{id}/messages`` —— 模型判断是「聊天」还是「排方案」；
- 审批：``POST /agent/sessions/{id}/approve`` —— 方案要人工确认后才提交真实任务；
- 流式：``GET /agent/sessions/{id}/events`` —— SSE 推送消息增量与步骤状态。
"""

from __future__ import annotations

import asyncio
import json
import logging
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import StreamingResponse
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agent import engine, llm, plan as plan_mod
from app.agent.context import build_project_context, build_tool_catalog
from app.agent.models import AgentMessage, AgentSession
from app.auth.dependencies import get_current_user
from app.common.responses import success_response
from app.database.session import async_session_factory, get_db
from app.models.tasks import Task
from app.models.users import User
from app.services.project_access import require_project_role
from app.tasks.cancellation import cancel_platform_task
from app.tasks.direct_runner import direct_task_runner

logger = logging.getLogger(__name__)

router = APIRouter()
READ_ROLES = {"viewer", "runner", "editor", "owner"}
BUSY_STATUSES = {"planning", "running"}


def _serialize_session(session_row: AgentSession, messages: list[AgentMessage] | None = None) -> dict[str, Any]:
    state = session_row.state or {}
    data: dict[str, Any] = {
        "id": session_row.id,
        "project_id": session_row.project_id,
        "title": session_row.title,
        "status": session_row.status,
        "approved": bool(state.get("approved")),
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
                    "params": step.get("params") or {},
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
        data["messages"] = [_serialize_message(message) for message in messages]
    return data


def _serialize_message(message: AgentMessage) -> dict[str, Any]:
    meta = message.meta or {}
    return {
        "id": message.id,
        "role": message.role,
        "content": message.content,
        "streaming": bool(meta.get("streaming")),
        "kind": meta.get("kind") or "text",
        "created_at": message.created_at.isoformat() if message.created_at else None,
    }


async def _load_session(db: AsyncSession, session_id: str, user: User) -> AgentSession:
    session_row = await db.get(AgentSession, session_id)
    if session_row is None:
        raise HTTPException(status_code=404, detail="会话不存在")
    await require_project_role(
        db, project_id=str(session_row.project_id), user=user, allowed_roles=READ_ROLES
    )
    return session_row


async def _history(db: AsyncSession, session_id: str) -> list[dict[str, str]]:
    rows = (
        await db.execute(
            select(AgentMessage)
            .where(AgentMessage.session_id == session_id)
            .order_by(AgentMessage.created_at)
        )
    ).scalars().all()
    return [{"role": row.role, "content": row.content} for row in rows if row.content]


async def _messages(db: AsyncSession, session_id: str) -> list[AgentMessage]:
    return list(
        (
            await db.execute(
                select(AgentMessage)
                .where(AgentMessage.session_id == session_id)
                .order_by(AgentMessage.created_at)
            )
        ).scalars().all()
    )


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
    if session_row.status in BUSY_STATUSES and (session_row.state or {}).get("approved"):
        asyncio.create_task(engine.run_until_done(str(session_row.id)))
    return success_response(data=_serialize_session(session_row, await _messages(db, session_id)))


@router.get("/sessions/{session_id}/events")
async def stream_session_events(
    session_id: str,
    request: Request,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """SSE：推送会话快照（消息增量 + 步骤状态），前端用它替代轮询。"""
    await _load_session(db, session_id, current_user)
    if (await db.get(AgentSession, session_id)).status in BUSY_STATUSES and (
        (await db.get(AgentSession, session_id)).state or {}
    ).get("approved"):
        pass  # 由 get_session 负责挂起推进，这里只读

    async def event_source():
        last_payload = ""
        # 0.35s 一帧：快于上游 token 间隔时前端看起来是「一跳一跳」，所以前端另有打字机补齐；
        # 这里保持较高帧率，让快模型也能顺滑增长。5200 帧 ≈ 30 分钟上限。
        for _ in range(5200):
            if await request.is_disconnected():
                break
            async with async_session_factory() as session:
                row = await session.get(AgentSession, session_id)
                if row is None:
                    yield "event: error\ndata: {\"detail\":\"会话不存在\"}\n\n"
                    break
                payload = json.dumps(
                    _serialize_session(row, await _messages(session, session_id)),
                    ensure_ascii=False,
                )
                status = row.status
            if payload != last_payload:
                last_payload = payload
                yield f"event: snapshot\ndata: {payload}\n\n"
            else:
                yield ": ping\n\n"
            if status in {"success", "failed", "canceled"}:
                break
            await asyncio.sleep(0.35)

    return StreamingResponse(
        event_source(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


async def _stream_assistant_reply(session_id: str, message_id: str, prompt: list[dict[str, str]]) -> None:
    """后台流式生成回答：逐段写入 agent_messages，前端通过 SSE 看到文字增长。"""
    buffer = ""
    try:
        async for delta in llm.chat_stream(prompt):
            buffer += delta
            async with async_session_factory() as session:
                row = await session.get(AgentMessage, message_id)
                if row is None:
                    return
                row.content = buffer
                row.meta = {"streaming": True, "kind": "text"}
                await session.commit()
    except Exception:  # noqa: BLE001 - 流式失败时退回一次性调用
        logger.warning("流式回答失败，退回一次性生成", exc_info=True)
        try:
            buffer = await llm.chat(prompt)
        except Exception:  # noqa: BLE001
            buffer = buffer or "抱歉，这次没能生成回复，请稍后再试。"
    finally:
        async with async_session_factory() as session:
            row = await session.get(AgentMessage, message_id)
            if row is not None:
                row.content = buffer or "抱歉，这次没能生成回复，请稍后再试。"
                row.meta = {"streaming": False, "kind": "text"}
                await session.commit()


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
    if session_row.status in BUSY_STATUSES:
        raise HTTPException(status_code=409, detail="当前会话仍在执行，请等待完成或先取消")

    auto_title = session_row.title in {"新会话", ""}
    db.add(AgentMessage(session_id=str(session_row.id), role="user", content=content, meta={}))
    if auto_title:
        session_row.title = content[:30]
    session_row.status = "planning"
    # 注意：这里不清空上一轮的计划与产物。多轮追问要能继续看到/分析已跑出的结果；
    # 只有在真的产出新计划时（plan 分支）才整体替换 state。
    await db.commit()

    context = await build_project_context(db, str(session_row.project_id))
    history = await _history(db, str(session_row.id))
    session_results = plan_mod.describe_session_results((session_row.state or {}).get("steps") or [])
    prompt = plan_mod.build_prompt(context, content, history, session_results)

    issues: list[str] = []
    try:
        raw_text = await llm.chat(prompt)
        plan, issues = plan_mod.normalize_plan(llm.extract_json(raw_text), context, content)
    except Exception as exc:  # noqa: BLE001 - LLM 不可用时用确定性计划继续
        logger.warning("LLM 规划失败，降级为内置计划: %s", exc)
        plan = plan_mod.default_plan(context)
        plan["reply"] = plan.pop("narrative", "")
        plan["mode"] = "plan"
        issues = [f"大模型调用失败（{type(exc).__name__}），已使用平台内置方案"]

    if auto_title:
        short = " ".join(str(plan.get("intent") or content).split())
        session_row.title = (short or content)[:40]

    assistant_message = AgentMessage(
        session_id=str(session_row.id),
        role="assistant",
        content=str(plan.get("reply") or "")[:4000],
        meta={"intent": plan.get("intent") or "", "issues": issues, "kind": plan.get("mode")},
    )

    if plan.get("mode") == "chat":
        # 聊天模式：先落一条空消息占位，再后台流式补内容
        assistant_message.content = ""
        assistant_message.meta = {"streaming": True, "kind": "chat", "issues": issues}
        session_row.status = "idle"
        db.add(assistant_message)
        await db.commit()
        await db.refresh(assistant_message)
        asyncio.create_task(
            _stream_assistant_reply(
                str(session_row.id),
                str(assistant_message.id),
                plan_mod.build_chat_prompt(context, content, history, session_results),
            )
        )
        return success_response(
            data={
                "mode": "chat",
                "session": _serialize_session(session_row, await _messages(db, session_id)),
            }
        )

    steps = [
        {
            **step,
            "status": "pending",
            "task_id": None,
            "progress": 0,
            "outputs": None,
            "error": None,
            "message": "等待确认",
        }
        for step in plan["steps"]
    ]
    state = {
        "intent": plan.get("intent") or "",
        "narrative": plan.get("reply") or "",
        "protein_id": plan.get("protein_id"),
        "steps": steps,
        "issues": issues,
        "approved": False,
        "_context": {"project": context.get("project")},
    }
    session_row.state = state
    session_row.status = "awaiting_approval"
    if issues:
        assistant_message.content = (
            str(plan.get("reply") or "")
            + "\n\n（规划校验提示：" + "；".join(issues[:3]) + "）"
        )
    db.add(assistant_message)
    await db.commit()
    return success_response(
        data={
            "mode": "plan",
            "session": _serialize_session(session_row, await _messages(db, session_id)),
        }
    )


@router.post("/sessions/{session_id}/approve")
async def approve_plan(
    session_id: str,
    payload: dict[str, Any] | None = None,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """人工确认方案：确认后才把真实任务提交到平台。"""
    session_row = await _load_session(db, session_id, current_user)
    action = str((payload or {}).get("action") or "approve").strip()
    if session_row.status != "awaiting_approval":
        raise HTTPException(status_code=409, detail="当前没有待确认的方案")

    state = dict(session_row.state or {})
    if action == "reject":
        for step in state.get("steps") or []:
            if step.get("status") == "pending":
                step["status"] = "skipped"
                step["message"] = "用户未采纳该方案"
        state["approved"] = False
        session_row.state = state
        session_row.status = "canceled"
        db.add(
            AgentMessage(
                session_id=str(session_row.id),
                role="assistant",
                content="方案已取消。你可以告诉我要调整哪一步，我再给一版。",
                meta={"kind": "text"},
            )
        )
        await db.commit()
        return success_response(data=_serialize_session(session_row, await _messages(db, session_id)))

    state["approved"] = True
    for step in state.get("steps") or []:
        if step.get("status") == "pending":
            step["message"] = "已确认，等待调度"
    session_row.state = state
    session_row.status = "running"
    db.add(
        AgentMessage(
            session_id=str(session_row.id),
            role="assistant",
            content="方案已确认，开始提交平台任务，我会逐步汇报每一步结果。",
            meta={"kind": "text"},
        )
    )
    await db.commit()

    try:
        await engine.advance_once(db, str(session_row.id))
    except Exception:  # noqa: BLE001
        logger.exception("首步提交失败: %s", session_id)
    asyncio.create_task(engine.run_until_done(str(session_row.id)))
    return success_response(data=_serialize_session(session_row, await _messages(db, session_id)))


@router.post("/sessions/{session_id}/cancel")
async def cancel_session(    session_id: str,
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
    session_row = await _load_session(db, session_id, current_user)
    state = dict(session_row.state or {})
    for step in state.get("steps") or []:
        task_id = step.get("task_id")
        if not task_id or step.get("status") not in {"waiting", "running"}:
            continue
        try:
            task = (
                await db.execute(select(Task).where(Task.id == task_id))
            ).scalar_one_or_none()
            if task is None:
                continue
            await cancel_platform_task(
                db, task=task, current_user=current_user, direct_runner=direct_task_runner
            )
        except Exception:  # noqa: BLE001
            logger.exception("删除会话时取消任务失败: %s", task_id)

    await db.execute(delete(AgentMessage).where(AgentMessage.session_id == session_id))
    await db.delete(session_row)
    await db.commit()
    return success_response(data={"ok": True, "deleted": session_id}, message="会话已删除")
