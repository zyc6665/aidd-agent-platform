"""会话级审计与 run manifest：把「谁、在何时、基于什么证据做了什么」固化成
只追加的哈希链事件，替代散落在 ``agent_messages.meta`` 里的可变 JSON。

口径（对齐文献 P24 可追溯 / P25 可审计）：

- 事件只追加：``append_event`` 计算 ``event_hash = sha256(prev_hash + 规范载荷)``，
  形成会话内哈希链；``build_run_manifest`` 输出整链与校验结果；
- 审计绝不能反噬主流程：所有写入口都吞异常并打告警日志（``record_event_safe``），
  读接口（manifest）正常抛错；
- 事件载荷只存摘要与 ID（参数预览、结果状态、耗时），不存分子表原样与大文本。
"""

from __future__ import annotations

import hashlib
import json
import logging
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agent.models import AgentAuditEvent, AgentMessage, AgentSession
from app.common.time import utcnow

logger = logging.getLogger(__name__)

MAX_PAYLOAD_CHARS = 4000
MANIFEST_SCHEMA_VERSION = 1

# 事件类型常量（新增类型必须同步 README/文档口径，避免自由发挥）
KIND_TOOL_CALL = "tool_call"
KIND_PLAN_APPROVED = "plan_approved"
KIND_PLAN_REJECTED = "plan_rejected"
KIND_SKILL_INSTALL = "skill_install"


def _canonical_json(payload: dict[str, Any]) -> str:
    """规范化 JSON 序列化（不截断）。

    截断只在 ``_truncate_payload`` 中显式发生，保证「写入 DB 的 payload」与
    「参与 event_hash 计算的输入」完全一致，避免哈希与落库内容出现歧义。
    """
    return json.dumps(
        payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str
    )


def compute_event_hash(
    prev_hash: str,
    session_id: str,
    kind: str,
    plan_id: str | None,
    payload: dict[str, Any],
    created_at_iso: str,
) -> str:
    """计算事件哈希；入参 ``payload`` 必须是已截断后的最终落库内容。"""
    material = _canonical_json(
        {
            "prev": prev_hash,
            "session": session_id,
            "kind": kind,
            "plan": plan_id or "",
            "payload": payload,
            "ts": created_at_iso,
        }
    )
    return hashlib.sha256(material.encode("utf-8")).hexdigest()


def _truncate_payload(payload: dict[str, Any]) -> dict[str, Any]:
    """超限时返回明确的截断结构；保证截断结果自身序列化也不超过上限。"""
    text = _canonical_json(payload)
    if len(text) <= MAX_PAYLOAD_CHARS:
        return payload
    # 二分查找可容纳的最大预览前缀，确保 {"truncated": true, "preview": ...}
    # 的规范序列化长度同样不超过 MAX_PAYLOAD_CHARS（考虑 JSON 转义膨胀）。
    low, high = 0, len(text)
    while low < high:
        mid = (low + high + 1) // 2
        candidate = {"truncated": True, "preview": text[:mid]}
        if len(_canonical_json(candidate)) <= MAX_PAYLOAD_CHARS:
            low = mid
        else:
            high = mid - 1
    return {"truncated": True, "preview": text[:low]}


async def append_event(
    db: AsyncSession,
    *,
    session_id: str,
    project_id: str,
    kind: str,
    payload: dict[str, Any] | None = None,
    plan_id: str | None = None,
    actor_user_id: str | None = None,
) -> AgentAuditEvent:
    """在同一事务里追加一个哈希链事件（调用方负责 commit）。"""
    latest = await db.execute(
        select(AgentAuditEvent.event_hash)
        .where(AgentAuditEvent.session_id == session_id)
        .order_by(AgentAuditEvent.created_at.desc(), AgentAuditEvent.id.desc())
        .limit(1)
    )
    prev_hash = latest.scalar_one_or_none() or ""
    created_at = utcnow()
    clean_payload = _truncate_payload(payload or {})
    event = AgentAuditEvent(
        session_id=session_id,
        project_id=project_id,
        plan_id=plan_id,
        kind=kind,
        actor_user_id=actor_user_id,
        payload=clean_payload,
        prev_hash=prev_hash,
        event_hash=compute_event_hash(
            prev_hash, session_id, kind, plan_id, clean_payload, created_at.isoformat()
        ),
    )
    event.created_at = created_at
    event.updated_at = created_at
    db.add(event)
    return event


async def record_event_safe(
    session_factory: Any,
    **kwargs: Any,
) -> None:
    """独立短会话写审计事件；任何失败只告警，不打断业务流程。"""
    try:
        async with session_factory() as db:
            await append_event(db, **kwargs)
            await db.commit()
    except Exception as exc:  # noqa: BLE001 - 审计是旁路，禁止影响主流程
        logger.warning("agent audit append failed (%s): %s", kwargs.get("kind"), exc)


def verify_chain(events: list[AgentAuditEvent]) -> str | None:
    """校验哈希链，返回第一个断裂事件的 id；链完好返回 None。"""
    prev = ""
    for event in events:
        if event.prev_hash != prev:
            return event.id
        recomputed = compute_event_hash(
            event.prev_hash,
            event.session_id,
            event.kind,
            event.plan_id,
            event.payload,
            event.created_at.isoformat() if event.created_at else "",
        )
        if recomputed != event.event_hash:
            return event.id
        prev = event.event_hash
    return None


async def build_run_manifest(
    db: AsyncSession, session_id: str, *, plan_id: str | None = None
) -> dict[str, Any]:
    """汇总一次会话运行（可选按方案过滤）的可审计 manifest。"""
    session_row = await db.get(AgentSession, session_id)
    if session_row is None:
        raise ValueError(f"会话不存在: {session_id}")

    event_stmt = select(AgentAuditEvent).where(
        AgentAuditEvent.session_id == session_id
    )
    if plan_id:
        event_stmt = event_stmt.where(AgentAuditEvent.plan_id == plan_id)
    event_rows = await db.execute(
        event_stmt.order_by(AgentAuditEvent.created_at, AgentAuditEvent.id)
    )
    events = list(event_rows.scalars().all())

    message_rows = await db.execute(
        select(AgentMessage)
        .where(AgentMessage.session_id == session_id)
        .order_by(AgentMessage.created_at)
    )
    messages = list(message_rows.scalars().all())
    if plan_id:
        messages = [
            m for m in messages
            if not m.meta or not m.meta.get("plan_id") or str(m.meta.get("plan_id")) == str(plan_id)
        ]

    state = session_row.state or {}
    plans = [
        {
            "id": item.get("id"),
            "status": item.get("status"),
            "approved": bool(item.get("approved")),
            "rejected": bool(item.get("rejected")),
            "narrative": str(item.get("narrative") or "")[:400],
            "steps": [
                {
                    "key": step.get("key"),
                    "tool_slug": step.get("tool_slug"),
                    "status": step.get("status"),
                    "task_id": step.get("task_id"),
                }
                for step in (item.get("steps") or [])
                if isinstance(step, dict)
            ],
        }
        for item in (state.get("plans") or [])
        if isinstance(item, dict) and (not plan_id or str(item.get("id")) == str(plan_id))
    ]

    return {
        "schema_version": MANIFEST_SCHEMA_VERSION,
        "session_id": session_id,
        "project_id": session_row.project_id,
        "session_status": session_row.status,
        "generated_at": utcnow_iso(),
        "plans": plans,
        "messages": [
            {
                "id": m.id,
                "role": m.role,
                "created_at": m.created_at.isoformat() if m.created_at else None,
                "content_chars": len(m.content or ""),
                "kind": (m.meta or {}).get("kind"),
                "plan_id": (m.meta or {}).get("plan_id"),
            }
            for m in messages
        ],
        "events": [
            {
                "id": e.id,
                "kind": e.kind,
                "plan_id": e.plan_id,
                "actor_user_id": e.actor_user_id,
                "created_at": e.created_at.isoformat() if e.created_at else None,
                "payload": e.payload,
                "event_hash": e.event_hash,
            }
            for e in events
        ],
        "chain": {
            "length": len(events),
            "intact": verify_chain(events) is None,
            "broken_at": verify_chain(events),
        },
    }


def utcnow_iso() -> str:
    return utcnow().isoformat()
