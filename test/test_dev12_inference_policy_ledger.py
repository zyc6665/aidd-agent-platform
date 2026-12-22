"""DEV12 项目推理策略与推理尝试账：迁移、策略发布、路由预览与账本回归。

覆盖：
- 迁移 20261220_05：固定结构签名、baseline 预建接纳（revision=20260624_01
  ownership=baseline 表+列行）、缺失建表（revision=20261220_05
  ownership=migration）、结构不一致拒绝且零 DDL、降级 04 清理后重升级；
- policyPublish：If-Match 0 首版/递增版本/旧版本 409、字段与目标严格校验、
  部署内部驻留与 grant 复核、owner 权限/幂等重放/异文 409/撤权后重放被拒；
- routePreview：只读 allow/block/queue、撤权/过期 grant 零外发、策略非最新/
  越界/偏好不允许/无可用部署 block、不写账本且不发起任何外部 HTTP；
- 推理尝试账：预留唯一/重放/余额不足、unknown 保留预留、按回单幂等结算与
  冲突、超预估按实记录并冻结新增、仅明确未计费可释放、compute_usage 口径。
"""

from __future__ import annotations

import asyncio
import importlib.util
import os
import shutil
import sqlite3
import subprocess
import sys
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
import pytest_asyncio
from fastapi import Header, HTTPException
from sqlalchemy import CheckConstraint, UniqueConstraint, func, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from app.auth.dependencies import get_current_user
from app.common.time import utcnow
from app.config import settings
from app.database.base import Base
from app.database.session import get_db
from app.main import app
from app.models.campaigns import Campaign, CampaignGrant
from app.models.inference_policy import (
    InferenceAttempt,
    InferenceUsageEntry,
    ModelPolicyVersion,
)
from app.models.platform import ModelDeployment
from app.models.projects import Organization, Project, ProjectMember
from app.models.users import User, UserRole, UserStatus
from app.services.campaigns.policy import canonical_json
from app.services.inference import ledger as ledger_service
from app.services.inference import policy as policy_service
from app.services.inference.ledger import LedgerError
from app.services.inference.policy import PolicyConflictError, PolicyServiceError

OWNER_TOKEN = "owner-token"
VIEWER_TOKEN = "viewer-token"
EDITOR_TOKEN = "editor-token"
OUTSIDER_TOKEN = "outsider-token"
ADMIN_TOKEN = "admin-token"

PROJECT_ROOT = Path(__file__).resolve().parents[1]
BACKEND_ROOT = PROJECT_ROOT / "apps" / "api"
ALEMBIC_INI = BACKEND_ROOT / "alembic.ini"
MIGRATION_FILE = (
    BACKEND_ROOT
    / "alembic"
    / "versions"
    / "20261220_05_inference_policy_ledger.py"
)
HEAD_REVISION = "20261220_05"
PREVIOUS_REVISION = "20261220_04"
BASELINE_REVISION = "20260624_01"
OWNERSHIP_TABLE = "arch_v2_table_ownership"


# ---------------------------------------------------------------------------
# 通用夹具（SQLite 内存库 + ASGI 客户端 + 外部 HTTP 守护）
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


@pytest.fixture(autouse=True)
def external_http_guard(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """记录非测试主机 HTTP 调用并直接失败：预览/策略/账本不得发起外部请求。"""
    calls: list[str] = []
    original_send = httpx.AsyncClient.send

    async def guarded_send(self: httpx.AsyncClient, request: httpx.Request, *args: Any, **kwargs: Any):
        if request.url.host not in {"testserver", "127.0.0.1", "localhost"}:
            calls.append(str(request.url))
            raise AssertionError(f"unexpected outbound HTTP request: {request.url}")
        return await original_send(self, request, *args, **kwargs)

    monkeypatch.setattr(httpx.AsyncClient, "send", guarded_send)
    return calls


async def _create_user(
    db: AsyncSession,
    email: str,
    username: str,
    *,
    role: str = UserRole.USER.value,
) -> User:
    user = User(
        email=email,
        username=username,
        password_hash="test-hash",
        display_name=username,
        role=role,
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
        "admin": await _create_user(
            db_session,
            "admin@example.com",
            "admin",
            role=UserRole.ADMIN.value,
        ),
    }


@pytest_asyncio.fixture
async def project_env(
    db_session: AsyncSession, users: dict[str, User]
) -> SimpleNamespace:
    organization = Organization(name="Inference Org", slug="inference-org")
    db_session.add(organization)
    await db_session.flush()
    project = Project(
        organization_id=str(organization.id),
        created_by=str(users["owner"].id),
        name="推理策略项目 A",
        goal="验证内网推理策略与账本",
    )
    other_project = Project(
        organization_id=str(organization.id),
        created_by=str(users["owner"].id),
        name="隔离项目 B",
        goal="另一个项目",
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


def _deployment(
    deployment_id: str,
    *,
    status: str = "active",
    residency: str = "internal_only",
    endpoint_ref: str = "http://127.0.0.1:8000/v1",
    provider_ref: str = "internal-vllm",
    concurrency: int = 2,
    project_id: str | None = None,
) -> ModelDeployment:
    return ModelDeployment(
        project_id=project_id,
        deployment_id=deployment_id,
        provider_ref=provider_ref,
        model_id=f"model-{deployment_id}",
        model_version="v1",
        endpoint_ref=endpoint_ref,
        residency=residency,
        interfaces=["json"],
        concurrency=concurrency,
        queue_limit=0,
        status=status,
        policy_version=1,
    )


@pytest_asyncio.fixture
async def deployments(
    db_session: AsyncSession, project_env: SimpleNamespace
) -> dict[str, ModelDeployment]:
    rows = [
        _deployment("Local1", concurrency=2),
        _deployment("Local2", concurrency=2, endpoint_ref="http://10.0.0.5:8000/v1"),
        _deployment("LocalDrain", status="draining"),
        _deployment("LocalDisabled", status="disabled"),
        _deployment(
            "Remote1",
            residency="external_cloud",
            endpoint_ref="https://203.0.113.10/v1",
            provider_ref="external-vendor",
        ),
        _deployment(
            "LeakyEndpoint",
            residency="internal_only",
            endpoint_ref="https://203.0.113.11/v1",
        ),
        _deployment(
            "LeakyProvider",
            residency="internal_only",
            endpoint_ref="http://127.0.0.1:8000/v1",
            provider_ref="external-vendor",
        ),
        _deployment("ForeignDep", project_id=project_env.other_project_id),
    ]
    db_session.add_all(rows)
    await db_session.commit()
    return {row.deployment_id: row for row in rows}


async def _seed_grant(
    db: AsyncSession,
    project_env: SimpleNamespace,
    *,
    project_id: str | None = None,
    revoked: bool = False,
    expired: bool = False,
) -> SimpleNamespace:
    target_project = project_id or project_env.project_id
    owner = project_env.users["owner"]
    campaign = Campaign(
        project_id=target_project,
        owner_id=str(owner.id),
        status="draft",
        current_revision=1,
        event_seq=0,
    )
    db.add(campaign)
    await db.flush()
    scope = {
        "scope_ref": f"scope:dev12:{campaign.id}",
        "project_id": target_project,
        "campaign_id": str(campaign.id),
        "revision": 1,
        "input_refs": ["snapshot-dev12"],
        "tool_versions": [],
    }
    grant = CampaignGrant(
        campaign_id=str(campaign.id),
        base_revision=1,
        actor_id=str(owner.id),
        scope=scope,
        digest=canonical_json(scope),
        expires_at=(utcnow() - timedelta(hours=1)) if expired else None,
        revoked_at=utcnow() if revoked else None,
    )
    db.add(grant)
    await db.commit()
    await db.refresh(grant)
    return SimpleNamespace(
        campaign_id=str(campaign.id),
        grant_id=str(grant.id),
        grant_ref=str(grant.id),
    )


@pytest_asyncio.fixture
async def grant(
    db_session: AsyncSession, project_env: SimpleNamespace
) -> SimpleNamespace:
    return await _seed_grant(db_session, project_env)


@pytest_asyncio.fixture
async def api_client(db_session: AsyncSession, users: dict[str, User]):
    async def override_get_db():
        yield db_session

    token_to_user = {
        OWNER_TOKEN: "owner",
        VIEWER_TOKEN: "viewer",
        EDITOR_TOKEN: "editor",
        OUTSIDER_TOKEN: "outsider",
        ADMIN_TOKEN: "admin",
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
    async with httpx.AsyncClient(
        transport=transport, base_url="http://testserver"
    ) as client:
        yield client
    app.dependency_overrides.clear()


@pytest.fixture
def research_mode_enabled(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "AIDD_RESEARCH_MODE_ENABLED", True, raising=False)


def _headers(
    token: str = OWNER_TOKEN,
    *,
    key: str | None = None,
    if_match: str | None = None,
) -> dict[str, str]:
    headers = {"Authorization": f"Bearer {token}"}
    if key is not None:
        headers["X-Idempotency-Key"] = key
    if if_match is not None:
        headers["If-Match"] = if_match
    return headers


def _policy_body(default_grant_ref: str, **overrides: Any) -> dict[str, Any]:
    body: dict[str, Any] = {
        "mode": "internal_only",
        "external": False,
        "allowed": ["Local1", "Local2"],
        "preferred": "Local1",
        "outbound_classes": [],
        "currency": "CNY",
        "limit_minor": 100,
        "grant_ref": default_grant_ref,
    }
    body.update(overrides)
    return body


def _preview_body(
    policy_version: int,
    *,
    preference: str = "auto",
    context_ref: str = "ctx-1",
    role_ref: str = "lead",
) -> dict[str, Any]:
    return {
        "context_ref": context_ref,
        "role_ref": role_ref,
        "policy_version": policy_version,
        "preference": preference,
    }


async def _publish(
    client: httpx.AsyncClient,
    project_id: str,
    body: dict[str, Any],
    *,
    key: str,
    if_match: str = "0",
    token: str = OWNER_TOKEN,
) -> httpx.Response:
    return await client.post(
        f"/api/v1/projects/{project_id}/model-policies",
        headers=_headers(token, key=key, if_match=if_match),
        json=body,
    )


async def _preview(
    client: httpx.AsyncClient,
    project_id: str,
    body: dict[str, Any],
    *,
    key: str = "preview-1",
    token: str = OWNER_TOKEN,
) -> httpx.Response:
    return await client.post(
        f"/api/v1/projects/{project_id}/model-routes/preview",
        headers=_headers(token, key=key),
        json=body,
    )


async def _count(db: AsyncSession, model: Any) -> int:
    return int(
        (await db.execute(select(func.count()).select_from(model))).scalar_one()
    )


def _assert_error_envelope(
    response: httpx.Response,
    *,
    status_code: int,
    reason: str,
    fields: list[str] | None = None,
) -> dict[str, Any]:
    """契约 Error 信封：顶层无 detail 等额外字段，机器码在 data.reason/fields。"""
    assert response.status_code == status_code, response.text
    body = response.json()
    assert set(body) == {"code", "message", "data", "requestId", "timestamp"}
    assert body["code"] == status_code
    assert isinstance(body["message"], str) and body["message"]
    assert set(body["data"]) == {"reason", "fields"}
    assert body["data"]["reason"] == reason
    assert isinstance(body["data"]["fields"], list)
    if fields is not None:
        assert body["data"]["fields"] == fields
    return body


async def _policies(db: AsyncSession, project_id: str | None = None) -> list[ModelPolicyVersion]:
    stmt = select(ModelPolicyVersion).order_by(
        ModelPolicyVersion.project_id, ModelPolicyVersion.version
    )
    if project_id is not None:
        stmt = stmt.where(ModelPolicyVersion.project_id == project_id)
    result = await db.execute(stmt.execution_options(populate_existing=True))
    return list(result.scalars().all())


async def _seed_policy(
    db: AsyncSession,
    project_id: str,
    actor_id: str,
    *,
    version: int = 1,
    grant_ref: str,
    **overrides: Any,
) -> ModelPolicyVersion:
    data: dict[str, Any] = _policy_body(grant_ref)
    data.update(overrides)
    digest = policy_service.compute_policy_digest(data)
    row = ModelPolicyVersion(
        project_id=project_id,
        version=version,
        mode=data["mode"],
        external=bool(data["external"]),
        allowed=list(data["allowed"]),
        preferred=data["preferred"],
        outbound_classes=list(data["outbound_classes"]),
        currency=data["currency"],
        limit_minor=int(data["limit_minor"]),
        grant_ref=data["grant_ref"],
        state="published",
        actor_id=actor_id,
        digest=digest,
    )
    db.add(row)
    await db.commit()
    await db.refresh(row)
    return row


# ---------------------------------------------------------------------------
# API：policyPublish
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_policy_publish_versions_digest_and_stale_if_match(
    api_client: httpx.AsyncClient,
    db_session: AsyncSession,
    project_env: SimpleNamespace,
    deployments: dict[str, ModelDeployment],
    grant: SimpleNamespace,
    research_mode_enabled: None,
    external_http_guard: list[str],
) -> None:
    first_body = _policy_body(grant.grant_ref)
    first = await _publish(
        api_client, project_env.project_id, first_body, key="pub-1", if_match='"0"'
    )
    assert first.status_code == 200, first.text
    data = first.json()["data"]
    assert data == {"policy_version": 1, "state": "published"}

    rows = await _policies(db_session, project_env.project_id)
    assert len(rows) == 1
    row = rows[0]
    assert row.version == 1
    assert row.mode == "internal_only"
    assert row.external is False
    assert row.allowed == ["Local1", "Local2"]
    assert row.preferred == "Local1"
    assert row.outbound_classes == []
    assert row.currency == "CNY"
    assert row.limit_minor == 100
    assert row.grant_ref == grant.grant_ref
    assert row.state == "published"
    assert row.actor_id == str(project_env.users["owner"].id)
    assert row.digest == policy_service.compute_policy_digest(first_body)
    assert len(row.digest) == 64

    second_body = _policy_body(
        grant.grant_ref,
        allowed=["Local2", "Local1"],
        preferred="Local2",
        limit_minor=250,
    )
    second = await _publish(
        api_client, project_env.project_id, second_body, key="pub-2", if_match="1"
    )
    assert second.status_code == 200, second.text
    assert second.json()["data"] == {"policy_version": 2, "state": "published"}
    rows = await _policies(db_session, project_env.project_id)
    assert [item.version for item in rows] == [1, 2]
    # 旧版本保留只读，不被新版本覆盖。
    assert rows[0].preferred == "Local1"
    assert rows[0].limit_minor == 100
    assert rows[0].digest == policy_service.compute_policy_digest(first_body)
    assert rows[1].allowed == ["Local2", "Local1"]
    assert rows[1].preferred == "Local2"
    assert rows[1].digest == policy_service.compute_policy_digest(second_body)
    assert rows[1].digest != rows[0].digest
    assert external_http_guard == []

    stale = await _publish(
        api_client, project_env.project_id, first_body, key="pub-3", if_match="0"
    )
    _assert_error_envelope(
        stale,
        status_code=409,
        reason="STALE_POLICY_VERSION",
        fields=["If-Match"],
    )
    assert await _count(db_session, ModelPolicyVersion) == 2

    malformed = await _publish(
        api_client, project_env.project_id, first_body, key="pub-4", if_match="abc"
    )
    _assert_error_envelope(
        malformed,
        status_code=409,
        reason="STALE_POLICY_VERSION",
        fields=["If-Match"],
    )
    assert await _count(db_session, ModelPolicyVersion) == 2


@pytest.mark.asyncio
async def test_policy_publish_permissions_headers_and_missing_project(
    api_client: httpx.AsyncClient,
    db_session: AsyncSession,
    project_env: SimpleNamespace,
    deployments: dict[str, ModelDeployment],
    grant: SimpleNamespace,
    research_mode_enabled: None,
) -> None:
    body = _policy_body(grant.grant_ref)
    url = f"/api/v1/projects/{project_env.project_id}/model-policies"

    missing_key = await api_client.post(
        url, headers=_headers(OWNER_TOKEN, if_match="0"), json=body
    )
    assert missing_key.status_code == 422, missing_key.text

    missing_if_match = await api_client.post(
        url, headers=_headers(OWNER_TOKEN, key="no-if-match"), json=body
    )
    assert missing_if_match.status_code == 422, missing_if_match.text

    unauthenticated = await api_client.post(
        url,
        headers={"X-Idempotency-Key": "anon", "If-Match": "0"},
        json=body,
    )
    assert unauthenticated.status_code == 401, unauthenticated.text

    viewer = await _publish(
        api_client, project_env.project_id, body, key="viewer-1", token=VIEWER_TOKEN
    )
    assert viewer.status_code == 403, viewer.text
    editor = await _publish(
        api_client, project_env.project_id, body, key="editor-1", token=EDITOR_TOKEN
    )
    assert editor.status_code == 403, editor.text
    outsider = await _publish(
        api_client, project_env.project_id, body, key="outsider-1", token=OUTSIDER_TOKEN
    )
    assert outsider.status_code == 404, outsider.text
    assert await _count(db_session, ModelPolicyVersion) == 0

    missing_project = await _publish(
        api_client, "no-such-project", body, key="missing-proj-1"
    )
    assert missing_project.status_code == 404, missing_project.text

    admin = await _publish(
        api_client,
        project_env.project_id,
        body,
        key="admin-1",
        token=ADMIN_TOKEN,
    )
    assert admin.status_code == 200, admin.text
    assert admin.json()["data"] == {"policy_version": 1, "state": "published"}
    assert await _count(db_session, ModelPolicyVersion) == 1


@pytest.mark.asyncio
async def test_policy_publish_idempotency_and_replay_after_revocation(
    api_client: httpx.AsyncClient,
    db_session: AsyncSession,
    project_env: SimpleNamespace,
    deployments: dict[str, ModelDeployment],
    grant: SimpleNamespace,
    research_mode_enabled: None,
) -> None:
    body = _policy_body(grant.grant_ref)
    first = await _publish(
        api_client, project_env.project_id, body, key="idem-policy", if_match="0"
    )
    assert first.status_code == 200, first.text
    assert first.json()["data"]["policy_version"] == 1

    replay = await _publish(
        api_client, project_env.project_id, body, key="idem-policy", if_match="0"
    )
    assert replay.status_code == 200, replay.text
    assert replay.json() == first.json()
    assert await _count(db_session, ModelPolicyVersion) == 1

    conflict_body = _policy_body(grant.grant_ref, preferred="Local2")
    conflict = await _publish(
        api_client,
        project_env.project_id,
        conflict_body,
        key="idem-policy",
        if_match="0",
    )
    assert conflict.status_code == 409, conflict.text
    assert await _count(db_session, ModelPolicyVersion) == 1

    # 撤权：owner 降为 viewer 后，同键同体重放必须在进入幂等装饰器前被拒。
    membership = (
        await db_session.execute(
            select(ProjectMember).where(
                ProjectMember.project_id == project_env.project_id,
                ProjectMember.user_id == str(project_env.users["owner"].id),
            )
        )
    ).scalar_one()
    membership.role = "viewer"
    await db_session.commit()

    revoked_replay = await _publish(
        api_client, project_env.project_id, body, key="idem-policy", if_match="0"
    )
    assert revoked_replay.status_code == 403, revoked_replay.text
    assert await _count(db_session, ModelPolicyVersion) == 1


@pytest.mark.asyncio
async def test_policy_publish_rejects_invalid_fields_without_writes(
    api_client: httpx.AsyncClient,
    db_session: AsyncSession,
    project_env: SimpleNamespace,
    deployments: dict[str, ModelDeployment],
    grant: SimpleNamespace,
    research_mode_enabled: None,
) -> None:
    invalid_overrides: list[dict[str, Any]] = [
        {"mode": "hybrid"},
        {"external": True},
        {"external": 0},
        {"outbound_classes": ["public"]},
        {"allowed": []},
        {"allowed": ["Local1", "Local1"]},
        {"allowed": ["1bad"]},
        {"preferred": "Local2", "allowed": ["Local1"]},
        {"currency": "EUR"},
        {"limit_minor": -1},
        {"grant_ref": ""},
        {"unknown_field": "x"},
    ]
    for index, overrides in enumerate(invalid_overrides):
        body = _policy_body(grant.grant_ref, **overrides)
        response = await _publish(
            api_client,
            project_env.project_id,
            body,
            key=f"invalid-{index}",
            if_match="0",
        )
        assert response.status_code == 422, (overrides, response.text)
        assert await _count(db_session, ModelPolicyVersion) == 0

    # 服务层也执行同一套严格校验（不依赖 FastAPI/Pydantic）。
    with pytest.raises(PolicyServiceError) as exc_info:
        await policy_service.publish_model_policy(
            db_session,
            project_id=project_env.project_id,
            actor_id=str(project_env.users["owner"].id),
            payload=_policy_body(grant.grant_ref, mode="hybrid"),
            if_match_header="0",
        )
    assert exc_info.value.status_code == 422
    assert "mode" in exc_info.value.fields
    assert await _count(db_session, ModelPolicyVersion) == 0


@pytest.mark.asyncio
async def test_policy_publish_rejects_invalid_deployments_and_grants(
    api_client: httpx.AsyncClient,
    db_session: AsyncSession,
    project_env: SimpleNamespace,
    deployments: dict[str, ModelDeployment],
    grant: SimpleNamespace,
    research_mode_enabled: None,
) -> None:
    cases: list[tuple[dict[str, Any], str]] = [
        (
            _policy_body(
                grant.grant_ref, allowed=["MissingDep"], preferred="MissingDep"
            ),
            "DEPLOYMENT_NOT_FOUND",
        ),
        (
            _policy_body(
                grant.grant_ref, allowed=["Remote1"], preferred="Remote1"
            ),
            "EXTERNAL_NOT_ALLOWED",
        ),
        (
            _policy_body(
                grant.grant_ref,
                allowed=["LeakyEndpoint"],
                preferred="LeakyEndpoint",
            ),
            "EXTERNAL_NOT_ALLOWED",
        ),
        (
            _policy_body(
                grant.grant_ref,
                allowed=["LeakyProvider"],
                preferred="LeakyProvider",
            ),
            "EXTERNAL_NOT_ALLOWED",
        ),
        (
            _policy_body(
                grant.grant_ref, allowed=["LocalDrain"], preferred="LocalDrain"
            ),
            "DEPLOYMENT_UNAVAILABLE",
        ),
        (
            _policy_body(
                grant.grant_ref, allowed=["LocalDisabled"], preferred="LocalDisabled"
            ),
            "DEPLOYMENT_UNAVAILABLE",
        ),
        (
            _policy_body(
                grant.grant_ref, allowed=["ForeignDep"], preferred="ForeignDep"
            ),
            "DEPLOYMENT_NOT_ALLOWED",
        ),
    ]
    for index, (body, reason) in enumerate(cases):
        response = await _publish(
            api_client,
            project_env.project_id,
            body,
            key=f"bad-target-{index}",
            if_match="0",
        )
        _assert_error_envelope(response, status_code=422, reason=reason)
        assert await _count(db_session, ModelPolicyVersion) == 0

    revoked_grant = await _seed_grant(db_session, project_env, revoked=True)
    revoked = await _publish(
        api_client,
        project_env.project_id,
        _policy_body(revoked_grant.grant_ref),
        key="bad-grant-revoked",
        if_match="0",
    )
    _assert_error_envelope(
        revoked, status_code=422, reason="GRANT_REVOKED", fields=["grant_ref"]
    )
    assert await _count(db_session, ModelPolicyVersion) == 0

    expired_grant = await _seed_grant(db_session, project_env, expired=True)
    expired = await _publish(
        api_client,
        project_env.project_id,
        _policy_body(expired_grant.grant_ref),
        key="bad-grant-expired",
        if_match="0",
    )
    _assert_error_envelope(
        expired, status_code=422, reason="GRANT_EXPIRED", fields=["grant_ref"]
    )
    assert await _count(db_session, ModelPolicyVersion) == 0

    foreign_grant = await _seed_grant(
        db_session, project_env, project_id=project_env.other_project_id
    )
    foreign = await _publish(
        api_client,
        project_env.project_id,
        _policy_body(foreign_grant.grant_ref),
        key="bad-grant-foreign",
        if_match="0",
    )
    _assert_error_envelope(
        foreign, status_code=422, reason="GRANT_INVALID", fields=["grant_ref"]
    )
    assert await _count(db_session, ModelPolicyVersion) == 0

    unknown_grant = await _publish(
        api_client,
        project_env.project_id,
        _policy_body("missing-grant-ref"),
        key="bad-grant-unknown",
        if_match="0",
    )
    _assert_error_envelope(
        unknown_grant, status_code=422, reason="GRANT_INVALID", fields=["grant_ref"]
    )
    assert await _count(db_session, ModelPolicyVersion) == 0
    assert await _count(db_session, InferenceAttempt) == 0
    assert await _count(db_session, InferenceUsageEntry) == 0


def test_post_policy_publish_route_is_registered_under_research_flag() -> None:
    from app.api.v1 import research_inference

    paths = {
        (route.path, method.lower())
        for route in research_inference.router.routes
        for method in getattr(route, "methods", set())
    }
    assert ("/projects/{p}/model-policies", "post") in paths
    assert ("/projects/{p}/model-routes/preview", "post") in paths


# ---------------------------------------------------------------------------
# API：routePreview
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_route_preview_allow_is_read_only_and_falls_back(
    api_client: httpx.AsyncClient,
    db_session: AsyncSession,
    project_env: SimpleNamespace,
    deployments: dict[str, ModelDeployment],
    grant: SimpleNamespace,
    research_mode_enabled: None,
    external_http_guard: list[str],
) -> None:
    await _seed_policy(
        db_session,
        project_env.project_id,
        str(project_env.users["owner"].id),
        version=1,
        grant_ref=grant.grant_ref,
        allowed=["Local2", "Local1"],
        preferred="Local1",
        limit_minor=500,
    )

    response = await _preview(
        api_client,
        project_env.project_id,
        _preview_body(1, preference="auto"),
        key="preview-allow",
    )
    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert set(data) == {
        "decision",
        "deployment",
        "reason",
        "estimated_minor",
        "currency",
        "policy_version",
    }
    assert data == {
        "decision": "allow",
        "deployment": "Local1",
        "reason": "policy_match",
        "estimated_minor": 0,
        "currency": "CNY",
        "policy_version": 1,
    }
    assert await _count(db_session, InferenceAttempt) == 0
    assert await _count(db_session, InferenceUsageEntry) == 0
    assert len(await _policies(db_session, project_env.project_id)) == 1
    assert external_http_guard == []

    explicit = await _preview(
        api_client,
        project_env.project_id,
        _preview_body(1, preference="Local2"),
        key="preview-explicit",
    )
    assert explicit.status_code == 200, explicit.text
    assert explicit.json()["data"]["decision"] == "allow"
    assert explicit.json()["data"]["deployment"] == "Local2"

    disallowed = await _preview(
        api_client,
        project_env.project_id,
        _preview_body(1, preference="Remote1"),
        key="preview-disallowed-pref",
    )
    assert disallowed.status_code == 200, disallowed.text
    assert disallowed.json()["data"] == {
        "decision": "block",
        "deployment": None,
        "reason": "PREFERENCE_NOT_ALLOWED",
        "estimated_minor": 0,
        "currency": "CNY",
        "policy_version": 1,
    }

    # 首选部署停用后，自动模式在允许列表内回退到 Local2。
    deployments["Local1"].status = "disabled"
    await db_session.commit()
    fallback = await _preview(
        api_client,
        project_env.project_id,
        _preview_body(1, preference="auto"),
        key="preview-fallback",
    )
    assert fallback.status_code == 200, fallback.text
    assert fallback.json()["data"]["decision"] == "allow"
    assert fallback.json()["data"]["deployment"] == "Local2"
    assert await _count(db_session, InferenceAttempt) == 0
    assert await _count(db_session, InferenceUsageEntry) == 0
    assert external_http_guard == []


@pytest.mark.asyncio
async def test_route_preview_blocks_policy_states_and_external_targets(
    api_client: httpx.AsyncClient,
    db_session: AsyncSession,
    project_env: SimpleNamespace,
    deployments: dict[str, ModelDeployment],
    grant: SimpleNamespace,
    research_mode_enabled: None,
    external_http_guard: list[str],
) -> None:
    owner_id = str(project_env.users["owner"].id)

    missing = await _preview(
        api_client,
        project_env.project_id,
        _preview_body(0),
        key="preview-missing",
    )
    assert missing.status_code == 200, missing.text
    assert missing.json()["data"] == {
        "decision": "block",
        "deployment": None,
        "reason": "POLICY_NOT_FOUND",
        "estimated_minor": 0,
        "currency": "CNY",
        "policy_version": 0,
    }

    await _seed_policy(
        db_session, project_env.project_id, owner_id, version=1, grant_ref=grant.grant_ref
    )
    await _seed_policy(
        db_session, project_env.project_id, owner_id, version=2, grant_ref=grant.grant_ref
    )
    stale = await _preview(
        api_client,
        project_env.project_id,
        _preview_body(1),
        key="preview-stale",
    )
    assert stale.status_code == 200
    assert stale.json()["data"]["decision"] == "block"
    assert stale.json()["data"]["reason"] == "STALE_POLICY_VERSION"
    assert stale.json()["data"]["deployment"] is None
    assert stale.json()["data"]["estimated_minor"] == 0

    # 后续策略场景逐版推进：每次新版本即为最新，立即预览才能命中内容校验。
    state_cases = (
        (
            3,
            {
                "mode": "hybrid",
                "external": True,
                "outbound_classes": ["public"],
            },
            "EXTERNAL_NOT_ALLOWED",
        ),
        (
            4,
            {"outbound_classes": ["public"]},
            "EXTERNAL_NOT_ALLOWED",
        ),
        (
            5,
            {"allowed": ["Remote1"], "preferred": "Remote1"},
            "NO_COMPATIBLE_DEPLOYMENT",
        ),
        (
            6,
            {"allowed": ["MissingDep"], "preferred": "MissingDep"},
            "NO_COMPATIBLE_DEPLOYMENT",
        ),
    )
    for version, overrides, expected_reason in state_cases:
        await _seed_policy(
            db_session,
            project_env.project_id,
            owner_id,
            version=version,
            grant_ref=grant.grant_ref,
            **overrides,
        )
        response = await _preview(
            api_client,
            project_env.project_id,
            _preview_body(version),
            key=f"preview-v{version}",
        )
        assert response.status_code == 200, response.text
        data = response.json()["data"]
        assert data["decision"] == "block", (version, data)
        assert data["deployment"] is None
        assert data["reason"] == expected_reason
        assert data["estimated_minor"] == 0
        assert data["policy_version"] == version
        assert data["currency"] == "CNY"

    assert await _count(db_session, InferenceAttempt) == 0
    assert await _count(db_session, InferenceUsageEntry) == 0
    assert external_http_guard == []


@pytest.mark.asyncio
async def test_route_preview_revalidates_persisted_policy_and_stays_in_allowed(
    api_client: httpx.AsyncClient,
    db_session: AsyncSession,
    project_env: SimpleNamespace,
    deployments: dict[str, ModelDeployment],
    grant: SimpleNamespace,
    research_mode_enabled: None,
    external_http_guard: list[str],
) -> None:
    owner_id = str(project_env.users["owner"].id)
    # 预置策略的 preferred 不在 allowed：发布接口会拦，但历史/直接持久化的行
    # 必须由预览重新校验并显式 block，绝不能路由到不允许的部署。
    await _seed_policy(
        db_session,
        project_env.project_id,
        owner_id,
        version=1,
        grant_ref=grant.grant_ref,
        allowed=["Local1", "Local2"],
        preferred="Local3",
    )
    for key, preference in (
        ("preview-persisted-bad-pref-auto", "auto"),
        ("preview-persisted-bad-pref-explicit", "Local2"),
    ):
        response = await _preview(
            api_client,
            project_env.project_id,
            _preview_body(1, preference=preference),
            key=key,
        )
        assert response.status_code == 200, response.text
        assert response.json()["data"] == {
            "decision": "block",
            "deployment": None,
            "reason": "INVALID_POLICY",
            "estimated_minor": 0,
            "currency": "CNY",
            "policy_version": 1,
        }

    # auto 候选严格限定在 allowed 内：Local1 停用、Local2 健康但不在 allowed，
    # 只能 block，不能越出允许集合回退到 Local2。
    await _seed_policy(
        db_session,
        project_env.project_id,
        owner_id,
        version=2,
        grant_ref=grant.grant_ref,
        allowed=["Local1"],
        preferred="Local1",
    )
    deployments["Local1"].status = "disabled"
    await db_session.commit()
    restricted = await _preview(
        api_client,
        project_env.project_id,
        _preview_body(2, preference="auto"),
        key="preview-auto-allowed-only",
    )
    assert restricted.status_code == 200, restricted.text
    assert restricted.json()["data"] == {
        "decision": "block",
        "deployment": None,
        "reason": "NO_COMPATIBLE_DEPLOYMENT",
        "estimated_minor": 0,
        "currency": "CNY",
        "policy_version": 2,
    }

    # allowed 内合法候选可被 auto 选中。
    await _seed_policy(
        db_session,
        project_env.project_id,
        owner_id,
        version=3,
        grant_ref=grant.grant_ref,
        allowed=["Local1", "Local2"],
        preferred="Local2",
    )
    deployments["Local1"].status = "active"
    deployments["Local2"].status = "active"
    await db_session.commit()
    selected = await _preview(
        api_client,
        project_env.project_id,
        _preview_body(3, preference="auto"),
        key="preview-auto-within-allowed",
    )
    assert selected.status_code == 200, selected.text
    assert selected.json()["data"]["decision"] == "allow"
    assert selected.json()["data"]["deployment"] == "Local2"
    assert await _count(db_session, InferenceAttempt) == 0
    assert await _count(db_session, InferenceUsageEntry) == 0
    assert external_http_guard == []


@pytest.mark.asyncio
async def test_route_preview_blocks_revoked_expired_and_foreign_grants(
    api_client: httpx.AsyncClient,
    db_session: AsyncSession,
    project_env: SimpleNamespace,
    deployments: dict[str, ModelDeployment],
    grant: SimpleNamespace,
    research_mode_enabled: None,
    external_http_guard: list[str],
) -> None:
    owner_id = str(project_env.users["owner"].id)
    await _seed_policy(
        db_session, project_env.project_id, owner_id, version=1, grant_ref=grant.grant_ref
    )
    grant_row = (
        await db_session.execute(
            select(CampaignGrant).where(CampaignGrant.id == grant.grant_id)
        )
    ).scalar_one()

    grant_row.revoked_at = utcnow()
    await db_session.commit()
    revoked = await _preview(
        api_client,
        project_env.project_id,
        _preview_body(1),
        key="preview-grant-revoked",
    )
    assert revoked.status_code == 200
    assert revoked.json()["data"] == {
        "decision": "block",
        "deployment": None,
        "reason": "GRANT_REVOKED",
        "estimated_minor": 0,
        "currency": "CNY",
        "policy_version": 1,
    }

    grant_row.revoked_at = None
    grant_row.expires_at = utcnow() - timedelta(seconds=1)
    await db_session.commit()
    expired = await _preview(
        api_client,
        project_env.project_id,
        _preview_body(1),
        key="preview-grant-expired",
    )
    assert expired.status_code == 200
    assert expired.json()["data"]["decision"] == "block"
    assert expired.json()["data"]["reason"] == "GRANT_INVALID"
    assert expired.json()["data"]["deployment"] is None
    assert expired.json()["data"]["estimated_minor"] == 0

    # 跨项目授权（本项目策略引用了其它项目的 CampaignGrant）同样显示为非法。
    foreign_grant = await _seed_grant(
        db_session, project_env, project_id=project_env.other_project_id
    )
    await _seed_policy(
        db_session,
        project_env.project_id,
        owner_id,
        version=2,
        grant_ref=foreign_grant.grant_ref,
    )
    foreign = await _preview(
        api_client,
        project_env.project_id,
        _preview_body(2),
        key="preview-grant-foreign",
    )
    assert foreign.status_code == 200
    assert foreign.json()["data"]["decision"] == "block"
    assert foreign.json()["data"]["reason"] == "GRANT_INVALID"
    assert foreign.json()["data"]["deployment"] is None
    assert foreign.json()["data"]["estimated_minor"] == 0

    assert await _count(db_session, InferenceAttempt) == 0
    assert await _count(db_session, InferenceUsageEntry) == 0
    assert external_http_guard == []


@pytest.mark.asyncio
async def test_route_preview_queue_on_draining_or_no_concurrency(
    api_client: httpx.AsyncClient,
    db_session: AsyncSession,
    project_env: SimpleNamespace,
    deployments: dict[str, ModelDeployment],
    grant: SimpleNamespace,
    research_mode_enabled: None,
    external_http_guard: list[str],
) -> None:
    owner_id = str(project_env.users["owner"].id)
    await _seed_policy(
        db_session, project_env.project_id, owner_id, version=1, grant_ref=grant.grant_ref
    )

    deployments["Local1"].status = "draining"
    deployments["Local2"].status = "disabled"
    await db_session.commit()
    queued = await _preview(
        api_client,
        project_env.project_id,
        _preview_body(1),
        key="preview-queue-draining",
    )
    assert queued.status_code == 200, queued.text
    data = queued.json()["data"]
    assert data["decision"] == "queue"
    assert data["deployment"] == "Local1"
    assert data["estimated_minor"] == 0
    assert data["reason"] == "DEPLOYMENT_DRAINING"

    deployments["Local1"].status = "disabled"
    await db_session.commit()
    no_compatible = await _preview(
        api_client,
        project_env.project_id,
        _preview_body(1),
        key="preview-no-compatible",
    )
    assert no_compatible.status_code == 200
    assert no_compatible.json()["data"]["decision"] == "block"
    assert no_compatible.json()["data"]["reason"] == "NO_COMPATIBLE_DEPLOYMENT"
    assert no_compatible.json()["data"]["deployment"] is None

    # 恢复 Local1 活跃但并发槽已满（concurrency=1，占位一个 reserved 尝试）。
    deployments["Local1"].status = "active"
    deployments["Local1"].concurrency = 1
    db_session.add(
        InferenceAttempt(
            project_id=project_env.project_id,
            campaign_id=None,
            request_key="slot-holder",
            attempt_no=1,
            role_ref="lead",
            context_ref="ctx-slot",
            policy_version=1,
            deployment_id="Local1",
            status="reserved",
            estimated_minor=0,
            actual_minor=None,
            currency="CNY",
        )
    )
    await db_session.commit()
    full = await _preview(
        api_client,
        project_env.project_id,
        _preview_body(1),
        key="preview-queue-concurrency",
    )
    assert full.status_code == 200, full.text
    assert full.json()["data"]["decision"] == "queue"
    assert full.json()["data"]["deployment"] == "Local1"
    assert full.json()["data"]["reason"] == "NO_AVAILABLE_CONCURRENCY"
    assert full.json()["data"]["estimated_minor"] == 0
    assert await _count(db_session, InferenceUsageEntry) == 0
    assert external_http_guard == []


@pytest.mark.asyncio
async def test_route_preview_idempotency_and_permissions(
    api_client: httpx.AsyncClient,
    db_session: AsyncSession,
    project_env: SimpleNamespace,
    deployments: dict[str, ModelDeployment],
    grant: SimpleNamespace,
    research_mode_enabled: None,
) -> None:
    owner_id = str(project_env.users["owner"].id)
    await _seed_policy(
        db_session, project_env.project_id, owner_id, version=1, grant_ref=grant.grant_ref
    )
    body = _preview_body(1)
    url = f"/api/v1/projects/{project_env.project_id}/model-routes/preview"

    missing_key = await api_client.post(
        url, headers=_headers(OWNER_TOKEN), json=body
    )
    assert missing_key.status_code == 422, missing_key.text

    unauth = await api_client.post(
        url, headers={"X-Idempotency-Key": "anon"}, json=body
    )
    assert unauth.status_code == 401, unauth.text

    viewer = await _preview(
        api_client, project_env.project_id, body, key="viewer-preview", token=VIEWER_TOKEN
    )
    assert viewer.status_code == 200, viewer.text
    assert viewer.json()["data"]["decision"] == "allow"

    outsider = await _preview(
        api_client,
        project_env.project_id,
        body,
        key="outsider-preview",
        token=OUTSIDER_TOKEN,
    )
    assert outsider.status_code == 404, outsider.text

    missing_project = await _preview(
        api_client, "no-such-project", body, key="missing-project-preview"
    )
    assert missing_project.status_code == 404, missing_project.text

    first = await _preview(
        api_client, project_env.project_id, body, key="idem-preview"
    )
    assert first.status_code == 200, first.text
    replay = await _preview(
        api_client, project_env.project_id, body, key="idem-preview"
    )
    assert replay.status_code == 200, replay.text
    assert replay.json() == first.json()

    conflict = await _preview(
        api_client,
        project_env.project_id,
        _preview_body(1, preference="Local2"),
        key="idem-preview",
    )
    assert conflict.status_code == 409, conflict.text

    assert await _count(db_session, InferenceAttempt) == 0
    assert await _count(db_session, InferenceUsageEntry) == 0
    assert len(await _policies(db_session, project_env.project_id)) == 1


@pytest.mark.asyncio
async def test_research_inference_routes_hidden_when_flag_disabled(
    api_client: httpx.AsyncClient,
    project_env: SimpleNamespace,
    grant: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "AIDD_RESEARCH_MODE_ENABLED", False, raising=False)
    publish = await _publish(
        api_client,
        project_env.project_id,
        _policy_body(grant.grant_ref),
        key="flag-off-publish",
    )
    assert publish.status_code == 404, publish.text
    preview = await _preview(
        api_client,
        project_env.project_id,
        _preview_body(1),
        key="flag-off-preview",
    )
    assert preview.status_code == 404, preview.text


# ---------------------------------------------------------------------------
# 服务：策略纯函数
# ---------------------------------------------------------------------------


def test_policy_parsers_and_internal_endpoint_checks() -> None:
    assert policy_service.parse_if_match("0") == 0
    assert policy_service.parse_if_match('"12"') == 12
    with pytest.raises(PolicyConflictError) as exc_info:
        policy_service.parse_if_match("-1")
    assert exc_info.value.status_code == 409
    assert exc_info.value.reason == "STALE_POLICY_VERSION"

    assert policy_service.endpoint_is_internal("http://127.0.0.1:8000/v1") is True
    assert policy_service.endpoint_is_internal("http://10.0.0.5:8000/v1") is True
    assert policy_service.endpoint_is_internal("http://llm.internal/v1") is True
    assert policy_service.endpoint_is_internal("http://llm.svc.cluster.local/v1") is True
    assert policy_service.endpoint_is_internal("https://203.0.113.10/v1") is False
    assert policy_service.endpoint_is_internal("https://public.example/v1") is False
    assert policy_service.endpoint_is_internal("http://user@127.0.0.1/v1") is False
    assert policy_service.endpoint_is_internal("http://127.0.0.1/v1?x=1") is False


# ---------------------------------------------------------------------------
# 服务：推理尝试账
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_reserve_attempt_unique_replay_conflict_and_insufficient(
    db_session: AsyncSession,
    project_env: SimpleNamespace,
    deployments: dict[str, ModelDeployment],
    grant: SimpleNamespace,
) -> None:
    owner_id = str(project_env.users["owner"].id)
    await _seed_policy(
        db_session,
        project_env.project_id,
        owner_id,
        version=1,
        grant_ref=grant.grant_ref,
        limit_minor=100,
    )
    common = {
        "project_id": project_env.project_id,
        "policy_version": 1,
        "deployment_id": "Local1",
        "role_ref": "lead",
        "context_ref": "ctx-1",
        "currency": "CNY",
    }

    first = await ledger_service.reserve_attempt(
        db_session,
        request_key="req-1",
        attempt_no=1,
        estimated_minor=30,
        **common,
    )
    assert first.replayed is False
    assert first.attempt.status == "reserved"
    assert first.attempt.estimated_minor == 30
    assert first.attempt.actual_minor is None
    assert first.entry is not None
    assert first.entry.kind == "reserve"
    assert first.entry.units_minor == 30
    assert first.entry.receipt_ref is None
    usage = await ledger_service.compute_usage(
        db_session, project_env.project_id, currency="CNY"
    )
    assert (usage.limit_minor, usage.held_minor, usage.pending_minor, usage.settled_minor) == (
        100,
        30,
        0,
        0,
    )
    assert usage.available_minor == 70

    replay = await ledger_service.reserve_attempt(
        db_session,
        request_key="req-1",
        attempt_no=1,
        estimated_minor=30,
        **common,
    )
    assert replay.replayed is True
    assert str(replay.attempt.id) == str(first.attempt.id)
    assert await _count(db_session, InferenceAttempt) == 1
    assert await _count(db_session, InferenceUsageEntry) == 1
    usage = await ledger_service.compute_usage(db_session, project_env.project_id)
    assert usage.available_minor == 70

    with pytest.raises(LedgerError) as exc_info:
        await ledger_service.reserve_attempt(
            db_session,
            request_key="req-1",
            attempt_no=1,
            estimated_minor=31,
            **common,
        )
    assert exc_info.value.reason == "KEY_REUSED"
    assert await _count(db_session, InferenceAttempt) == 1
    assert await _count(db_session, InferenceUsageEntry) == 1

    with pytest.raises(LedgerError) as exc_info:
        await ledger_service.reserve_attempt(
            db_session,
            request_key="req-2",
            attempt_no=1,
            estimated_minor=80,
            **common,
        )
    assert exc_info.value.reason == "INSUFFICIENT_LIMIT"
    assert await _count(db_session, InferenceAttempt) == 1
    assert await _count(db_session, InferenceUsageEntry) == 1

    second = await ledger_service.reserve_attempt(
        db_session,
        request_key="req-3",
        attempt_no=1,
        estimated_minor=70,
        **common,
    )
    assert second.replayed is False
    usage = await ledger_service.compute_usage(db_session, project_env.project_id)
    assert usage.held_minor == 100
    assert usage.available_minor == 0

    with pytest.raises(LedgerError) as exc_info:
        await ledger_service.reserve_attempt(
            db_session,
            request_key="req-4",
            attempt_no=1,
            estimated_minor=1,
            **common,
        )
    assert exc_info.value.reason == "INSUFFICIENT_LIMIT"

    zero = await ledger_service.reserve_attempt(
        db_session,
        request_key="req-zero",
        attempt_no=1,
        estimated_minor=0,
        **common,
    )
    assert zero.replayed is False
    usage = await ledger_service.compute_usage(db_session, project_env.project_id)
    assert usage.available_minor == 0

    retry = await ledger_service.reserve_attempt(
        db_session,
        request_key="req-1",
        attempt_no=2,
        estimated_minor=0,
        **common,
    )
    assert retry.replayed is False
    assert str(retry.attempt.id) != str(first.attempt.id)


@pytest.mark.asyncio
async def test_reserve_concurrent_requests_serialize_and_reject_over_limit(
    tmp_path: Path,
) -> None:
    """两个并发预留（不同 request_key）只能有一个成功，不得超额或重复挂账。"""
    db_path = (tmp_path / "dev12-concurrent.db").as_posix()
    engine = create_async_engine(
        f"sqlite+aiosqlite:///{db_path}",
        connect_args={"timeout": 10},
    )
    session_factory = async_sessionmaker(
        engine, expire_on_commit=False, autoflush=False
    )
    try:
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        async with session_factory() as setup:
            owner = await _create_user(setup, "conc@example.com", "conc-owner")
            organization = Organization(name="Conc Org", slug="conc-org")
            setup.add(organization)
            await setup.flush()
            project = Project(
                organization_id=str(organization.id),
                created_by=str(owner.id),
                name="并发预留项目",
                goal="并发预留回归",
            )
            setup.add(project)
            await setup.flush()
            project_env = SimpleNamespace(
                project_id=str(project.id),
                users={"owner": owner},
            )
            grant = await _seed_grant(setup, project_env)
            setup.add(_deployment("Local1", concurrency=5))
            await setup.commit()
            await _seed_policy(
                setup,
                project_env.project_id,
                str(owner.id),
                version=1,
                grant_ref=grant.grant_ref,
                limit_minor=100,
            )
            project_id = project_env.project_id

        async def _reserve(request_key: str, estimated_minor: int):
            async with session_factory() as session:
                return await ledger_service.reserve_attempt(
                    session,
                    project_id=project_id,
                    request_key=request_key,
                    attempt_no=1,
                    policy_version=1,
                    deployment_id="Local1",
                    role_ref="lead",
                    context_ref="ctx-concurrent",
                    estimated_minor=estimated_minor,
                    currency="CNY",
                )

        results = await asyncio.gather(
            _reserve("conc-a", 60),
            _reserve("conc-b", 60),
            return_exceptions=True,
        )
        successes = [item for item in results if not isinstance(item, BaseException)]
        errors = [item for item in results if isinstance(item, LedgerError)]
        assert len(successes) == 1, results
        assert len(errors) == 1, results
        assert errors[0].reason == "INSUFFICIENT_LIMIT"

        async with session_factory() as check:
            assert await _count(check, InferenceAttempt) == 1
            assert await _count(check, InferenceUsageEntry) == 1
            usage = await ledger_service.compute_usage(
                check, project_id, currency="CNY"
            )
            assert usage.limit_minor == 100
            assert usage.held_minor == 60
            assert usage.available_minor == 40

        # 同键并发：只落一条尝试与一条 reserve 流水，另一请求幂等重放。
        same_key_results = await asyncio.gather(
            _reserve("conc-same", 10),
            _reserve("conc-same", 10),
        )
        assert sorted(item.replayed for item in same_key_results) == [False, True]
        assert len({str(item.attempt.id) for item in same_key_results}) == 1
        async with session_factory() as check:
            assert await _count(check, InferenceAttempt) == 2
            assert await _count(check, InferenceUsageEntry) == 2
            usage = await ledger_service.compute_usage(
                check, project_id, currency="CNY"
            )
            assert usage.held_minor == 70
            assert usage.available_minor == 30
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_reserve_attempt_revalidates_policy_grant_and_deployment(
    db_session: AsyncSession,
    project_env: SimpleNamespace,
    deployments: dict[str, ModelDeployment],
    grant: SimpleNamespace,
) -> None:
    owner_id = str(project_env.users["owner"].id)
    await _seed_policy(
        db_session,
        project_env.project_id,
        owner_id,
        version=1,
        grant_ref=grant.grant_ref,
        limit_minor=100,
    )
    common = {
        "project_id": project_env.project_id,
        "request_key": "ctx-req",
        "attempt_no": 1,
        "deployment_id": "Local1",
        "role_ref": "lead",
        "context_ref": "ctx-1",
        "estimated_minor": 10,
        "currency": "CNY",
    }

    with pytest.raises(LedgerError) as exc_info:
        await ledger_service.reserve_attempt(db_session, policy_version=0, **common)
    assert exc_info.value.reason == "STALE_POLICY_VERSION"

    with pytest.raises(LedgerError) as exc_info:
        await ledger_service.reserve_attempt(db_session, policy_version=99, **common)
    assert exc_info.value.reason == "STALE_POLICY_VERSION"

    with pytest.raises(LedgerError) as exc_info:
        await ledger_service.reserve_attempt(
            db_session, policy_version=1, **{**common, "deployment_id": "Remote1"}
        )
    assert exc_info.value.reason == "DEPLOYMENT_NOT_ALLOWED"

    with pytest.raises(LedgerError) as exc_info:
        await ledger_service.reserve_attempt(
            db_session, policy_version=1, **{**common, "currency": "USD"}
        )
    assert exc_info.value.reason == "CURRENCY_MISMATCH"

    grant_row = (
        await db_session.execute(
            select(CampaignGrant).where(CampaignGrant.id == grant.grant_id)
        )
    ).scalar_one()
    grant_row.revoked_at = utcnow()
    await db_session.commit()
    with pytest.raises(LedgerError) as exc_info:
        await ledger_service.reserve_attempt(db_session, policy_version=1, **common)
    assert exc_info.value.reason == "GRANT_REVOKED"

    grant_row.revoked_at = None
    grant_row.expires_at = utcnow() - timedelta(seconds=1)
    await db_session.commit()
    with pytest.raises(LedgerError) as exc_info:
        await ledger_service.reserve_attempt(db_session, policy_version=1, **common)
    assert exc_info.value.reason == "GRANT_INVALID"

    grant_row.expires_at = None
    await db_session.commit()
    deployments["Local1"].status = "disabled"
    await db_session.commit()
    with pytest.raises(LedgerError) as exc_info:
        await ledger_service.reserve_attempt(db_session, policy_version=1, **common)
    assert exc_info.value.reason == "DEPLOYMENT_UNAVAILABLE"

    deployments["Local1"].status = "active"
    await db_session.commit()
    await _seed_policy(
        db_session,
        project_env.project_id,
        owner_id,
        version=2,
        grant_ref=grant.grant_ref,
        allowed=["Remote1"],
        preferred="Remote1",
    )
    with pytest.raises(LedgerError) as exc_info:
        await ledger_service.reserve_attempt(
            db_session,
            policy_version=2,
            **{
                **common,
                "deployment_id": "Remote1",
            },
        )
    assert exc_info.value.reason == "EXTERNAL_NOT_ALLOWED"

    assert await _count(db_session, InferenceAttempt) == 0
    assert await _count(db_session, InferenceUsageEntry) == 0


@pytest.mark.asyncio
async def test_unknown_retains_reserve_and_blocks_release(
    db_session: AsyncSession,
    project_env: SimpleNamespace,
    deployments: dict[str, ModelDeployment],
    grant: SimpleNamespace,
) -> None:
    owner_id = str(project_env.users["owner"].id)
    await _seed_policy(
        db_session,
        project_env.project_id,
        owner_id,
        version=1,
        grant_ref=grant.grant_ref,
        limit_minor=100,
    )
    reserved = await ledger_service.reserve_attempt(
        db_session,
        project_id=project_env.project_id,
        request_key="unknown-req",
        attempt_no=1,
        policy_version=1,
        deployment_id="Local1",
        role_ref="lead",
        context_ref="ctx-unknown",
        estimated_minor=30,
        currency="CNY",
    )

    unknown = await ledger_service.mark_attempt_unknown(
        db_session,
        reserved.attempt.id,
        reason="timeout",
        external_request_id="ext-1",
    )
    assert unknown.replayed is False
    assert unknown.attempt.status == "unknown"
    assert unknown.attempt.external_request_id == "ext-1"
    assert unknown.pending_minor == 30

    entries = (
        await db_session.execute(
            select(InferenceUsageEntry).where(
                InferenceUsageEntry.attempt_id == reserved.attempt.id
            )
        )
    ).scalars().all()
    assert [entry.kind for entry in entries] == ["reserve"]
    usage = await ledger_service.compute_usage(db_session, project_env.project_id)
    assert usage.pending_minor == 30
    assert usage.held_minor == 0
    assert usage.settled_minor == 0
    assert usage.available_minor == 70

    repeated = await ledger_service.mark_attempt_unknown(
        db_session, reserved.attempt.id, reason="timeout again"
    )
    assert repeated.replayed is True
    assert await _count(db_session, InferenceUsageEntry) == 1
    usage = await ledger_service.compute_usage(db_session, project_env.project_id)
    assert usage.available_minor == 70

    with pytest.raises(LedgerError) as exc_info:
        await ledger_service.release_unbilled_attempt(
            db_session, attempt_id=reserved.attempt.id, reason="try release unknown"
        )
    assert exc_info.value.reason == "ATTEMPT_UNKNOWN"
    assert await _count(db_session, InferenceUsageEntry) == 1
    usage = await ledger_service.compute_usage(db_session, project_env.project_id)
    assert usage.available_minor == 70

    settled = await ledger_service.settle_attempt(
        db_session,
        attempt_id=reserved.attempt.id,
        receipt_ref="R-unknown",
        actual_minor=25,
    )
    assert settled.replayed is False
    assert settled.attempt.status == "settled"
    assert settled.attempt.actual_minor == 25
    assert settled.over_estimated is False
    usage = await ledger_service.compute_usage(db_session, project_env.project_id)
    assert usage.settled_minor == 25
    assert usage.pending_minor == 0
    assert usage.held_minor == 0
    assert usage.available_minor == 75

    with pytest.raises(LedgerError) as exc_info:
        await ledger_service.mark_attempt_unknown(db_session, reserved.attempt.id)
    assert exc_info.value.reason == "ATTEMPT_SETTLED"


@pytest.mark.asyncio
async def test_settle_idempotent_receipt_dedupe_and_conflicts(
    db_session: AsyncSession,
    project_env: SimpleNamespace,
    deployments: dict[str, ModelDeployment],
    grant: SimpleNamespace,
) -> None:
    owner_id = str(project_env.users["owner"].id)
    await _seed_policy(
        db_session,
        project_env.project_id,
        owner_id,
        version=1,
        grant_ref=grant.grant_ref,
        limit_minor=100,
    )
    common = {
        "project_id": project_env.project_id,
        "policy_version": 1,
        "deployment_id": "Local1",
        "role_ref": "lead",
        "context_ref": "ctx-settle",
        "currency": "CNY",
    }
    first = await ledger_service.reserve_attempt(
        db_session, request_key="settle-1", attempt_no=1, estimated_minor=40, **common
    )
    settled = await ledger_service.settle_attempt(
        db_session,
        attempt_id=first.attempt.id,
        receipt_ref="R-1",
        actual_minor=35,
    )
    assert settled.replayed is False
    assert settled.attempt.status == "settled"
    assert settled.attempt.actual_minor == 35
    assert settled.entry is not None
    assert settled.entry.kind == "settle"
    assert settled.entry.units_minor == 35
    usage = await ledger_service.compute_usage(db_session, project_env.project_id)
    assert usage.settled_minor == 35
    assert usage.held_minor == 0
    assert usage.available_minor == 65

    replay = await ledger_service.settle_attempt(
        db_session,
        attempt_id=first.attempt.id,
        receipt_ref="R-1",
        actual_minor=35,
    )
    assert replay.replayed is True
    assert await _count(db_session, InferenceUsageEntry) == 2
    usage = await ledger_service.compute_usage(db_session, project_env.project_id)
    assert usage.available_minor == 65

    with pytest.raises(LedgerError) as exc_info:
        await ledger_service.settle_attempt(
            db_session,
            attempt_id=first.attempt.id,
            receipt_ref="R-1",
            actual_minor=36,
        )
    assert exc_info.value.reason == "RECEIPT_CONFLICT"
    usage = await ledger_service.compute_usage(db_session, project_env.project_id)
    assert usage.available_minor == 65

    with pytest.raises(LedgerError) as exc_info:
        await ledger_service.settle_attempt(
            db_session,
            attempt_id=first.attempt.id,
            receipt_ref="R-other",
            actual_minor=35,
        )
    assert exc_info.value.reason == "RECEIPT_CONFLICT"

    second = await ledger_service.reserve_attempt(
        db_session, request_key="settle-2", attempt_no=1, estimated_minor=20, **common
    )
    usage = await ledger_service.compute_usage(db_session, project_env.project_id)
    assert usage.held_minor == 20
    assert usage.available_minor == 45

    with pytest.raises(LedgerError) as exc_info:
        await ledger_service.settle_attempt(
            db_session,
            attempt_id=second.attempt.id,
            receipt_ref="R-1",
            actual_minor=20,
        )
    assert exc_info.value.reason == "RECEIPT_CONFLICT"
    assert await _count(db_session, InferenceUsageEntry) == 3

    second_settle = await ledger_service.settle_attempt(
        db_session,
        attempt_id=second.attempt.id,
        receipt_ref="R-2",
        actual_minor=20,
    )
    assert second_settle.replayed is False
    assert second_settle.attempt.status == "settled"
    usage = await ledger_service.compute_usage(db_session, project_env.project_id)
    assert usage.settled_minor == 55
    assert usage.held_minor == 0
    assert usage.available_minor == 45

    with pytest.raises(LedgerError) as exc_info:
        await ledger_service.release_unbilled_attempt(
            db_session, attempt_id=first.attempt.id, reason="too late"
        )
    assert exc_info.value.reason == "ATTEMPT_SETTLED"

    # SQLite 多 NULL 允许：多个无回单的 reserve 流水并存，逻辑层仍按 (attempt, kind) 去重。
    reserve_entries = (
        await db_session.execute(
            select(InferenceUsageEntry).where(InferenceUsageEntry.kind == "reserve")
        )
    ).scalars().all()
    assert len(reserve_entries) == 2
    assert {entry.receipt_ref for entry in reserve_entries} == {None}


@pytest.mark.asyncio
async def test_settle_over_estimate_preserves_actual_and_freezes_new_reserve(
    db_session: AsyncSession,
    project_env: SimpleNamespace,
    deployments: dict[str, ModelDeployment],
    grant: SimpleNamespace,
    caplog: pytest.LogCaptureFixture,
) -> None:
    owner_id = str(project_env.users["owner"].id)
    await _seed_policy(
        db_session,
        project_env.project_id,
        owner_id,
        version=1,
        grant_ref=grant.grant_ref,
        limit_minor=100,
    )
    reserved = await ledger_service.reserve_attempt(
        db_session,
        project_id=project_env.project_id,
        request_key="over-req",
        attempt_no=1,
        policy_version=1,
        deployment_id="Local1",
        role_ref="lead",
        context_ref="ctx-over",
        estimated_minor=60,
        currency="CNY",
    )
    with caplog.at_level("WARNING"):
        settled = await ledger_service.settle_attempt(
            db_session,
            attempt_id=reserved.attempt.id,
            receipt_ref="R-over",
            actual_minor=130,
        )
    assert settled.replayed is False
    assert settled.over_estimated is True
    assert settled.over_limit is True
    assert settled.available_minor == -30
    assert settled.attempt.actual_minor == 130
    assert settled.attempt.status == "settled"

    usage = await ledger_service.compute_usage(db_session, project_env.project_id)
    assert usage.settled_minor == 130
    assert usage.held_minor == 0
    assert usage.pending_minor == 0
    assert usage.available_minor == -30
    assert usage.over_limit is True
    settle_entry = (
        await db_session.execute(
            select(InferenceUsageEntry).where(
                InferenceUsageEntry.attempt_id == reserved.attempt.id,
                InferenceUsageEntry.kind == "settle",
            )
        )
    ).scalar_one()
    assert settle_entry.units_minor == 130
    assert settle_entry.receipt_ref == "R-over"
    assert any("over estimate/limit" in record.message for record in caplog.records)

    with pytest.raises(LedgerError) as exc_info:
        await ledger_service.reserve_attempt(
            db_session,
            project_id=project_env.project_id,
            request_key="over-new",
            attempt_no=1,
            policy_version=1,
            deployment_id="Local1",
            role_ref="lead",
            context_ref="ctx-over-2",
            estimated_minor=1,
            currency="CNY",
        )
    assert exc_info.value.reason == "INSUFFICIENT_LIMIT"
    assert await _count(db_session, InferenceAttempt) == 1
    assert await _count(db_session, InferenceUsageEntry) == 2


@pytest.mark.asyncio
async def test_release_only_for_explicit_not_billed_statuses(
    db_session: AsyncSession,
    project_env: SimpleNamespace,
    deployments: dict[str, ModelDeployment],
    grant: SimpleNamespace,
) -> None:
    owner_id = str(project_env.users["owner"].id)
    await _seed_policy(
        db_session,
        project_env.project_id,
        owner_id,
        version=1,
        grant_ref=grant.grant_ref,
        limit_minor=100,
    )
    common = {
        "project_id": project_env.project_id,
        "policy_version": 1,
        "deployment_id": "Local1",
        "role_ref": "lead",
        "context_ref": "ctx-release",
        "currency": "CNY",
    }

    first = await ledger_service.reserve_attempt(
        db_session, request_key="rel-1", attempt_no=1, estimated_minor=25, **common
    )
    with pytest.raises(LedgerError) as exc_info:
        await ledger_service.release_unbilled_attempt(
            db_session, attempt_id=first.attempt.id, reason="not explicit"
        )
    assert exc_info.value.reason == "ATTEMPT_NOT_RELEASABLE"
    usage = await ledger_service.compute_usage(db_session, project_env.project_id)
    assert usage.held_minor == 25
    assert usage.available_minor == 75
    assert await _count(db_session, InferenceUsageEntry) == 1

    attempt_row = (
        await db_session.execute(
            select(InferenceAttempt).where(InferenceAttempt.id == first.attempt.id)
        )
    ).scalar_one()
    attempt_row.status = "failed_before_send"
    await db_session.commit()
    released = await ledger_service.release_unbilled_attempt(
        db_session, attempt_id=first.attempt.id, reason="not_sent"
    )
    assert released.replayed is False
    assert released.released_minor == 25
    assert released.entry is not None
    assert released.entry.kind == "release"
    assert released.entry.units_minor == 25
    assert released.entry.source_event == "not_sent"
    usage = await ledger_service.compute_usage(db_session, project_env.project_id)
    assert usage.held_minor == 0
    assert usage.available_minor == 100
    assert await _count(db_session, InferenceUsageEntry) == 2

    replay = await ledger_service.release_unbilled_attempt(
        db_session, attempt_id=first.attempt.id, reason="not_sent"
    )
    assert replay.replayed is True
    assert await _count(db_session, InferenceUsageEntry) == 2

    second = await ledger_service.reserve_attempt(
        db_session, request_key="rel-2", attempt_no=1, estimated_minor=30, **common
    )
    second_row = (
        await db_session.execute(
            select(InferenceAttempt).where(InferenceAttempt.id == second.attempt.id)
        )
    ).scalar_one()
    second_row.status = "known_not_billed"
    await db_session.commit()
    second_release = await ledger_service.release_unbilled_attempt(
        db_session, attempt_id=second.attempt.id, reason="provider rejected"
    )
    assert second_release.replayed is False
    assert second_release.released_minor == 30
    usage = await ledger_service.compute_usage(db_session, project_env.project_id)
    assert usage.held_minor == 0
    assert usage.available_minor == 100

    third = await ledger_service.reserve_attempt(
        db_session, request_key="rel-3", attempt_no=1, estimated_minor=10, **common
    )
    third_row = (
        await db_session.execute(
            select(InferenceAttempt).where(InferenceAttempt.id == third.attempt.id)
        )
    ).scalar_one()
    third_row.status = "some_unknown_state"
    await db_session.commit()
    with pytest.raises(LedgerError) as exc_info:
        await ledger_service.release_unbilled_attempt(
            db_session, attempt_id=third.attempt.id, reason="unknown state"
        )
    assert exc_info.value.reason == "ATTEMPT_NOT_RELEASABLE"
    usage = await ledger_service.compute_usage(db_session, project_env.project_id)
    assert usage.held_minor == 10
    assert usage.available_minor == 90

    with pytest.raises(LedgerError) as exc_info:
        await ledger_service.reserve_attempt(
            db_session,
            request_key="rel-invalid",
            attempt_no=0,
            estimated_minor=1,
            **common,
        )
    assert exc_info.value.reason == "INVALID_ARGUMENT"
    with pytest.raises(LedgerError) as exc_info:
        await ledger_service.settle_attempt(
            db_session, attempt_id=third.attempt.id, receipt_ref="", actual_minor=-1
        )
    assert exc_info.value.reason == "INVALID_ARGUMENT"


@pytest.mark.asyncio
async def test_compute_usage_matches_design_example_without_double_counting(
    db_session: AsyncSession,
    project_env: SimpleNamespace,
    deployments: dict[str, ModelDeployment],
    grant: SimpleNamespace,
) -> None:
    owner_id = str(project_env.users["owner"].id)
    await _seed_policy(
        db_session,
        project_env.project_id,
        owner_id,
        version=1,
        grant_ref=grant.grant_ref,
        limit_minor=5000,
    )
    common = {
        "project_id": project_env.project_id,
        "policy_version": 1,
        "deployment_id": "Local1",
        "role_ref": "lead",
        "currency": "CNY",
    }

    held_attempt = await ledger_service.reserve_attempt(
        db_session,
        request_key="usage-held",
        attempt_no=1,
        context_ref="ctx-held",
        estimated_minor=500,
        **common,
    )
    pending_attempt = await ledger_service.reserve_attempt(
        db_session,
        request_key="usage-pending",
        attempt_no=1,
        context_ref="ctx-pending",
        estimated_minor=300,
        **common,
    )
    await ledger_service.mark_attempt_unknown(db_session, pending_attempt.attempt.id)
    settled_attempt = await ledger_service.reserve_attempt(
        db_session,
        request_key="usage-settled",
        attempt_no=1,
        context_ref="ctx-settled",
        estimated_minor=1500,
        **common,
    )
    await ledger_service.settle_attempt(
        db_session,
        attempt_id=settled_attempt.attempt.id,
        receipt_ref="R-usage",
        actual_minor=1200,
    )
    released_attempt = await ledger_service.reserve_attempt(
        db_session,
        request_key="usage-released",
        attempt_no=1,
        context_ref="ctx-released",
        estimated_minor=400,
        **common,
    )
    released_row = (
        await db_session.execute(
            select(InferenceAttempt).where(
                InferenceAttempt.id == released_attempt.attempt.id
            )
        )
    ).scalar_one()
    released_row.status = "failed_before_send"
    await db_session.commit()
    await ledger_service.release_unbilled_attempt(
        db_session, attempt_id=released_attempt.attempt.id, reason="not_sent"
    )

    usage = await ledger_service.compute_usage(db_session, project_env.project_id, currency="CNY")
    assert usage.limit_minor == 5000
    assert usage.settled_minor == 1200
    assert usage.held_minor == 500
    assert usage.pending_minor == 300
    assert usage.available_minor == 3000
    assert usage.over_limit is False
    assert usage.currency == "CNY"
    assert usage["available_minor"] == 3000
    assert usage.to_dict()["limit_minor"] == 5000
    assert str(held_attempt.attempt.id)
    assert await _count(db_session, InferenceUsageEntry) == 6

    # 其他币种不混入 CNY 口径。
    usd_usage = await ledger_service.compute_usage(
        db_session, project_env.project_id, currency="USD"
    )
    assert usd_usage.limit_minor == 0
    assert usd_usage.settled_minor == 0
    assert usd_usage.held_minor == 0
    assert usd_usage.pending_minor == 0
    assert usd_usage.available_minor == 0


# ---------------------------------------------------------------------------
# 迁移 20261220_05：结构签名、归属账本、降级/重升级与幂等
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
        "inference_policy_migration_fixture", MIGRATION_FILE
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
    db_path = tmp_path_factory.mktemp("dev12_head") / "head.db"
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
    assert module.revision == HEAD_REVISION
    assert module.down_revision == PREVIOUS_REVISION
    mapping = {
        ModelPolicyVersion: "model_policy_versions",
        InferenceAttempt: "inference_attempts",
        InferenceUsageEntry: "inference_usage_entries",
    }
    assert set(module.TABLE_NAMES) == set(mapping.values())
    for model, table_name in mapping.items():
        assert {column.name for column in model.__table__.columns} == set(
            module.EXPECTED_COLUMNS[table_name]
        )
    order = module.DOWNGRADE_TABLE_ORDER
    assert set(order) == set(module.TABLE_NAMES)
    assert order.index("inference_usage_entries") < order.index("inference_attempts")
    assert order.index("inference_attempts") < order.index("model_policy_versions")

    checks = {
        constraint.name
        for table in (
            ModelPolicyVersion.__table__,
            InferenceAttempt.__table__,
            InferenceUsageEntry.__table__,
        )
        for constraint in table.constraints
        if isinstance(constraint, CheckConstraint)
    }
    assert {
        "ck_model_policy_versions_limit_non_negative",
        "ck_inference_attempts_estimated_non_negative",
        "ck_inference_attempts_actual_non_negative",
        "ck_inference_usage_entries_kind_valid",
        "ck_inference_usage_entries_units_non_negative",
    } <= checks
    uniques = {
        constraint.name
        for table in (
            ModelPolicyVersion.__table__,
            InferenceAttempt.__table__,
            InferenceUsageEntry.__table__,
        )
        for constraint in table.constraints
        if isinstance(constraint, UniqueConstraint)
    }
    assert {
        "uq_model_policy_versions_project_version",
        "uq_inference_attempts_project_request_attempt",
        "uq_inference_usage_entries_attempt_kind",
        "uq_inference_usage_entries_project_receipt_kind",
    } <= uniques

    dialect = asyncpg.dialect()
    assert module._normalize_type(sa.Text(), dialect) == "TEXT"
    assert module._normalize_type(sa.JSON(), dialect) == "JSON"
    assert module._normalize_type(JSONB(), dialect) == "JSONB"


def test_fresh_head_accepts_baseline_prebuilt_tables(fresh_head_db: Path) -> None:
    module = _load_migration_module()
    assert _alembic_version(fresh_head_db) == HEAD_REVISION
    tables = _table_names(fresh_head_db)
    for table_name in module.TABLE_NAMES:
        assert table_name in tables
        assert _columns(fresh_head_db, table_name) == set(
            module.EXPECTED_COLUMNS[table_name]
        )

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


def test_downgrade_to_previous_cleans_ownership_and_reupgrade_creates_as_migration(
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
    assert baseline_objects_after[("table", "research_branches")] == "baseline"
    revision_04_rows = _ledger_rows(db_path, PREVIOUS_REVISION)
    assert revision_04_rows is not None
    revision_04_objects = {(row[1], row[2]): row[3] for row in revision_04_rows}
    assert revision_04_objects[("table", "budget_entries")] == "baseline"

    reupgrade = _run_alembic("upgrade", "head", db_path=db_path)
    assert reupgrade.returncode == 0, reupgrade.stderr or reupgrade.stdout
    assert _alembic_version(db_path) == HEAD_REVISION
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
        conn.execute(
            f"DELETE FROM {OWNERSHIP_TABLE} WHERE revision = ?", (HEAD_REVISION,)
        )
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
    assert _alembic_version(db_path) == HEAD_REVISION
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
            assert (
                baseline_objects[("column", f"{table_name}.{column_name}")]
                == "baseline"
            )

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
        conn.execute(
            f"DELETE FROM {OWNERSHIP_TABLE} WHERE revision = ?", (HEAD_REVISION,)
        )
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
            "ALTER TABLE inference_attempts "
            "ADD COLUMN sneaky VARCHAR(16) NOT NULL DEFAULT ''"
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
    assert "sneaky" in _columns(db_path, "inference_attempts")


def test_missing_tables_created_as_migration_after_clean_downgrade(
    fresh_head_db: Path, tmp_path: Path
) -> None:
    module = _load_migration_module()
    db_path = _copy_db(fresh_head_db, tmp_path, "clean-path.db")

    downgrade = _run_alembic("downgrade", PREVIOUS_REVISION, db_path=db_path)
    assert downgrade.returncode == 0, downgrade.stderr or downgrade.stdout
    for table_name in module.TABLE_NAMES:
        assert table_name not in _table_names(db_path)
    assert _ledger_rows(db_path, HEAD_REVISION) == []

    upgrade = _run_alembic("upgrade", "head", db_path=db_path)
    assert upgrade.returncode == 0, upgrade.stderr or upgrade.stdout
    assert _alembic_version(db_path) == HEAD_REVISION
    tables = _table_names(db_path)
    for table_name in module.TABLE_NAMES:
        assert table_name in tables
        assert _columns(db_path, table_name) == set(
            module.EXPECTED_COLUMNS[table_name]
        )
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
