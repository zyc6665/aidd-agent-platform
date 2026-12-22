"""DEV05 研究运行时持久化：迁移账本、服务幂等预留与 API 回归测试。

覆盖：
- 迁移 20261220_04：固定结构签名、baseline 预建接纳（revision=20260624_01
  ownership=baseline 表+列行）、缺失建表（revision=20261220_04 ownership=migration）、
  结构不一致拒绝且零 DDL、降级清理后重升级；
- 服务：业务键幂等预留（不二次预留/不重复流水）、中断回滚无半成品、余额不足/
  已撤销拒绝、按业务键找回与预算对账；
- API：state 初始/授权后快照、authorize 202/幂等重放/409/422/403/404、events SSE
  游标与序号、revoke 202/unsettled_jobs/保留预留/重放幂等、跨项目隔离。
"""

from __future__ import annotations

import importlib.util
import json
import os
import shutil
import sqlite3
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
import pytest_asyncio
from fastapi import Header, HTTPException
from sqlalchemy import CheckConstraint, delete, func, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from app.auth.dependencies import get_current_user
from app.common.time import utcnow
from app.config import settings
from app.database.base import Base
from app.database.session import get_db
from app.main import app
from app.models.campaigns import Campaign, CampaignGrant, CampaignRevision
from app.models.projects import Organization, Project, ProjectMember
from app.models.research_runtime import (
    BudgetAccount,
    BudgetEntry,
    CampaignEvent,
    ExecutionIntent,
)
from app.models.users import User, UserRole, UserStatus
from app.services.campaigns import runtime as runtime_service
from app.services.campaigns.compiler import compute_plan_digest
from app.services.campaigns.creation import campaign_revision_digest

OWNER_TOKEN = "owner-token"
VIEWER_TOKEN = "viewer-token"
EDITOR_TOKEN = "editor-token"
OUTSIDER_TOKEN = "outsider-token"

PROJECT_ROOT = Path(__file__).resolve().parents[1]
BACKEND_ROOT = PROJECT_ROOT / "apps" / "api"
ALEMBIC_INI = BACKEND_ROOT / "alembic.ini"
MIGRATION_FILE = (
    BACKEND_ROOT / "alembic" / "versions" / "20261220_04_research_runtime.py"
)
HEAD_REVISION = "20261220_04"
#: 全局迁移链当前 head（DEV12 起为 20261220_05）；本文件迁移断言仍按 04 语义。
CURRENT_HEAD_REVISION = "20261220_05"
PREVIOUS_REVISION = "20261220_03"
BASELINE_REVISION = "20260624_01"
OWNERSHIP_TABLE = "arch_v2_table_ownership"


# ---------------------------------------------------------------------------
# 通用测试夹具（SQLite 内存库 + ASGI 客户端）
# ---------------------------------------------------------------------------


@pytest_asyncio.fixture
async def db_session() -> AsyncSession:
    engine = create_async_engine(
        "sqlite+aiosqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    session_factory = async_sessionmaker(engine, expire_on_commit=False, autoflush=False)
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    async with session_factory() as session:
        await session.execute(text("PRAGMA foreign_keys=ON"))
        yield session
    await engine.dispose()


async def _create_user(db: AsyncSession, email: str, username: str) -> User:
    user = User(
        email=email,
        username=username,
        password_hash="test-hash",
        display_name=username,
        role=UserRole.USER.value,
        status=UserStatus.ACTIVE.value,
    )
    db.add(user)
    await db.commit()
    await db.refresh(user)
    return user


@pytest_asyncio.fixture
async def users(db_session: AsyncSession) -> dict[str, User]:
    return {
        "owner": await _create_user(db_session, "owner@example.com", "owner"),
        "viewer": await _create_user(db_session, "viewer@example.com", "viewer"),
        "editor": await _create_user(db_session, "editor@example.com", "editor"),
        "outsider": await _create_user(db_session, "outsider@example.com", "outsider"),
    }


@pytest_asyncio.fixture
async def project_env(
    db_session: AsyncSession, users: dict[str, User]
) -> SimpleNamespace:
    organization = Organization(name="Research Org", slug="research-org")
    db_session.add(organization)
    await db_session.flush()
    project = Project(
        organization_id=str(organization.id),
        created_by=str(users["owner"].id),
        name="RIPK1 研究项目",
        goal="Identify RIPK1 inhibitors",
    )
    other_project = Project(
        organization_id=str(organization.id),
        created_by=str(users["owner"].id),
        name="隔离项目 B",
        goal="另一个目标",
    )
    db_session.add_all([project, other_project])
    await db_session.flush()
    db_session.add_all(
        [
            ProjectMember(
                project_id=str(project.id),
                user_id=str(users["owner"].id),
                role="owner",
            ),
            ProjectMember(
                project_id=str(project.id),
                user_id=str(users["viewer"].id),
                role="viewer",
            ),
            ProjectMember(
                project_id=str(project.id),
                user_id=str(users["editor"].id),
                role="editor",
            ),
        ]
    )
    await db_session.commit()
    return SimpleNamespace(
        project_id=str(project.id),
        other_project_id=str(other_project.id),
        users=users,
    )


@pytest_asyncio.fixture
async def api_client(db_session: AsyncSession, users: dict[str, User]):
    async def override_get_db():
        yield db_session

    token_to_user = {
        OWNER_TOKEN: "owner",
        VIEWER_TOKEN: "viewer",
        EDITOR_TOKEN: "editor",
        OUTSIDER_TOKEN: "outsider",
    }

    async def override_get_current_user(
        authorization: str | None = Header(default=None),
    ) -> User:
        token = (authorization or "").removeprefix("Bearer ")
        key = token_to_user.get(token)
        if key is None:
            raise HTTPException(status_code=401, detail="未提供认证凭证")
        return users[key]

    app.dependency_overrides[get_db] = override_get_db
    app.dependency_overrides[get_current_user] = override_get_current_user
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        yield client
    app.dependency_overrides.clear()


@pytest.fixture
def research_mode_enabled(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "AIDD_RESEARCH_MODE_ENABLED", True, raising=False)


def _headers(token: str = OWNER_TOKEN, *, key: str | None = None) -> dict[str, str]:
    headers = {"Authorization": f"Bearer {token}"}
    if key is not None:
        headers["X-Idempotency-Key"] = key
    return headers


async def _post_campaign(
    client: httpx.AsyncClient,
    project_id: str,
    *,
    token: str = OWNER_TOKEN,
    key: str = "dev05-create",
    goal: str = "设计 RIPK1 抑制剂",
    snapshot_ref: str = "snap-1",
) -> httpx.Response:
    return await client.post(
        f"/api/v1/projects/{project_id}/campaigns",
        headers=_headers(token, key=key),
        json={"goal": goal, "snapshot_ref": snapshot_ref},
    )


async def _count(db: AsyncSession, model) -> int:
    return int((await db.execute(select(func.count()).select_from(model))).scalar_one())


async def _load_current_plan_digest(db: AsyncSession, campaign_id: str) -> str:
    campaign = (
        await db.execute(
            select(Campaign)
            .where(Campaign.id == campaign_id)
            .execution_options(populate_existing=True)
        )
    ).scalar_one()
    revision = (
        await db.execute(
            select(CampaignRevision)
            .where(
                CampaignRevision.campaign_id == campaign_id,
                CampaignRevision.revision == campaign.current_revision,
            )
            .execution_options(populate_existing=True)
        )
    ).scalar_one()
    return runtime_service.campaign_plan_digest(campaign, revision)


async def _create_campaign(
    client: httpx.AsyncClient,
    db: AsyncSession,
    project_env: SimpleNamespace,
    *,
    key: str = "dev05-create",
) -> tuple[str, str]:
    response = await _post_campaign(client, project_env.project_id, key=key)
    assert response.status_code == 201, response.text
    campaign_id = response.json()["data"]["campaign_id"]
    digest = await _load_current_plan_digest(db, campaign_id)
    return campaign_id, digest


def _authorize_body(
    digest: str,
    *,
    expected_revision: int = 1,
    scope_ref: str = "scope:test:1",
    budget_limit: int = 10,
) -> dict:
    return {
        "expected_revision": expected_revision,
        "plan_digest": digest,
        "scope_ref": scope_ref,
        "budget_limit": budget_limit,
    }


async def _post_authorize(
    client: httpx.AsyncClient,
    campaign_id: str,
    body: dict,
    *,
    token: str = OWNER_TOKEN,
    key: str | None = "dev05-auth",
) -> httpx.Response:
    return await client.post(
        f"/api/v1/campaigns/{campaign_id}/authorize",
        headers=_headers(token, key=key),
        json=body,
    )


def _parse_sse(body: str) -> list[dict]:
    frames: list[dict] = []
    for chunk in body.split("\n\n"):
        if not chunk.strip():
            continue
        frame: dict = {}
        for line in chunk.splitlines():
            if line.startswith("id: "):
                frame["id"] = int(line[len("id: ") :])
            elif line.startswith("event: "):
                frame["event"] = line[len("event: ") :]
            elif line.startswith("data: "):
                frame["data"] = json.loads(line[len("data: ") :])
        frames.append(frame)
    return frames


async def _seed_campaign_record(
    db: AsyncSession, *, project_id: str, owner_id: str, goal: str = "隔离目标"
) -> tuple[str, int]:
    campaign = Campaign(
        project_id=project_id,
        owner_id=owner_id,
        status="draft",
        current_revision=1,
        event_seq=0,
    )
    db.add(campaign)
    await db.flush()
    revision = CampaignRevision(
        campaign_id=str(campaign.id),
        revision=1,
        parent_rev=None,
        goal=goal,
        snapshot_ref="snap-isolated",
        hard={},
        preferences={},
        digest=campaign_revision_digest(goal=goal, snapshot_ref="snap-isolated"),
        actor_id=owner_id,
    )
    db.add(revision)
    await db.commit()
    return str(campaign.id), 1


async def _seed_grant(
    db: AsyncSession,
    project_env: SimpleNamespace,
    *,
    limit: int = 10,
    revoked: bool = False,
    spent: int = 0,
) -> SimpleNamespace:
    owner = project_env.users["owner"]
    goal = "设计抑制剂（服务测试）"
    snapshot_ref = "snap-seed"
    campaign = Campaign(
        project_id=project_env.project_id,
        owner_id=str(owner.id),
        status="draft",
        current_revision=1,
        event_seq=0,
    )
    db.add(campaign)
    await db.flush()
    revision = CampaignRevision(
        campaign_id=str(campaign.id),
        revision=1,
        parent_rev=None,
        goal=goal,
        snapshot_ref=snapshot_ref,
        hard={},
        preferences={},
        digest=campaign_revision_digest(goal=goal, snapshot_ref=snapshot_ref),
        actor_id=str(owner.id),
    )
    db.add(revision)
    await db.flush()
    scope = runtime_service.build_scope(
        scope_ref="scope:seed:1",
        project_id=project_env.project_id,
        campaign_id=str(campaign.id),
        revision=1,
        input_refs=[snapshot_ref],
    )
    grant = CampaignGrant(
        campaign_id=str(campaign.id),
        base_revision=1,
        actor_id=str(owner.id),
        scope=scope,
        digest=runtime_service.scope_sha256(scope),
        expires_at=None,
        revoked_at=utcnow() if revoked else None,
    )
    db.add(grant)
    await db.flush()
    account = BudgetAccount(
        grant_id=str(grant.id),
        resource=runtime_service.RESOURCE_COMPUTE_UNITS,
        unit=None,
        limit=limit,
        reserved=0,
        spent=spent,
    )
    db.add(account)
    await db.commit()
    plan_digest = runtime_service.campaign_plan_digest(campaign, revision)
    return SimpleNamespace(
        campaign_id=str(campaign.id),
        grant_id=str(grant.id),
        account_id=str(account.id),
        plan_digest=plan_digest,
    )


# ---------------------------------------------------------------------------
# API：state / authorize / events / revoke
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_state_snapshot_initial_and_after_authorize(
    api_client: httpx.AsyncClient,
    db_session: AsyncSession,
    project_env: SimpleNamespace,
    research_mode_enabled: None,
) -> None:
    campaign_id, digest = await _create_campaign(
        api_client, db_session, project_env, key="state-create"
    )

    initial = await api_client.get(
        f"/api/v1/campaigns/{campaign_id}", headers=_headers(OWNER_TOKEN)
    )
    assert initial.status_code == 200, initial.text
    data = initial.json()["data"]
    assert set(data) == {
        "status",
        "revision",
        "last_seq",
        "budget",
        "recommendation_version",
    }
    assert data == {
        "status": "draft",
        "revision": 1,
        "last_seq": 0,
        "budget": None,
        "recommendation_version": None,
    }

    viewer_read = await api_client.get(
        f"/api/v1/campaigns/{campaign_id}", headers=_headers(VIEWER_TOKEN)
    )
    assert viewer_read.status_code == 200, viewer_read.text

    authorized = await _post_authorize(
        api_client,
        campaign_id,
        _authorize_body(digest, budget_limit=12),
        key="state-auth",
    )
    assert authorized.status_code == 202, authorized.text

    after = await api_client.get(
        f"/api/v1/campaigns/{campaign_id}", headers=_headers(OWNER_TOKEN)
    )
    assert after.status_code == 200, after.text
    after_data = after.json()["data"]
    assert after_data == {
        "status": "active",
        "revision": 1,
        "last_seq": 1,
        "budget": {"limit": 12, "reserved": 0, "spent": 0},
        "recommendation_version": None,
    }


@pytest.mark.asyncio
async def test_authorize_persists_grant_budget_intent_event_and_is_idempotent(
    api_client: httpx.AsyncClient,
    db_session: AsyncSession,
    project_env: SimpleNamespace,
    research_mode_enabled: None,
) -> None:
    campaign_id, digest = await _create_campaign(
        api_client, db_session, project_env, key="auth-create"
    )
    body = _authorize_body(digest, budget_limit=10, scope_ref="scope:campaign:1")

    first = await _post_authorize(
        api_client, campaign_id, body, key="auth-idem-key"
    )
    assert first.status_code == 202, first.text
    payload = first.json()
    assert payload["code"] == 202
    data = payload["data"]
    assert set(data) == {"grant_id", "intent_id", "state"}
    assert data["state"] == "accepted"
    grant_id = data["grant_id"]
    intent_id = data["intent_id"]

    campaign = (
        await db_session.execute(
            select(Campaign)
            .where(Campaign.id == campaign_id)
            .execution_options(populate_existing=True)
        )
    ).scalar_one()
    assert campaign.status == "active"
    assert campaign.event_seq == 1

    grants = (
        await db_session.execute(
            select(CampaignGrant)
            .where(CampaignGrant.campaign_id == campaign_id)
            .execution_options(populate_existing=True)
        )
    ).scalars().all()
    assert len(grants) == 1
    grant = grants[0]
    assert str(grant.id) == grant_id
    assert grant.base_revision == 1
    assert grant.actor_id == str(project_env.users["owner"].id)
    assert grant.expires_at is None
    assert grant.revoked_at is None
    assert grant.scope["scope_ref"] == "scope:campaign:1"
    assert grant.scope["project_id"] == project_env.project_id
    assert grant.scope["campaign_id"] == campaign_id
    assert grant.scope["revision"] == 1
    assert grant.scope["input_refs"] == ["snap-1"]
    assert grant.digest == runtime_service.scope_sha256(grant.scope)

    accounts = (
        await db_session.execute(
            select(BudgetAccount)
            .where(BudgetAccount.grant_id == grant_id)
            .execution_options(populate_existing=True)
        )
    ).scalars().all()
    assert len(accounts) == 1
    assert accounts[0].resource == "compute_units"
    assert (accounts[0].limit, accounts[0].reserved, accounts[0].spent) == (10, 0, 0)

    intents = (
        await db_session.execute(
            select(ExecutionIntent)
            .where(ExecutionIntent.id == intent_id)
            .execution_options(populate_existing=True)
        )
    ).scalars().all()
    assert len(intents) == 1
    intent = intents[0]
    assert intent.business_key == f"authorize:{campaign_id}:{grant_id}:{digest}"
    assert intent.step_key == "authorize"
    assert intent.attempt == 1
    assert intent.state == "reserved"
    assert intent.reserved_units == 0
    assert intent.plan_digest == digest

    events = (
        await db_session.execute(
            select(CampaignEvent)
            .where(CampaignEvent.campaign_id == campaign_id)
            .order_by(CampaignEvent.seq.asc())
            .execution_options(populate_existing=True)
        )
    ).scalars().all()
    assert [(event.seq, event.type) for event in events] == [
        (1, "campaign.grant_accepted")
    ]
    assert events[0].data == {
        "grant_id": grant_id,
        "intent_id": intent_id,
        "plan_digest": digest,
        "budget_limit": 10,
    }

    # 同键同文重放：返回首响快照（202 + 同 body），不新增任何记录。
    replay = await _post_authorize(
        api_client, campaign_id, body, key="auth-idem-key"
    )
    assert replay.status_code == 202, replay.text
    assert replay.json() == payload
    assert await _count(db_session, CampaignGrant) == 1
    assert await _count(db_session, BudgetAccount) == 1
    assert await _count(db_session, ExecutionIntent) == 1
    assert await _count(db_session, CampaignEvent) == 1

    # 同键异文：409（幂等装饰器语义）。
    conflict = await _post_authorize(
        api_client,
        campaign_id,
        _authorize_body(digest, budget_limit=20, scope_ref="scope:campaign:1"),
        key="auth-idem-key",
    )
    assert conflict.status_code == 409, conflict.text
    assert conflict.json()["code"] == 40905
    assert await _count(db_session, CampaignGrant) == 1
    assert await _count(db_session, CampaignEvent) == 1

    # 缺幂等头：422。
    missing = await _post_authorize(
        api_client, campaign_id, body, key=None
    )
    assert missing.status_code == 422
    assert await _count(db_session, CampaignGrant) == 1


@pytest.mark.asyncio
async def test_authorize_rejects_stale_revision_and_plan_drift_without_writes(
    api_client: httpx.AsyncClient,
    db_session: AsyncSession,
    project_env: SimpleNamespace,
    research_mode_enabled: None,
) -> None:
    campaign_id, digest = await _create_campaign(
        api_client, db_session, project_env, key="drift-create"
    )

    stale = await _post_authorize(
        api_client,
        campaign_id,
        _authorize_body(digest, expected_revision=2),
        key="stale-key",
    )
    assert stale.status_code == 409, stale.text
    assert stale.json()["detail"]["reason"] == "STALE_REVISION"
    assert stale.json()["detail"]["fields"] == ["expected_revision"]

    drift = await _post_authorize(
        api_client,
        campaign_id,
        _authorize_body("b" * 64),
        key="drift-key",
    )
    assert drift.status_code == 409, drift.text
    assert drift.json()["detail"]["reason"] == "PLAN_DRIFT"
    assert drift.json()["detail"]["fields"] == ["plan_digest"]

    assert await _count(db_session, CampaignGrant) == 0
    assert await _count(db_session, BudgetAccount) == 0
    assert await _count(db_session, ExecutionIntent) == 0
    assert await _count(db_session, CampaignEvent) == 0
    campaign = (
        await db_session.execute(
            select(Campaign)
            .where(Campaign.id == campaign_id)
            .execution_options(populate_existing=True)
        )
    ).scalar_one()
    assert campaign.status == "draft"
    assert campaign.event_seq == 0


@pytest.mark.asyncio
async def test_authorize_permissions_and_cross_project_isolation(
    api_client: httpx.AsyncClient,
    db_session: AsyncSession,
    project_env: SimpleNamespace,
    research_mode_enabled: None,
) -> None:
    campaign_id, digest = await _create_campaign(
        api_client, db_session, project_env, key="perm-create"
    )
    body = _authorize_body(digest)

    viewer = await _post_authorize(
        api_client, campaign_id, body, token=VIEWER_TOKEN, key="perm-viewer"
    )
    assert viewer.status_code == 403, viewer.text

    outsider_get = await api_client.get(
        f"/api/v1/campaigns/{campaign_id}", headers=_headers(OUTSIDER_TOKEN)
    )
    assert outsider_get.status_code in {403, 404}
    assert outsider_get.status_code == 404

    outsider_auth = await _post_authorize(
        api_client, campaign_id, body, token=OUTSIDER_TOKEN, key="perm-outsider"
    )
    assert outsider_auth.status_code in {403, 404}
    assert outsider_auth.status_code == 404

    missing = await api_client.get(
        "/api/v1/campaigns/no-such-campaign", headers=_headers(OWNER_TOKEN)
    )
    assert missing.status_code == 404
    missing_auth = await _post_authorize(
        api_client, "no-such-campaign", body, key="perm-missing"
    )
    assert missing_auth.status_code == 404

    other_campaign_id, _ = await _seed_campaign_record(
        db_session,
        project_id=project_env.other_project_id,
        owner_id=str(project_env.users["owner"].id),
    )
    cross_get = await api_client.get(
        f"/api/v1/campaigns/{other_campaign_id}", headers=_headers(OWNER_TOKEN)
    )
    assert cross_get.status_code == 404
    cross_auth = await _post_authorize(
        api_client,
        other_campaign_id,
        _authorize_body(digest),
        key="perm-cross",
    )
    assert cross_auth.status_code == 404
    assert await _count(db_session, CampaignGrant) == 0


@pytest.mark.asyncio
async def test_events_sse_cursor_validation_and_envelope(
    api_client: httpx.AsyncClient,
    db_session: AsyncSession,
    project_env: SimpleNamespace,
    research_mode_enabled: None,
) -> None:
    campaign_id, digest = await _create_campaign(
        api_client, db_session, project_env, key="events-create"
    )
    events_url = f"/api/v1/campaigns/{campaign_id}/events"

    empty = await api_client.get(events_url, headers=_headers(OWNER_TOKEN))
    assert empty.status_code == 200, empty.text
    assert empty.headers["content-type"].startswith("text/event-stream")
    assert empty.text == ""

    viewer_empty = await api_client.get(events_url, headers=_headers(VIEWER_TOKEN))
    assert viewer_empty.status_code == 200
    assert viewer_empty.text == ""

    authorized = await _post_authorize(
        api_client, campaign_id, _authorize_body(digest), key="events-auth"
    )
    assert authorized.status_code == 202, authorized.text
    grant_id = authorized.json()["data"]["grant_id"]
    intent_id = authorized.json()["data"]["intent_id"]

    stream = await api_client.get(events_url, headers=_headers(OWNER_TOKEN))
    assert stream.status_code == 200, stream.text
    assert stream.headers["content-type"].startswith("text/event-stream")
    frames = _parse_sse(stream.text)
    assert len(frames) == 1
    assert frames[0]["id"] == 1
    assert frames[0]["event"] == "campaign.grant_accepted"
    envelope = frames[0]["data"]
    assert set(envelope) == {
        "campaign_id",
        "seq",
        "revision",
        "type",
        "at",
        "correlation_id",
        "data",
    }
    assert envelope["campaign_id"] == campaign_id
    assert envelope["seq"] == 1
    assert envelope["revision"] == 1
    assert envelope["type"] == "campaign.grant_accepted"
    assert envelope["at"].endswith("Z")
    assert envelope["data"]["grant_id"] == grant_id
    assert envelope["data"]["intent_id"] == intent_id

    after_zero = await api_client.get(
        f"{events_url}?after=0", headers=_headers(OWNER_TOKEN)
    )
    assert _parse_sse(after_zero.text) == frames

    after_one = await api_client.get(
        f"{events_url}?after=1", headers=_headers(OWNER_TOKEN)
    )
    assert after_one.status_code == 200
    assert after_one.text == ""

    header_zero = await api_client.get(
        events_url,
        headers={**_headers(OWNER_TOKEN), "Last-Event-ID": "0"},
    )
    assert _parse_sse(header_zero.text) == frames

    header_one = await api_client.get(
        events_url,
        headers={**_headers(OWNER_TOKEN), "Last-Event-ID": "1"},
    )
    assert header_one.status_code == 200
    assert header_one.text == ""

    same_both = await api_client.get(
        f"{events_url}?after=0",
        headers={**_headers(OWNER_TOKEN), "Last-Event-ID": "0"},
    )
    assert same_both.status_code == 200
    assert _parse_sse(same_both.text) == frames

    conflict = await api_client.get(
        f"{events_url}?after=1",
        headers={**_headers(OWNER_TOKEN), "Last-Event-ID": "0"},
    )
    assert conflict.status_code == 400, conflict.text

    for bad_query in ("abc", "-1", "1.5"):
        bad = await api_client.get(
            f"{events_url}?after={bad_query}", headers=_headers(OWNER_TOKEN)
        )
        assert bad.status_code == 400, (bad_query, bad.text)

    bad_header = await api_client.get(
        events_url,
        headers={**_headers(OWNER_TOKEN), "Last-Event-ID": "not-a-number"},
    )
    assert bad_header.status_code == 400

    outsider = await api_client.get(events_url, headers=_headers(OUTSIDER_TOKEN))
    assert outsider.status_code in {403, 404}
    assert outsider.status_code == 404


@pytest.mark.asyncio
async def test_revoke_returns_unsettled_jobs_blocks_new_reservation_and_replays(
    api_client: httpx.AsyncClient,
    db_session: AsyncSession,
    project_env: SimpleNamespace,
    research_mode_enabled: None,
) -> None:
    campaign_id, digest = await _create_campaign(
        api_client, db_session, project_env, key="revoke-create"
    )
    authorized = await _post_authorize(
        api_client,
        campaign_id,
        _authorize_body(digest, budget_limit=10),
        key="revoke-auth",
    )
    assert authorized.status_code == 202, authorized.text
    grant_id = authorized.json()["data"]["grant_id"]
    initial_intent_id = authorized.json()["data"]["intent_id"]
    revoke_url = f"/api/v1/campaigns/{campaign_id}/grants/{grant_id}/revoke"

    # 两个未结意图（分别用 workflow_run_id / backend_ref 表示作业）与一个已结算意图。
    first = await runtime_service.reserve_intent(
        db_session,
        campaign_id=campaign_id,
        grant_id=grant_id,
        business_key="reserve-job-a",
        plan_digest=digest,
        step_key="screen",
        units=3,
        correlation_id="op-a",
    )
    intent_a = (
        await db_session.execute(
            select(ExecutionIntent)
            .where(ExecutionIntent.id == first.intent_id)
            .execution_options(populate_existing=True)
        )
    ).scalar_one()
    intent_a.state = "submitted"
    intent_a.workflow_run_id = "run-a"
    await db_session.commit()

    second = await runtime_service.reserve_intent(
        db_session,
        campaign_id=campaign_id,
        grant_id=grant_id,
        business_key="reserve-job-b",
        plan_digest=digest,
        step_key="dock",
        units=2,
        correlation_id="op-b",
    )
    intent_b = (
        await db_session.execute(
            select(ExecutionIntent)
            .where(ExecutionIntent.id == second.intent_id)
            .execution_options(populate_existing=True)
        )
    ).scalar_one()
    intent_b.state = "bound"
    intent_b.backend_ref = "job-b"
    await db_session.commit()

    third = await runtime_service.reserve_intent(
        db_session,
        campaign_id=campaign_id,
        grant_id=grant_id,
        business_key="reserve-job-c",
        plan_digest=digest,
        step_key="score",
        units=1,
        correlation_id="op-c",
    )
    intent_c = (
        await db_session.execute(
            select(ExecutionIntent)
            .where(ExecutionIntent.id == third.intent_id)
            .execution_options(populate_existing=True)
        )
    ).scalar_one()
    intent_c.state = "settled"
    await db_session.commit()

    # 视图：viewer 禁止、缺幂等头 422、过期版本 409、未知授权 404。
    body = {"expected_revision": 1, "reason": "范围变化"}
    viewer = await api_client.post(
        revoke_url, headers=_headers(VIEWER_TOKEN, key="revoke-viewer"), json=body
    )
    assert viewer.status_code == 403
    missing_key = await api_client.post(
        revoke_url, headers=_headers(OWNER_TOKEN), json=body
    )
    assert missing_key.status_code == 422
    stale = await api_client.post(
        revoke_url,
        headers=_headers(OWNER_TOKEN, key="revoke-stale"),
        json={"expected_revision": 2, "reason": "范围变化"},
    )
    assert stale.status_code == 409
    assert stale.json()["detail"]["reason"] == "STALE_REVISION"
    unknown = await api_client.post(
        f"/api/v1/campaigns/{campaign_id}/grants/no-such-grant/revoke",
        headers=_headers(OWNER_TOKEN, key="revoke-unknown"),
        json=body,
    )
    assert unknown.status_code == 404

    revoked = await api_client.post(
        revoke_url, headers=_headers(OWNER_TOKEN, key="revoke-1"), json=body
    )
    assert revoked.status_code == 202, revoked.text
    payload = revoked.json()
    assert payload["code"] == 202
    expected_unsettled = sorted(["job-b", "run-a"])
    assert initial_intent_id not in expected_unsettled
    assert payload["data"] == {
        "status": "revoked",
        "unsettled_jobs": expected_unsettled,
    }

    grant = (
        await db_session.execute(
            select(CampaignGrant)
            .where(CampaignGrant.id == grant_id)
            .execution_options(populate_existing=True)
        )
    ).scalar_one()
    assert grant.revoked_at is not None
    revoked_at_first = grant.revoked_at
    account = (
        await db_session.execute(
            select(BudgetAccount)
            .where(BudgetAccount.grant_id == grant_id)
            .execution_options(populate_existing=True)
        )
    ).scalar_one()
    assert account.reserved == 6  # 在途预留保留，不释放
    assert account.spent == 0

    # 事件：授权(1) + 3 次预留(2,3,4) + 撤销(5)，按序号升序。
    events = (
        await db_session.execute(
            select(CampaignEvent)
            .where(CampaignEvent.campaign_id == campaign_id)
            .order_by(CampaignEvent.seq.asc())
            .execution_options(populate_existing=True)
        )
    ).scalars().all()
    assert [event.seq for event in events] == [1, 2, 3, 4, 5]
    assert events[-1].type == "grant.revoked"
    assert events[-1].data["reason"] == "范围变化"
    assert events[-1].data["unsettled_jobs"] == expected_unsettled
    refreshed = (
        await db_session.execute(
            select(Campaign)
            .where(Campaign.id == campaign_id)
            .execution_options(populate_existing=True)
        )
    ).scalar_one()
    assert refreshed.event_seq == 5

    # SSE 续读：after=3 只返回 4、5 且序号单调。
    tail = await api_client.get(
        f"/api/v1/campaigns/{campaign_id}/events?after=3",
        headers=_headers(OWNER_TOKEN),
    )
    tail_frames = _parse_sse(tail.text)
    assert [frame["data"]["seq"] for frame in tail_frames] == [4, 5]
    assert [frame["id"] for frame in tail_frames] == [4, 5]
    assert tail_frames[-1]["event"] == "grant.revoked"

    # 同键同文重放：202 同 body，不新增事件、不改 revoked_at。
    replay = await api_client.post(
        revoke_url, headers=_headers(OWNER_TOKEN, key="revoke-1"), json=body
    )
    assert replay.status_code == 202
    assert replay.json() == payload
    assert await _count(db_session, CampaignEvent) == 5

    # 已撤销重放（新幂等键，同版本）：幂等 202，不重复事件。
    revoked_again = await api_client.post(
        revoke_url, headers=_headers(OWNER_TOKEN, key="revoke-2"), json=body
    )
    assert revoked_again.status_code == 202, revoked_again.text
    assert revoked_again.json()["data"] == {
        "status": "revoked",
        "unsettled_jobs": expected_unsettled,
    }
    assert await _count(db_session, CampaignEvent) == 5
    grant_after = (
        await db_session.execute(
            select(CampaignGrant)
            .where(CampaignGrant.id == grant_id)
            .execution_options(populate_existing=True)
        )
    ).scalar_one()
    assert grant_after.revoked_at == revoked_at_first

    # 同键异文：40905。
    conflict = await api_client.post(
        revoke_url,
        headers=_headers(OWNER_TOKEN, key="revoke-1"),
        json={"expected_revision": 1, "reason": "另一个理由"},
    )
    assert conflict.status_code == 409
    assert conflict.json()["code"] == 40905

    # 已撤销授权不得新预留，且无半成品。
    with pytest.raises(runtime_service.CampaignRuntimeConflict) as exc_info:
        await runtime_service.reserve_intent(
            db_session,
            campaign_id=campaign_id,
            grant_id=grant_id,
            business_key="reserve-after-revoke",
            plan_digest=digest,
            step_key="post-revoke",
            units=1,
        )
    assert exc_info.value.reason == runtime_service.REASON_GRANT_REVOKED
    assert await _count(db_session, ExecutionIntent) == 4  # 1 初始 + 3 预留
    assert await _count(db_session, BudgetEntry) == 3
    assert await _count(db_session, CampaignEvent) == 5

    # 跨 Campaign 的 grant 不可撤销：404。
    second_campaign_id, second_digest = await _create_campaign(
        api_client, db_session, project_env, key="revoke-create-second"
    )
    second_auth = await _post_authorize(
        api_client,
        second_campaign_id,
        _authorize_body(second_digest),
        key="revoke-auth-second",
    )
    assert second_auth.status_code == 202, second_auth.text
    other_grant_id = second_auth.json()["data"]["grant_id"]
    cross = await api_client.post(
        f"/api/v1/campaigns/{campaign_id}/grants/{other_grant_id}/revoke",
        headers=_headers(OWNER_TOKEN, key="revoke-cross"),
        json=body,
    )
    assert cross.status_code == 404


# ---------------------------------------------------------------------------
# 服务：reserve_intent 幂等 / 回滚 / 拒绝 / 恢复与对账
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_reserve_intent_is_idempotent_by_business_key(
    db_session: AsyncSession,
    project_env: SimpleNamespace,
) -> None:
    seed = await _seed_grant(db_session, project_env, limit=10)

    first = await runtime_service.reserve_intent(
        db_session,
        campaign_id=seed.campaign_id,
        grant_id=seed.grant_id,
        business_key="bk-idem-1",
        plan_digest=seed.plan_digest,
        step_key="screen",
        units=3,
        correlation_id="corr-1",
        branch_id="lead",
    )
    assert first.replayed is False
    assert first.intent.business_key == "bk-idem-1"
    assert first.intent.state == "reserved"
    assert first.intent.reserved_units == 3
    assert first.intent.resource == "compute_units"
    assert first.intent.attempt == 1
    assert first.intent.branch_id == "lead"
    assert first.account is not None and first.account.reserved == 3
    assert first.entry is not None
    assert first.entry.kind == "reserve"
    assert first.entry.units == 3
    assert first.entry.intent_id == first.intent_id

    replay = await runtime_service.reserve_intent(
        db_session,
        campaign_id=seed.campaign_id,
        grant_id=seed.grant_id,
        business_key="bk-idem-1",
        plan_digest=seed.plan_digest,
        step_key="screen",
        units=3,
        correlation_id="corr-1",
        branch_id="lead",
    )
    assert replay.replayed is True
    assert replay.intent_id == first.intent_id

    account = (
        await db_session.execute(
            select(BudgetAccount)
            .where(BudgetAccount.id == seed.account_id)
            .execution_options(populate_existing=True)
        )
    ).scalar_one()
    assert (account.limit, account.reserved, account.spent) == (10, 3, 0)
    entries = (
        await db_session.execute(
            select(BudgetEntry)
            .where(BudgetEntry.account_id == seed.account_id)
            .execution_options(populate_existing=True)
        )
    ).scalars().all()
    assert len(entries) == 1
    assert entries[0].kind == "reserve"
    assert entries[0].units == 3
    events = (
        await db_session.execute(
            select(CampaignEvent)
            .where(CampaignEvent.campaign_id == seed.campaign_id)
            .execution_options(populate_existing=True)
        )
    ).scalars().all()
    assert len(events) == 1
    assert events[0].type == "intent.reserved"
    assert events[0].seq == 1
    assert events[0].data["units"] == 3
    assert events[0].data["business_key"] == "bk-idem-1"
    assert await _count(db_session, ExecutionIntent) == 1

    # 同业务键异字段：KEY_REUSED，不产生任何新写入。
    with pytest.raises(runtime_service.CampaignRuntimeConflict) as exc_info:
        await runtime_service.reserve_intent(
            db_session,
            campaign_id=seed.campaign_id,
            grant_id=seed.grant_id,
            business_key="bk-idem-1",
            plan_digest=seed.plan_digest,
            step_key="screen",
            units=4,
        )
    assert exc_info.value.reason == runtime_service.REASON_KEY_REUSED
    assert exc_info.value.fields == ("business_key",)
    account = (
        await db_session.execute(
            select(BudgetAccount)
            .where(BudgetAccount.id == seed.account_id)
            .execution_options(populate_existing=True)
        )
    ).scalar_one()
    assert account.reserved == 3
    assert await _count(db_session, BudgetEntry) == 1
    assert await _count(db_session, ExecutionIntent) == 1
    assert await _count(db_session, CampaignEvent) == 1


@pytest.mark.asyncio
async def test_reserve_intent_interruption_rolls_back_and_retry_reserves_once(
    db_session: AsyncSession,
    project_env: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seed = await _seed_grant(db_session, project_env, limit=10)

    def _boom(*args, **kwargs):
        raise RuntimeError("injected reserve failure")

    with monkeypatch.context() as patch:
        patch.setattr(runtime_service, "append_campaign_event", _boom)
        with pytest.raises(RuntimeError, match="injected reserve failure"):
            await runtime_service.reserve_intent(
                db_session,
                campaign_id=seed.campaign_id,
                grant_id=seed.grant_id,
                business_key="bk-interrupt",
                plan_digest=seed.plan_digest,
                step_key="screen",
                units=4,
            )

    # 中断后无半成品：无意图、无流水、账户不变、无事件。
    assert await _count(db_session, ExecutionIntent) == 0
    assert await _count(db_session, BudgetEntry) == 0
    assert await _count(db_session, CampaignEvent) == 0
    account = (
        await db_session.execute(
            select(BudgetAccount)
            .where(BudgetAccount.id == seed.account_id)
            .execution_options(populate_existing=True)
        )
    ).scalar_one()
    assert (account.limit, account.reserved, account.spent) == (10, 0, 0)
    campaign = (
        await db_session.execute(
            select(Campaign)
            .where(Campaign.id == seed.campaign_id)
            .execution_options(populate_existing=True)
        )
    ).scalar_one()
    assert campaign.event_seq == 0

    # 同业务键重试成功，且只预留一次。
    retried = await runtime_service.reserve_intent(
        db_session,
        campaign_id=seed.campaign_id,
        grant_id=seed.grant_id,
        business_key="bk-interrupt",
        plan_digest=seed.plan_digest,
        step_key="screen",
        units=4,
    )
    assert retried.replayed is False
    account = (
        await db_session.execute(
            select(BudgetAccount)
            .where(BudgetAccount.id == seed.account_id)
            .execution_options(populate_existing=True)
        )
    ).scalar_one()
    assert account.reserved == 4
    assert await _count(db_session, ExecutionIntent) == 1
    assert await _count(db_session, BudgetEntry) == 1
    assert await _count(db_session, CampaignEvent) == 1
    campaign_after_retry = (
        await db_session.execute(
            select(Campaign)
            .where(Campaign.id == seed.campaign_id)
            .execution_options(populate_existing=True)
        )
    ).scalar_one()
    assert campaign_after_retry.event_seq == 1
    retried_events = (
        await db_session.execute(
            select(CampaignEvent)
            .where(CampaignEvent.campaign_id == seed.campaign_id)
            .order_by(CampaignEvent.seq.asc())
            .execution_options(populate_existing=True)
        )
    ).scalars().all()
    assert [event.seq for event in retried_events] == [1]

    replay = await runtime_service.reserve_intent(
        db_session,
        campaign_id=seed.campaign_id,
        grant_id=seed.grant_id,
        business_key="bk-interrupt",
        plan_digest=seed.plan_digest,
        step_key="screen",
        units=4,
    )
    assert replay.replayed is True
    assert replay.intent_id == retried.intent_id
    account = (
        await db_session.execute(
            select(BudgetAccount)
            .where(BudgetAccount.id == seed.account_id)
            .execution_options(populate_existing=True)
        )
    ).scalar_one()
    assert account.reserved == 4
    assert await _count(db_session, BudgetEntry) == 1
    assert await _count(db_session, ExecutionIntent) == 1


@pytest.mark.asyncio
async def test_reserve_intent_rejects_insufficient_budget_and_revoked_grant(
    db_session: AsyncSession,
    project_env: SimpleNamespace,
) -> None:
    seed = await _seed_grant(db_session, project_env, limit=5)
    ok = await runtime_service.reserve_intent(
        db_session,
        campaign_id=seed.campaign_id,
        grant_id=seed.grant_id,
        business_key="bk-budget-ok",
        plan_digest=seed.plan_digest,
        step_key="screen",
        units=4,
    )
    assert ok.replayed is False

    with pytest.raises(runtime_service.CampaignRuntimeConflict) as exc_info:
        await runtime_service.reserve_intent(
            db_session,
            campaign_id=seed.campaign_id,
            grant_id=seed.grant_id,
            business_key="bk-budget-over",
            plan_digest=seed.plan_digest,
            step_key="screen",
            units=2,
        )
    assert exc_info.value.reason == runtime_service.REASON_BUDGET_CONFLICT
    assert exc_info.value.fields == ("units",)
    account = (
        await db_session.execute(
            select(BudgetAccount)
            .where(BudgetAccount.id == seed.account_id)
            .execution_options(populate_existing=True)
        )
    ).scalar_one()
    assert account.reserved == 4
    assert await _count(db_session, ExecutionIntent) == 1
    assert await _count(db_session, BudgetEntry) == 1
    assert await _count(db_session, CampaignEvent) == 1

    # 已花费同样占用额度：limit - reserved - spent < units → 拒绝无半成品。
    spent_seed = await _seed_grant(db_session, project_env, limit=5, spent=2)
    with pytest.raises(runtime_service.CampaignRuntimeConflict) as spent_exc:
        await runtime_service.reserve_intent(
            db_session,
            campaign_id=spent_seed.campaign_id,
            grant_id=spent_seed.grant_id,
            business_key="bk-budget-spent",
            plan_digest=spent_seed.plan_digest,
            step_key="screen",
            units=4,
        )
    assert spent_exc.value.reason == runtime_service.REASON_BUDGET_CONFLICT
    assert await _count(db_session, ExecutionIntent) == 1
    assert await _count(db_session, BudgetEntry) == 1

    # 已撤销 grant 拒绝新预留。
    revoked_seed = await _seed_grant(db_session, project_env, limit=10, revoked=True)
    with pytest.raises(runtime_service.CampaignRuntimeConflict) as revoked_exc:
        await runtime_service.reserve_intent(
            db_session,
            campaign_id=revoked_seed.campaign_id,
            grant_id=revoked_seed.grant_id,
            business_key="bk-revoked",
            plan_digest=revoked_seed.plan_digest,
            step_key="screen",
            units=1,
        )
    assert revoked_exc.value.reason == runtime_service.REASON_GRANT_REVOKED
    assert revoked_exc.value.fields == ("grant_id",)
    revoked_account = (
        await db_session.execute(
            select(BudgetAccount)
            .where(BudgetAccount.id == revoked_seed.account_id)
            .execution_options(populate_existing=True)
        )
    ).scalar_one()
    assert revoked_account.reserved == 0
    assert await _count(db_session, ExecutionIntent) == 1
    assert await _count(db_session, BudgetEntry) == 1
    assert (
        await db_session.execute(
            select(func.count())
            .select_from(CampaignEvent)
            .where(CampaignEvent.campaign_id == revoked_seed.campaign_id)
        )
    ).scalar_one() == 0


@pytest.mark.asyncio
async def test_lookup_recovery_and_budget_reconciliation(
    db_session: AsyncSession,
    project_env: SimpleNamespace,
) -> None:
    seed = await _seed_grant(db_session, project_env, limit=10)
    result = await runtime_service.reserve_intent(
        db_session,
        campaign_id=seed.campaign_id,
        grant_id=seed.grant_id,
        business_key="bk-recover",
        plan_digest=seed.plan_digest,
        step_key="screen",
        units=3,
    )
    recovered = await runtime_service.lookup_intent_by_business_key(
        db_session, "bk-recover"
    )
    assert recovered is not None
    assert str(recovered.id) == result.intent_id
    assert recovered.business_key == "bk-recover"
    assert await runtime_service.lookup_intent_by_business_key(db_session, "missing") is None

    # 追加一条 release 流水但不改账户，制造账实偏差。
    db_session.add(
        BudgetEntry(
            account_id=seed.account_id,
            intent_id=result.intent_id,
            resource="compute_units",
            kind="release",
            units=1,
            source_event="manual-release",
        )
    )
    await db_session.commit()

    drift = await runtime_service.reconcile_budget_account(
        db_session, grant_id=seed.grant_id
    )
    assert drift.recorded_reserved == 3
    assert drift.computed_reserved == 2
    assert drift.recorded_spent == 0
    assert drift.computed_spent == 0
    assert drift.consistent is False

    repaired = await runtime_service.reconcile_budget_account(
        db_session, grant_id=seed.grant_id, apply=True
    )
    assert repaired.consistent is False
    account = (
        await db_session.execute(
            select(BudgetAccount)
            .where(BudgetAccount.id == seed.account_id)
            .execution_options(populate_existing=True)
        )
    ).scalar_one()
    assert account.reserved == 2
    consistent = await runtime_service.reconcile_budget_account(
        db_session, grant_id=seed.grant_id
    )
    assert consistent.consistent is True
    assert consistent.computed_reserved == 2

    with pytest.raises(runtime_service.CampaignRuntimeConflict) as exc_info:
        await runtime_service.reconcile_budget_account(db_session, grant_id="missing")
    assert exc_info.value.reason == runtime_service.REASON_BUDGET_ACCOUNT_NOT_FOUND

    entries = [
        SimpleNamespace(kind="reserve", units=3),
        SimpleNamespace(kind="release", units=1),
        SimpleNamespace(kind="settle", units=2),
        SimpleNamespace(kind="adjust", units=1),
    ]
    assert runtime_service.budget_totals_from_entries(entries) == (0, 3)


@pytest.mark.asyncio
async def test_plan_digest_payload_references_and_sse_format(
    db_session: AsyncSession,
    project_env: SimpleNamespace,
) -> None:
    seed = await _seed_grant(db_session, project_env, limit=10)
    campaign = (
        await db_session.execute(
            select(Campaign)
            .where(Campaign.id == seed.campaign_id)
            .execution_options(populate_existing=True)
        )
    ).scalar_one()
    revision = (
        await db_session.execute(
            select(CampaignRevision)
            .where(CampaignRevision.campaign_id == seed.campaign_id)
            .execution_options(populate_existing=True)
        )
    ).scalar_one()
    payload = runtime_service.build_plan_payload(campaign, revision)
    assert payload == {
        "campaign_id": seed.campaign_id,
        "revision": 1,
        "cycle": 1,
        "branch_id": "lead",
        "goal": "设计抑制剂（服务测试）",
        "input_refs": ["snap-seed"],
        "hard": {},
        "preference": {},
        "steps": [],
        "stop_if": [],
    }
    digest = runtime_service.campaign_plan_digest(campaign, revision)
    assert digest == compute_plan_digest(payload)
    assert runtime_service.campaign_plan_ref(seed.campaign_id, 1, digest) == (
        f"plan:{seed.campaign_id}:1:{digest[:16]}"
    )
    assert runtime_service.campaign_scope_ref(seed.campaign_id, 1) == (
        f"scope:{seed.campaign_id}:1"
    )

    scope = runtime_service.build_scope(
        scope_ref="scope:ref:1",
        project_id=project_env.project_id,
        campaign_id=seed.campaign_id,
        revision=1,
        input_refs=["snap-seed"],
    )
    assert runtime_service.scope_sha256(scope) == runtime_service.scope_sha256(
        dict(reversed(list(scope.items())))
    )

    envelope = {
        "campaign_id": seed.campaign_id,
        "seq": 2,
        "revision": 1,
        "type": "intent.reserved",
        "at": "2026-12-20T00:00:00Z",
        "correlation_id": "corr-1",
        "data": {"units": 3},
    }
    frame = runtime_service.format_sse_event(envelope)
    assert frame == (
        "id: 2\nevent: intent.reserved\n"
        f"data: {json.dumps(envelope, ensure_ascii=False, sort_keys=True, separators=(',', ':'))}\n\n"
    )


# ---------------------------------------------------------------------------
# 评审回归：幂等重放权限复验 / unsettled_jobs 口径 / units 校验 / 事件序号锁
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_idempotent_replay_rechecks_project_permission_after_member_removed(
    api_client: httpx.AsyncClient,
    db_session: AsyncSession,
    project_env: SimpleNamespace,
    research_mode_enabled: None,
) -> None:
    """成员被移出项目后，同幂等键重放 authorize/revoke 必须被实时权限拒绝。"""
    campaign_id, digest = await _create_campaign(
        api_client, db_session, project_env, key="replay-perm-create"
    )
    auth_body = _authorize_body(digest, budget_limit=10)
    first_auth = await _post_authorize(
        api_client, campaign_id, auth_body, key="replay-perm-auth"
    )
    assert first_auth.status_code == 202, first_auth.text
    auth_payload = first_auth.json()
    grant_id = auth_payload["data"]["grant_id"]

    revoke_url = f"/api/v1/campaigns/{campaign_id}/grants/{grant_id}/revoke"
    revoke_body = {"expected_revision": 1, "reason": "权限复验"}
    first_revoke = await api_client.post(
        revoke_url,
        headers=_headers(OWNER_TOKEN, key="replay-perm-revoke"),
        json=revoke_body,
    )
    assert first_revoke.status_code == 202, first_revoke.text
    revoke_payload = first_revoke.json()
    assert await _count(db_session, CampaignEvent) == 2

    # 移除 owner 的项目成员资格：走真实 require_project_role 数据库校验。
    await db_session.execute(
        delete(ProjectMember).where(
            ProjectMember.project_id == project_env.project_id,
            ProjectMember.user_id == str(project_env.users["owner"].id),
        )
    )
    await db_session.commit()

    denied_auth = await _post_authorize(
        api_client, campaign_id, auth_body, key="replay-perm-auth"
    )
    assert denied_auth.status_code in {403, 404}, denied_auth.text
    assert denied_auth.status_code != 202
    denied_revoke = await api_client.post(
        revoke_url,
        headers=_headers(OWNER_TOKEN, key="replay-perm-revoke"),
        json=revoke_body,
    )
    assert denied_revoke.status_code in {403, 404}, denied_revoke.text
    assert denied_revoke.status_code != 202
    assert await _count(db_session, CampaignEvent) == 2

    # 恢复成员资格后，原幂等键仍能重放首响快照（202 且 body 一致）。
    db_session.add(
        ProjectMember(
            project_id=project_env.project_id,
            user_id=str(project_env.users["owner"].id),
            role="owner",
        )
    )
    await db_session.commit()

    restored_auth = await _post_authorize(
        api_client, campaign_id, auth_body, key="replay-perm-auth"
    )
    assert restored_auth.status_code == 202, restored_auth.text
    assert restored_auth.json() == auth_payload
    restored_revoke = await api_client.post(
        revoke_url,
        headers=_headers(OWNER_TOKEN, key="replay-perm-revoke"),
        json=revoke_body,
    )
    assert restored_revoke.status_code == 202, restored_revoke.text
    assert restored_revoke.json() == revoke_payload
    assert await _count(db_session, CampaignEvent) == 2


@pytest.mark.asyncio
async def test_idempotent_create_replay_rechecks_project_permission_after_removed(
    api_client: httpx.AsyncClient,
    db_session: AsyncSession,
    project_env: SimpleNamespace,
    research_mode_enabled: None,
) -> None:
    """创建端点同样在幂等重放前复验项目写权限。"""
    project_id = project_env.project_id
    first = await _post_campaign(api_client, project_id, key="create-perm-key")
    assert first.status_code == 201, first.text
    first_payload = first.json()

    await db_session.execute(
        delete(ProjectMember).where(
            ProjectMember.project_id == project_id,
            ProjectMember.user_id == str(project_env.users["owner"].id),
        )
    )
    await db_session.commit()

    denied = await _post_campaign(api_client, project_id, key="create-perm-key")
    assert denied.status_code in {403, 404}, denied.text
    assert denied.status_code != 201
    assert await _count(db_session, Campaign) == 1

    db_session.add(
        ProjectMember(
            project_id=project_id,
            user_id=str(project_env.users["owner"].id),
            role="owner",
        )
    )
    await db_session.commit()
    restored = await _post_campaign(api_client, project_id, key="create-perm-key")
    assert restored.status_code == 201, restored.text
    assert restored.json() == first_payload
    assert await _count(db_session, Campaign) == 1


@pytest.mark.asyncio
async def test_revoke_excludes_initial_authorize_intent_and_lists_only_real_jobs(
    api_client: httpx.AsyncClient,
    db_session: AsyncSession,
    project_env: SimpleNamespace,
    research_mode_enabled: None,
) -> None:
    campaign_id, digest = await _create_campaign(
        api_client, db_session, project_env, key="unsettled-create"
    )
    authorized = await _post_authorize(
        api_client,
        campaign_id,
        _authorize_body(digest, budget_limit=10),
        key="unsettled-auth",
    )
    assert authorized.status_code == 202, authorized.text
    grant_id = authorized.json()["data"]["grant_id"]

    # 授权后直接撤销：step_key=authorize 且无预留/无作业引用的初始意图不算未结作业。
    direct_revoke = await api_client.post(
        f"/api/v1/campaigns/{campaign_id}/grants/{grant_id}/revoke",
        headers=_headers(OWNER_TOKEN, key="unsettled-revoke-direct"),
        json={"expected_revision": 1, "reason": "直接撤销"},
    )
    assert direct_revoke.status_code == 202, direct_revoke.text
    assert direct_revoke.json()["data"] == {
        "status": "revoked",
        "unsettled_jobs": [],
    }

    second_campaign_id, second_digest = await _create_campaign(
        api_client, db_session, project_env, key="unsettled-create-2"
    )
    second_auth = await _post_authorize(
        api_client,
        second_campaign_id,
        _authorize_body(second_digest, budget_limit=10),
        key="unsettled-auth-2",
    )
    assert second_auth.status_code == 202, second_auth.text
    second_grant_id = second_auth.json()["data"]["grant_id"]
    reserved = await runtime_service.reserve_intent(
        db_session,
        campaign_id=second_campaign_id,
        grant_id=second_grant_id,
        business_key="unsettled-reserve-job",
        plan_digest=second_digest,
        step_key="screen",
        units=2,
    )
    second_revoke = await api_client.post(
        f"/api/v1/campaigns/{second_campaign_id}/grants/{second_grant_id}/revoke",
        headers=_headers(OWNER_TOKEN, key="unsettled-revoke-2"),
        json={"expected_revision": 1, "reason": "保留在途"},
    )
    assert second_revoke.status_code == 202, second_revoke.text
    assert second_revoke.json()["data"]["unsettled_jobs"] == [reserved.intent_id]


@pytest.mark.asyncio
@pytest.mark.parametrize("bad_units", [0, -1, -5, 1.5, 3.0, "3", True, None])
async def test_reserve_intent_rejects_non_positive_or_non_integer_units(
    db_session: AsyncSession,
    project_env: SimpleNamespace,
    bad_units,
) -> None:
    seed = await _seed_grant(db_session, project_env, limit=10)
    with pytest.raises(runtime_service.CampaignRuntimeConflict) as exc_info:
        await runtime_service.reserve_intent(
            db_session,
            campaign_id=seed.campaign_id,
            grant_id=seed.grant_id,
            business_key=f"bk-bad-units-{bad_units!r}",
            plan_digest=seed.plan_digest,
            step_key="screen",
            units=bad_units,
        )
    assert exc_info.value.reason == runtime_service.REASON_BUDGET_CONFLICT
    assert exc_info.value.fields == ("units",)
    assert await _count(db_session, ExecutionIntent) == 0
    assert await _count(db_session, BudgetEntry) == 0
    assert await _count(db_session, CampaignEvent) == 0
    account = (
        await db_session.execute(
            select(BudgetAccount)
            .where(BudgetAccount.id == seed.account_id)
            .execution_options(populate_existing=True)
        )
    ).scalar_one()
    assert (account.limit, account.reserved, account.spent) == (10, 0, 0)
    campaign = (
        await db_session.execute(
            select(Campaign)
            .where(Campaign.id == seed.campaign_id)
            .execution_options(populate_existing=True)
        )
    ).scalar_one()
    assert campaign.event_seq == 0


@pytest.mark.asyncio
async def test_event_writers_lock_campaign_row_for_update(
    db_session: AsyncSession,
    project_env: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seed = await _seed_grant(db_session, project_env, limit=10)
    lock_statements: list[object] = []
    original_execute = db_session.execute

    async def spy_execute(statement, *args, **kwargs):
        if getattr(statement, "_for_update_arg", None) is not None:
            descriptions = getattr(statement, "column_descriptions", ())
            if any(item.get("entity") is Campaign for item in descriptions):
                lock_statements.append(statement)
        return await original_execute(statement, *args, **kwargs)

    monkeypatch.setattr(db_session, "execute", spy_execute)

    authorized = await runtime_service.authorize_campaign(
        db_session,
        campaign_id=seed.campaign_id,
        actor_id=str(project_env.users["owner"].id),
        expected_revision=1,
        plan_digest=seed.plan_digest,
        scope_ref="scope:lock:1",
        budget_limit=10,
    )
    assert lock_statements, "authorize_campaign must lock Campaign FOR UPDATE"
    lock_statements.clear()

    await runtime_service.revoke_campaign_grant(
        db_session,
        campaign_id=seed.campaign_id,
        grant_id=authorized.grant_id,
        expected_revision=1,
        reason="锁顺序校验",
    )
    assert lock_statements, "revoke_campaign_grant must lock Campaign FOR UPDATE"
    lock_statements.clear()

    # 另一个 grant 上做预留，避免已撤销授权被拒绝。
    seed2 = await _seed_grant(db_session, project_env, limit=10)
    await runtime_service.reserve_intent(
        db_session,
        campaign_id=seed2.campaign_id,
        grant_id=seed2.grant_id,
        business_key="bk-lock-order",
        plan_digest=seed2.plan_digest,
        step_key="screen",
        units=2,
    )
    assert lock_statements, "reserve_intent must lock Campaign FOR UPDATE"


async def _seed_file_runtime(factory) -> SimpleNamespace:
    async with factory() as session:
        user = User(
            email="seq-owner@example.com",
            username="seq-owner",
            password_hash="test-hash",
            display_name="seq-owner",
            role=UserRole.USER.value,
            status=UserStatus.ACTIVE.value,
        )
        organization = Organization(name="Seq Org", slug="seq-org")
        session.add_all([user, organization])
        await session.flush()
        project = Project(
            organization_id=str(organization.id),
            created_by=str(user.id),
            name="Seq Project",
            goal="seq",
        )
        session.add(project)
        await session.flush()
        campaign = Campaign(
            project_id=str(project.id),
            owner_id=str(user.id),
            status="draft",
            current_revision=1,
            event_seq=0,
        )
        session.add(campaign)
        await session.flush()
        revision = CampaignRevision(
            campaign_id=str(campaign.id),
            revision=1,
            parent_rev=None,
            goal="seq goal",
            snapshot_ref="snap-seq",
            hard={},
            preferences={},
            digest=campaign_revision_digest(goal="seq goal", snapshot_ref="snap-seq"),
            actor_id=str(user.id),
        )
        session.add(revision)
        await session.flush()
        plan_digest = runtime_service.campaign_plan_digest(campaign, revision)
        scope = runtime_service.build_scope(
            scope_ref="scope:seq:1",
            project_id=str(project.id),
            campaign_id=str(campaign.id),
            revision=1,
            input_refs=["snap-seq"],
        )
        grant = CampaignGrant(
            campaign_id=str(campaign.id),
            base_revision=1,
            actor_id=str(user.id),
            scope=scope,
            digest=runtime_service.scope_sha256(scope),
            expires_at=None,
            revoked_at=None,
        )
        session.add(grant)
        await session.flush()
        account = BudgetAccount(
            grant_id=str(grant.id),
            resource=runtime_service.RESOURCE_COMPUTE_UNITS,
            unit=None,
            limit=10,
            reserved=0,
            spent=0,
        )
        session.add(account)
        await session.commit()
        return SimpleNamespace(
            campaign_id=str(campaign.id),
            grant_id=str(grant.id),
            plan_digest=plan_digest,
        )


@pytest.mark.asyncio
async def test_event_seq_refreshes_stale_campaign_and_rollback_keeps_seq_contiguous(
    tmp_path: Path,
) -> None:
    engine = create_async_engine(
        f"sqlite+aiosqlite:///{(tmp_path / 'event_seq.db').as_posix()}",
        connect_args={"check_same_thread": False},
    )
    factory = async_sessionmaker(engine, expire_on_commit=False, autoflush=False)
    try:
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        seed = await _seed_file_runtime(factory)

        async with factory() as session_a:
            # session_a 拿到 event_seq=0 的对象后提交事务（对象仍在 identity map，
            # expire_on_commit=False），随后另一个 session 写入 seq=1。
            stale = (
                await session_a.execute(
                    select(Campaign)
                    .where(Campaign.id == seed.campaign_id)
                    .execution_options(populate_existing=True)
                )
            ).scalar_one()
            assert stale.event_seq == 0
            await session_a.commit()

            async with factory() as session_b:
                writer = (
                    await session_b.execute(
                        select(Campaign)
                        .where(Campaign.id == seed.campaign_id)
                        .execution_options(populate_existing=True)
                    )
                ).scalar_one()
                first = await runtime_service.append_campaign_event(
                    session_b,
                    writer,
                    event_type="intent.reserved",
                    data={"n": 1},
                    correlation_id="c1",
                )
                await session_b.flush()
                await session_b.commit()
                assert first.seq == 1
                assert writer.event_seq == 1

            # 用过期对象追加事件：必须先锁行并读取 DB 最新 event_seq，生成 seq=2。
            second = await runtime_service.append_campaign_event(
                session_a,
                stale,
                event_type="intent.reserved",
                data={"n": 2},
                correlation_id="c2",
            )
            await session_a.flush()
            assert second.seq == 2
            assert stale.event_seq == 2
            await session_a.commit()

            # 失败回滚：已 flush 的 seq=3 不落库、不跳号；campaign.event_seq 同步回退。
            third = await runtime_service.append_campaign_event(
                session_a,
                stale,
                event_type="intent.reserved",
                data={"n": 3},
                correlation_id="c3",
            )
            await session_a.flush()
            assert third.seq == 3
            assert stale.event_seq == 3
            await session_a.rollback()

            async with factory() as verify:
                events = (
                    await verify.execute(
                        select(CampaignEvent)
                        .where(CampaignEvent.campaign_id == seed.campaign_id)
                        .order_by(CampaignEvent.seq.asc())
                    )
                ).scalars().all()
                campaign = (
                    await verify.execute(
                        select(Campaign)
                        .where(Campaign.id == seed.campaign_id)
                        .execution_options(populate_existing=True)
                    )
                ).scalar_one()
                assert [event.seq for event in events] == [1, 2]
                assert campaign.event_seq == 2

                retry_event = await runtime_service.append_campaign_event(
                    verify,
                    campaign,
                    event_type="intent.reserved",
                    data={"n": 4},
                    correlation_id="c4",
                )
                await verify.flush()
                await verify.commit()
                assert retry_event.seq == 3
                assert campaign.event_seq == 3

            async with factory() as final:
                final_events = (
                    await final.execute(
                        select(CampaignEvent)
                        .where(CampaignEvent.campaign_id == seed.campaign_id)
                        .order_by(CampaignEvent.seq.asc())
                    )
                ).scalars().all()
                final_campaign = (
                    await final.execute(
                        select(Campaign)
                        .where(Campaign.id == seed.campaign_id)
                        .execution_options(populate_existing=True)
                    )
                ).scalar_one()
                assert [event.seq for event in final_events] == [1, 2, 3]
                assert len({event.seq for event in final_events}) == 3
                assert final_campaign.event_seq == 3
    finally:
        await engine.dispose()


# ---------------------------------------------------------------------------
# 迁移 20261220_04：结构签名、归属账本、降级/重升级与幂等
# ---------------------------------------------------------------------------


def _run_alembic(*args: str, db_path: Path) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env["DATABASE_URL"] = f"sqlite+aiosqlite:///{db_path.as_posix()}"
    return subprocess.run(
        [sys.executable, "-m", "alembic", "-c", str(ALEMBIC_INI), *args],
        cwd=BACKEND_ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=300,
    )


def _load_migration_module():
    spec = importlib.util.spec_from_file_location(
        "research_runtime_migration_fixture", MIGRATION_FILE
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _table_names(db_path: Path) -> set[str]:
    conn = sqlite3.connect(db_path)
    try:
        return {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
            )
        }
    finally:
        conn.close()


def _columns(db_path: Path, table_name: str) -> set[str]:
    conn = sqlite3.connect(db_path)
    try:
        return {row[1] for row in conn.execute(f'PRAGMA table_info("{table_name}")')}
    finally:
        conn.close()


def _alembic_version(db_path: Path) -> str | None:
    conn = sqlite3.connect(db_path)
    try:
        row = conn.execute("SELECT version_num FROM alembic_version").fetchone()
        return row[0] if row else None
    finally:
        conn.close()


def _ledger_rows(
    db_path: Path, target_revision: str
) -> list[tuple[str, str, str, str]] | None:
    conn = sqlite3.connect(db_path)
    try:
        tables = {
            row[0]
            for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        if OWNERSHIP_TABLE not in tables:
            return None
        return sorted(
            conn.execute(
                f"SELECT revision, object_type, object_name, ownership "
                f"FROM {OWNERSHIP_TABLE} WHERE revision = ? "
                "ORDER BY object_type, object_name",
                (target_revision,),
            ).fetchall()
        )
    finally:
        conn.close()


def _snapshot(db_path: Path) -> dict[str, object]:
    conn = sqlite3.connect(db_path)
    try:
        schema = conn.execute(
            "SELECT type, name, tbl_name, sql FROM sqlite_master "
            "WHERE name NOT LIKE 'sqlite_%' ORDER BY type, name"
        ).fetchall()
        tables = [
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master "
                "WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
            )
        ]
        counts = {
            table: conn.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()[0]
            for table in tables
        }
        version = conn.execute("SELECT version_num FROM alembic_version").fetchall()
        return {"schema": schema, "counts": counts, "version": version}
    finally:
        conn.close()


@pytest.fixture(scope="module")
def fresh_head_db(tmp_path_factory) -> Path:
    db_path = tmp_path_factory.mktemp("dev05_head") / "head.db"
    result = _run_alembic("upgrade", "head", db_path=db_path)
    assert result.returncode == 0, result.stderr or result.stdout
    return db_path


def _copy_db(template: Path, tmp_path: Path, name: str) -> Path:
    target = tmp_path / name
    shutil.copy2(template, target)
    return target


def test_migration_module_matches_models_and_constraints() -> None:
    import sqlalchemy as sa
    from sqlalchemy.dialects.postgresql import JSONB, asyncpg

    module = _load_migration_module()
    mapping = {
        CampaignEvent: "campaign_events",
        ExecutionIntent: "execution_intents",
        BudgetAccount: "budget_accounts",
        BudgetEntry: "budget_entries",
    }
    assert set(module.TABLE_NAMES) == set(mapping.values())
    for model, table_name in mapping.items():
        assert {column.name for column in model.__table__.columns} == set(
            module.EXPECTED_COLUMNS[table_name]
        )
    order = module.DOWNGRADE_TABLE_ORDER
    assert set(order) == set(module.TABLE_NAMES)
    assert order.index("budget_entries") < order.index("budget_accounts")
    assert order.index("budget_entries") < order.index("execution_intents")

    account_checks = {
        constraint.name
        for constraint in BudgetAccount.__table__.constraints
        if isinstance(constraint, CheckConstraint)
    }
    assert {
        "ck_budget_accounts_limit_non_negative",
        "ck_budget_accounts_reserved_non_negative",
        "ck_budget_accounts_spent_non_negative",
    } <= account_checks
    entry_checks = {
        constraint.name
        for constraint in BudgetEntry.__table__.constraints
        if isinstance(constraint, CheckConstraint)
    }
    assert {
        "ck_budget_entries_kind_valid",
        "ck_budget_entries_units_non_negative",
    } <= entry_checks
    unique_names = {
        constraint.name
        for table in (
            CampaignEvent.__table__,
            ExecutionIntent.__table__,
            BudgetAccount.__table__,
            BudgetEntry.__table__,
        )
        for constraint in table.constraints
        if isinstance(constraint, sa.UniqueConstraint)
    }
    assert {
        "uq_campaign_events_campaign_seq",
        "uq_execution_intents_business_key",
        "uq_execution_intents_workflow_run_id",
        "uq_budget_accounts_grant_resource",
        "uq_budget_entries_intent_resource_kind",
    } <= unique_names

    dialect = asyncpg.dialect()
    assert module._normalize_type(sa.Text(), dialect) == "TEXT"
    assert module._normalize_type(sa.JSON(), dialect) == "JSON"
    assert module._normalize_type(JSONB(), dialect) == "JSONB"


def test_fresh_head_accepts_baseline_prebuilt_tables(fresh_head_db: Path) -> None:
    module = _load_migration_module()
    assert _alembic_version(fresh_head_db) == CURRENT_HEAD_REVISION
    tables = _table_names(fresh_head_db)
    for table_name in module.TABLE_NAMES:
        assert table_name in tables
        assert _columns(fresh_head_db, table_name) == set(
            module.EXPECTED_COLUMNS[table_name]
        )

    # baseline create_all 预建的表被接纳：本 revision 记 baseline，且补登
    # baseline revision 的表行+列行。
    revision_rows = _ledger_rows(fresh_head_db, HEAD_REVISION)
    assert revision_rows is not None
    revision_objects = {(row[1], row[2]): row[3] for row in revision_rows}
    baseline_rows = _ledger_rows(fresh_head_db, BASELINE_REVISION)
    assert baseline_rows is not None
    baseline_objects = {(row[1], row[2]): row[3] for row in baseline_rows}
    for table_name in module.TABLE_NAMES:
        assert revision_objects[("table", table_name)] == "baseline"
        assert baseline_objects[("table", table_name)] == "baseline"
        for column_name in module.EXPECTED_COLUMNS[table_name]:
            assert baseline_objects[("column", f"{table_name}.{column_name}")] == "baseline"


def test_downgrade_cleans_ownership_and_reupgrade_creates_as_migration(
    fresh_head_db: Path, tmp_path: Path
) -> None:
    module = _load_migration_module()
    db_path = _copy_db(fresh_head_db, tmp_path, "roundtrip.db")

    downgrade = _run_alembic("downgrade", PREVIOUS_REVISION, db_path=db_path)
    assert downgrade.returncode == 0, downgrade.stderr or downgrade.stdout
    assert _alembic_version(db_path) == PREVIOUS_REVISION
    tables_after = _table_names(db_path)
    for table_name in module.TABLE_NAMES:
        assert table_name not in tables_after
    assert _ledger_rows(db_path, HEAD_REVISION) == []
    baseline_after = _ledger_rows(db_path, BASELINE_REVISION)
    assert baseline_after is not None
    baseline_objects_after = {(row[1], row[2]): row[3] for row in baseline_after}
    for table_name in module.TABLE_NAMES:
        assert ("table", table_name) not in baseline_objects_after
        for column_name in module.EXPECTED_COLUMNS[table_name]:
            assert (
                "column",
                f"{table_name}.{column_name}",
            ) not in baseline_objects_after
    # 其他表的 baseline 凭据不受影响。
    assert baseline_objects_after[("table", "research_branches")] == "baseline"

    reupgrade = _run_alembic("upgrade", "head", db_path=db_path)
    assert reupgrade.returncode == 0, reupgrade.stderr or reupgrade.stdout
    assert _alembic_version(db_path) == CURRENT_HEAD_REVISION
    assert set(module.TABLE_NAMES) <= _table_names(db_path)
    revision_rows = _ledger_rows(db_path, HEAD_REVISION)
    assert revision_rows is not None
    revision_objects = {(row[1], row[2]): row[3] for row in revision_rows}
    for table_name in module.TABLE_NAMES:
        assert revision_objects[("table", table_name)] == "migration"
    baseline_rows = _ledger_rows(db_path, BASELINE_REVISION)
    assert baseline_rows is not None
    baseline_objects = {(row[1], row[2]): row[3] for row in baseline_rows}
    for table_name in module.TABLE_NAMES:
        assert ("table", table_name) not in baseline_objects


def test_prebuilt_tables_without_ledger_rows_accepted_and_idempotent(
    fresh_head_db: Path, tmp_path: Path
) -> None:
    module = _load_migration_module()
    db_path = _copy_db(fresh_head_db, tmp_path, "prebuilt.db")

    conn = sqlite3.connect(db_path)
    try:
        conn.execute(f"DELETE FROM {OWNERSHIP_TABLE} WHERE revision = ?", (HEAD_REVISION,))
        for table_name in module.TABLE_NAMES:
            conn.execute(
                f"DELETE FROM {OWNERSHIP_TABLE} WHERE revision = ? "
                "AND (object_name = ? OR object_name LIKE ?)",
                (BASELINE_REVISION, table_name, f"{table_name}.%"),
            )
        conn.execute(
            "UPDATE alembic_version SET version_num = ?", (PREVIOUS_REVISION,)
        )
        conn.commit()
    finally:
        conn.close()
    assert _ledger_rows(db_path, HEAD_REVISION) == []
    baseline_before = _ledger_rows(db_path, BASELINE_REVISION)
    assert baseline_before is not None
    baseline_objects_before = {(row[1], row[2]) for row in baseline_before}
    for table_name in module.TABLE_NAMES:
        assert ("table", table_name) not in baseline_objects_before

    upgrade = _run_alembic("upgrade", "head", db_path=db_path)
    assert upgrade.returncode == 0, upgrade.stderr or upgrade.stdout
    assert _alembic_version(db_path) == CURRENT_HEAD_REVISION
    assert set(module.TABLE_NAMES) <= _table_names(db_path)
    revision_rows = _ledger_rows(db_path, HEAD_REVISION)
    assert revision_rows is not None
    revision_objects = {(row[1], row[2]): row[3] for row in revision_rows}
    baseline_rows = _ledger_rows(db_path, BASELINE_REVISION)
    assert baseline_rows is not None
    baseline_objects = {(row[1], row[2]): row[3] for row in baseline_rows}
    for table_name in module.TABLE_NAMES:
        assert revision_objects[("table", table_name)] == "baseline"
        assert baseline_objects[("table", table_name)] == "baseline"
        for column_name in module.EXPECTED_COLUMNS[table_name]:
            assert baseline_objects[("column", f"{table_name}.{column_name}")] == "baseline"

    # 回退版本号模拟重复执行本迁移：账本与结构完全不变（幂等）。
    ledger_before_rerun = (
        _ledger_rows(db_path, HEAD_REVISION),
        _ledger_rows(db_path, BASELINE_REVISION),
    )
    conn = sqlite3.connect(db_path)
    try:
        conn.execute(
            "UPDATE alembic_version SET version_num = ?", (PREVIOUS_REVISION,)
        )
        conn.commit()
    finally:
        conn.close()
    rerun = _run_alembic("upgrade", "head", db_path=db_path)
    assert rerun.returncode == 0, rerun.stderr or rerun.stdout
    assert (
        _ledger_rows(db_path, HEAD_REVISION),
        _ledger_rows(db_path, BASELINE_REVISION),
    ) == ledger_before_rerun


def test_mismatched_prebuilt_table_rejected_before_any_ddl(
    fresh_head_db: Path, tmp_path: Path
) -> None:
    module = _load_migration_module()
    db_path = _copy_db(fresh_head_db, tmp_path, "mismatch.db")
    conn = sqlite3.connect(db_path)
    try:
        conn.execute(f"DELETE FROM {OWNERSHIP_TABLE} WHERE revision = ?", (HEAD_REVISION,))
        for table_name in module.TABLE_NAMES:
            conn.execute(
                f"DELETE FROM {OWNERSHIP_TABLE} WHERE revision = ? "
                "AND (object_name = ? OR object_name LIKE ?)",
                (BASELINE_REVISION, table_name, f"{table_name}.%"),
            )
        conn.execute(
            "UPDATE alembic_version SET version_num = ?", (PREVIOUS_REVISION,)
        )
        conn.execute(
            "ALTER TABLE budget_accounts ADD COLUMN sneaky VARCHAR(16) NOT NULL DEFAULT ''"
        )
        conn.commit()
    finally:
        conn.close()
    before = _snapshot(db_path)

    result = _run_alembic("upgrade", "head", db_path=db_path)
    assert result.returncode != 0, result.stdout
    output = result.stdout + result.stderr
    assert "结构签名与迁移期望不一致" in output, output
    assert "未执行任何建表/删表" in output, output
    assert _snapshot(db_path) == before
    assert _alembic_version(db_path) == PREVIOUS_REVISION
    assert _ledger_rows(db_path, HEAD_REVISION) == []
    assert "sneaky" in _columns(db_path, "budget_accounts")
