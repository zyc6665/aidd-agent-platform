"""智能体审计层（agent/audit.py）测试。

覆盖：哈希链构造与篡改检测、record_event_safe 的旁路容错、
build_run_manifest 的快照与链校验。用内存 SQLite 直接建 agent 三张表。
"""

from __future__ import annotations

import uuid

import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.agent import audit as audit_mod
from app.agent.models import AgentAuditEvent, AgentMessage, AgentSession
from app.database.base import Base


@pytest_asyncio.fixture
async def db():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(
            Base.metadata.create_all,
            tables=[
                AgentSession.__table__,
                AgentMessage.__table__,
                AgentAuditEvent.__table__,
            ],
        )
    session_factory = async_sessionmaker(engine, expire_on_commit=False)
    async with session_factory() as session:
        yield session
    await engine.dispose()


@pytest_asyncio.fixture
async def session_row(db: AsyncSession):
    row = AgentSession(
        id=str(uuid.uuid4()),
        project_id="p-1",
        user_id="u-1",
        title="审计测试",
        status="idle",
        state={"plans": [], "active_plan_id": None},
    )
    db.add(row)
    await db.commit()
    return row


def test_compute_event_hash_deterministic_and_key_order_free():
    a = audit_mod.compute_event_hash("", "s1", "tool_call", None, {"x": 1, "y": 2}, "T")
    b = audit_mod.compute_event_hash("", "s1", "tool_call", None, {"y": 2, "x": 1}, "T")
    c = audit_mod.compute_event_hash("", "s1", "tool_call", None, {"x": 1, "y": 3}, "T")
    assert a == b and a != c


def test_compute_event_hash_does_not_truncate_payload():
    """哈希输入不得在 4000 字符处静默截断，否则长 payload 尾部差异会碰撞。"""
    big_a = {"blob": "a" * (audit_mod.MAX_PAYLOAD_CHARS * 2)}
    big_b = {"blob": "a" * (audit_mod.MAX_PAYLOAD_CHARS * 2 - 1) + "b"}
    h_a = audit_mod.compute_event_hash("", "s1", "tool_call", None, big_a, "T")
    h_b = audit_mod.compute_event_hash("", "s1", "tool_call", None, big_b, "T")
    assert h_a != h_b


def test_truncate_payload_shrinks_large_payload_with_explicit_marker():
    big = {
        "tool": "query_molecule_table",
        "rows": [{"smiles": "C" * 100, "score": i} for i in range(100)],
    }
    assert len(audit_mod._canonical_json(big)) > audit_mod.MAX_PAYLOAD_CHARS

    truncated = audit_mod._truncate_payload(big)
    assert truncated["truncated"] is True
    assert isinstance(truncated["preview"], str) and truncated["preview"]
    assert len(audit_mod._canonical_json(truncated)) <= audit_mod.MAX_PAYLOAD_CHARS
    assert "rows" not in truncated

    small = {"tool": "get_task_logs"}
    assert audit_mod._truncate_payload(small) == small


@pytest.mark.asyncio
async def test_append_event_chain_and_verify(db: AsyncSession, session_row):
    e1 = await audit_mod.append_event(
        db,
        session_id=session_row.id,
        project_id="p-1",
        kind=audit_mod.KIND_TOOL_CALL,
        payload={"tool": "get_task_logs"},
    )
    e2 = await audit_mod.append_event(
        db,
        session_id=session_row.id,
        project_id="p-1",
        kind=audit_mod.KIND_PLAN_APPROVED,
        plan_id="plan-9",
        payload={"steps": 3},
    )
    await db.commit()
    assert e1.prev_hash == ""
    assert e2.prev_hash == e1.event_hash
    events = [e1, e2]
    assert audit_mod.verify_chain(events) is None

    e2.payload = {"steps": 999}  # 模拟事后篡改
    assert audit_mod.verify_chain(events) == e2.id


@pytest.mark.asyncio
async def test_append_event_truncates_large_payload_and_chain_verifies(
    db: AsyncSession, session_row
):
    big_payload = {
        "tool": "query_molecule_table",
        "rows": [{"smiles": "C" * 80, "score": i} for i in range(120)],
    }
    assert len(audit_mod._canonical_json(big_payload)) > audit_mod.MAX_PAYLOAD_CHARS

    event = await audit_mod.append_event(
        db,
        session_id=session_row.id,
        project_id="p-1",
        kind=audit_mod.KIND_TOOL_CALL,
        payload=big_payload,
    )
    second = await audit_mod.append_event(
        db,
        session_id=session_row.id,
        project_id="p-1",
        kind=audit_mod.KIND_PLAN_APPROVED,
        payload={"steps": 1},
    )
    await db.commit()
    await db.refresh(event)

    stored = event.payload
    assert stored["truncated"] is True
    assert "preview" in stored and "rows" not in stored
    assert len(audit_mod._canonical_json(stored)) <= audit_mod.MAX_PAYLOAD_CHARS
    # 落库 payload 与哈希输入一致：用落库内容重算可复现同一 event_hash
    assert event.event_hash == audit_mod.compute_event_hash(
        event.prev_hash,
        event.session_id,
        event.kind,
        event.plan_id,
        stored,
        event.created_at.isoformat(),
    )
    assert audit_mod.verify_chain([event, second]) is None


@pytest.mark.asyncio
async def test_record_event_safe_swallows_failure():
    class BrokenFactory:
        def __call__(self):
            raise RuntimeError("db down")

    await audit_mod.record_event_safe(
        BrokenFactory(),
        session_id="s",
        project_id="p",
        kind=audit_mod.KIND_TOOL_CALL,
    )  # 不抛异常即通过


@pytest.mark.asyncio
async def test_build_run_manifest_snapshot(db: AsyncSession, session_row):
    session_row.state = {
        "plans": [
            {
                "id": "plan-1",
                "status": "success",
                "approved": True,
                "narrative": "结构预测→对接",
                "steps": [
                    {"key": "s1", "tool_slug": "boltz2-structure", "status": "success", "task_id": "t1"},
                ],
            }
        ],
        "active_plan_id": "plan-1",
    }
    db.add(
        AgentMessage(
            session_id=session_row.id,
            role="assistant",
            content="方案已确认",
            meta={"kind": "text", "plan_id": "plan-1"},
        )
    )
    await audit_mod.append_event(
        db,
        session_id=session_row.id,
        project_id="p-1",
        kind=audit_mod.KIND_PLAN_APPROVED,
        plan_id="plan-1",
        payload={"steps_edited": False},
    )
    await db.commit()

    manifest = await audit_mod.build_run_manifest(db, session_row.id)
    assert manifest["schema_version"] == audit_mod.MANIFEST_SCHEMA_VERSION
    assert manifest["session_id"] == session_row.id
    assert manifest["plans"][0]["id"] == "plan-1"
    assert manifest["plans"][0]["steps"][0]["tool_slug"] == "boltz2-structure"
    assert len(manifest["messages"]) >= 1
    assert [e["kind"] for e in manifest["events"]] == [audit_mod.KIND_PLAN_APPROVED]
    assert manifest["chain"]["length"] == 1 and manifest["chain"]["intact"] is True

    filtered = await audit_mod.build_run_manifest(db, session_row.id, plan_id="other")
    assert filtered["events"] == [] and filtered["plans"] == []

    with pytest.raises(ValueError):
        await audit_mod.build_run_manifest(db, "missing-session")
