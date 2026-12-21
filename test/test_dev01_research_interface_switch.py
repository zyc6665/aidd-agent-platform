"""DEV01 研究模式接口 + 独立开关测试。

覆盖：
- ``AIDD_RESEARCH_MODE_ENABLED`` 默认关闭；关闭时研究路由整组 404，快捷会话可用；
- 开关开启后创建 Campaign：201 信封、Campaign/CampaignRevision/研究线程落库；
- 研究线程不出现在快捷会话列表，且通过快捷会话详情接口访问返回 404；
- ``X-Idempotency-Key`` 必填（缺失 422）、同键同文重放 201、同键异文 409、跨用户隔离；
- 项目权限：非成员 404、只读成员可读 definitions 不可 create（403）；
- ``GET /projects/{p}/agent-definitions`` 契约形状、``q`` 过滤与 cursor 分页确定性。
"""

from __future__ import annotations

from types import SimpleNamespace

import httpx
import pytest
import pytest_asyncio
from fastapi import Header, HTTPException
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from app.agent.models import AgentSession
from app.auth.dependencies import get_current_user
from app.config import Settings, settings
from app.database.base import Base
from app.database.session import get_db
from app.main import app
from app.models.campaigns import Campaign, CampaignRevision
from app.models.idempotency import IdempotencyKey
from app.models.projects import Organization, Project, ProjectMember
from app.models.users import User, UserRole, UserStatus
from app.services.campaigns.creation import campaign_revision_digest

OWNER_TOKEN = "owner-token"
VIEWER_TOKEN = "viewer-token"
EDITOR_TOKEN = "editor-token"
OUTSIDER_TOKEN = "outsider-token"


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
        password_hash="hashed-password",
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
    db_session.add(project)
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
    return SimpleNamespace(project_id=str(project.id), users=users)


@pytest_asyncio.fixture
async def api_client(db_session: AsyncSession, users: dict[str, User]):
    async def override_get_db():
        yield db_session

    token_to_token = {
        OWNER_TOKEN: "owner",
        VIEWER_TOKEN: "viewer",
        EDITOR_TOKEN: "editor",
        OUTSIDER_TOKEN: "outsider",
    }

    async def override_get_current_user(
        authorization: str | None = Header(default=None),
    ) -> User:
        token = (authorization or "").removeprefix("Bearer ")
        key = token_to_token.get(token)
        if key is None:
            raise HTTPException(status_code=401, detail="未提供认证凭证")
        return users[key]

    app.dependency_overrides[get_db] = override_get_db
    app.dependency_overrides[get_current_user] = override_get_current_user
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(
        transport=transport,
        base_url="http://testserver",
    ) as client:
        yield client
    app.dependency_overrides.clear()


@pytest.fixture
def research_mode_enabled(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "AIDD_RESEARCH_MODE_ENABLED", True, raising=False)


@pytest.fixture
def research_mode_disabled(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "AIDD_RESEARCH_MODE_ENABLED", False, raising=False)
    monkeypatch.setattr(settings, "AIDD_ROLLOUT_USER_EMAILS", [], raising=False)
    monkeypatch.setattr(settings, "AIDD_ROLLOUT_USER_IDS", [], raising=False)


def _headers(token: str = OWNER_TOKEN, *, key: str | None = None) -> dict[str, str]:
    headers = {"Authorization": f"Bearer {token}"}
    if key is not None:
        headers["X-Idempotency-Key"] = key
    return headers


def _create_body(*, goal: str = "设计 RIPK1 抑制剂", snapshot_ref: str = "snap-1") -> dict:
    return {"goal": goal, "snapshot_ref": snapshot_ref}


async def _post_campaign(
    client: httpx.AsyncClient,
    project_id: str,
    *,
    token: str = OWNER_TOKEN,
    key: str | None = "idem-default",
    body: dict | None = None,
) -> httpx.Response:
    return await client.post(
        f"/api/v1/projects/{project_id}/campaigns",
        headers=_headers(token, key=key),
        json=body if body is not None else _create_body(),
    )


async def _count(db: AsyncSession, model) -> int:
    return int((await db.execute(select(func.count()).select_from(model))).scalar_one())


# ---------------------------------------------------------------------------
# 开关默认关闭
# ---------------------------------------------------------------------------


def test_research_mode_flag_defaults_off() -> None:
    """研究模式开关默认关闭，开发环境也不会被环境默认值打开。"""
    configured = Settings(ENVIRONMENT="development")
    assert configured.AIDD_RESEARCH_MODE_ENABLED is False
    assert configured.is_aidd_feature_enabled("AIDD_RESEARCH_MODE_ENABLED") is False
    flags = {item["key"]: item for item in configured.aidd_feature_flags()}
    assert flags["AIDD_RESEARCH_MODE_ENABLED"]["enabled"] is False
    assert flags["AIDD_RESEARCH_MODE_ENABLED"]["description"]


@pytest.mark.asyncio
async def test_disabled_research_mode_hides_campaign_routes_and_keeps_quick_sessions(
    api_client: httpx.AsyncClient,
    project_env: SimpleNamespace,
    research_mode_disabled: None,
) -> None:
    project_id = project_env.project_id

    create_response = await _post_campaign(api_client, project_id, key="disabled-key")
    assert create_response.status_code == 404

    definitions_response = await api_client.get(
        f"/api/v1/projects/{project_id}/agent-definitions",
        headers=_headers(OWNER_TOKEN),
    )
    assert definitions_response.status_code == 404

    # 关闭研究模式后，既有快捷会话入口完全可用。
    session_response = await api_client.post(
        "/api/v1/agent/sessions",
        headers=_headers(OWNER_TOKEN),
        json={"project_id": project_id, "title": "快捷会话"},
    )
    assert session_response.status_code == 200, session_response.text
    session_id = session_response.json()["data"]["id"]

    list_response = await api_client.get(
        f"/api/v1/agent/sessions?project_id={project_id}",
        headers=_headers(OWNER_TOKEN),
    )
    assert list_response.status_code == 200
    item_ids = {item["id"] for item in list_response.json()["data"]["items"]}
    assert session_id in item_ids


# ---------------------------------------------------------------------------
# 创建 Campaign 与研究线程隔离
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_create_campaign_persists_records_and_isolates_research_thread(
    api_client: httpx.AsyncClient,
    db_session: AsyncSession,
    project_env: SimpleNamespace,
    research_mode_enabled: None,
) -> None:
    project_id = project_env.project_id
    owner = project_env.users["owner"]
    goal = "设计 RIPK1 抑制剂"
    snapshot_ref = "snap-v1"

    response = await _post_campaign(
        api_client,
        project_id,
        key="create-1",
        body=_create_body(goal=goal, snapshot_ref=snapshot_ref),
    )
    assert response.status_code == 201, response.text
    payload = response.json()
    assert payload["code"] == 201
    data = payload["data"]
    assert set(data) == {"campaign_id", "thread_id", "revision"}
    assert data["revision"] == 1
    assert data["campaign_id"]
    assert data["thread_id"]
    campaign_id = data["campaign_id"]
    thread_id = data["thread_id"]

    campaign = (
        await db_session.execute(
            select(Campaign)
            .where(Campaign.id == campaign_id)
            .execution_options(populate_existing=True)
        )
    ).scalar_one()
    assert campaign.project_id == project_id
    assert campaign.owner_id == str(owner.id)
    assert campaign.current_revision == 1
    assert campaign.event_seq == 0
    assert campaign.status in {"draft", "active"}

    revision = (
        await db_session.execute(
            select(CampaignRevision).where(
                CampaignRevision.campaign_id == campaign_id,
                CampaignRevision.revision == 1,
            )
        )
    ).scalar_one()
    assert revision.goal == goal
    assert revision.snapshot_ref == snapshot_ref
    assert revision.actor_id == str(owner.id)
    assert revision.hard == {}
    assert revision.preferences == {}
    assert revision.digest == campaign_revision_digest(
        goal=goal, snapshot_ref=snapshot_ref
    )

    thread = (
        await db_session.execute(
            select(AgentSession)
            .where(AgentSession.id == thread_id)
            .execution_options(populate_existing=True)
        )
    ).scalar_one()
    assert thread.status == "research"
    assert thread.project_id == project_id
    assert thread.user_id == str(owner.id)
    assert thread.title == goal[:200]
    assert thread.state["research_mode"] is True
    assert thread.state["campaign_id"] == campaign_id
    assert thread.state["revision"] == 1
    assert thread.state["thread_role"] == "lead"

    # 研究线程不出现在快捷会话列表，也无法通过快捷会话接口读取。
    list_response = await api_client.get(
        f"/api/v1/agent/sessions?project_id={project_id}",
        headers=_headers(OWNER_TOKEN),
    )
    assert list_response.status_code == 200
    listed_ids = {item["id"] for item in list_response.json()["data"]["items"]}
    assert thread_id not in listed_ids

    detail_response = await api_client.get(
        f"/api/v1/agent/sessions/{thread_id}",
        headers=_headers(OWNER_TOKEN),
    )
    assert detail_response.status_code == 404

    patch_response = await api_client.patch(
        f"/api/v1/agent/sessions/{thread_id}",
        headers=_headers(OWNER_TOKEN),
        json={"title": "不应命中"},
    )
    assert patch_response.status_code == 404

    # 快捷会话创建/列表仍正常，且与 research 线程互不可见。
    quick_response = await api_client.post(
        "/api/v1/agent/sessions",
        headers=_headers(OWNER_TOKEN),
        json={"project_id": project_id, "title": "快捷会话"},
    )
    assert quick_response.status_code == 200, quick_response.text
    quick_id = quick_response.json()["data"]["id"]
    assert quick_id != thread_id

    after_list = await api_client.get(
        f"/api/v1/agent/sessions?project_id={project_id}",
        headers=_headers(OWNER_TOKEN),
    )
    after_ids = {item["id"] for item in after_list.json()["data"]["items"]}
    assert quick_id in after_ids
    assert thread_id not in after_ids

    quick_detail = await api_client.get(
        f"/api/v1/agent/sessions/{quick_id}",
        headers=_headers(OWNER_TOKEN),
    )
    assert quick_detail.status_code == 200


@pytest.mark.asyncio
async def test_create_campaign_truncates_long_goal_title(
    api_client: httpx.AsyncClient,
    db_session: AsyncSession,
    project_env: SimpleNamespace,
    research_mode_enabled: None,
) -> None:
    long_goal = "G" * 260
    response = await _post_campaign(
        api_client,
        project_env.project_id,
        key="long-goal",
        body=_create_body(goal=long_goal),
    )
    assert response.status_code == 201, response.text
    thread_id = response.json()["data"]["thread_id"]
    thread = (
        await db_session.execute(
            select(AgentSession)
            .where(AgentSession.id == thread_id)
            .execution_options(populate_existing=True)
        )
    ).scalar_one()
    assert len(thread.title) == 200
    assert thread.title == long_goal[:200]


# ---------------------------------------------------------------------------
# 幂等与请求校验
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_create_campaign_requires_idempotency_key(
    api_client: httpx.AsyncClient,
    project_env: SimpleNamespace,
    research_mode_enabled: None,
) -> None:
    response = await _post_campaign(
        api_client,
        project_env.project_id,
        key=None,
        body=_create_body(),
    )
    assert response.status_code == 422


@pytest.mark.asyncio
async def test_create_campaign_rejects_unknown_body_fields(
    api_client: httpx.AsyncClient,
    project_env: SimpleNamespace,
    research_mode_enabled: None,
) -> None:
    body = {**_create_body(), "extra": "not-allowed"}
    response = await _post_campaign(
        api_client,
        project_env.project_id,
        key="extra-body",
        body=body,
    )
    assert response.status_code == 422


@pytest.mark.asyncio
async def test_idempotency_replay_conflict_and_user_isolation(
    api_client: httpx.AsyncClient,
    db_session: AsyncSession,
    project_env: SimpleNamespace,
    research_mode_enabled: None,
) -> None:
    project_id = project_env.project_id
    body = _create_body(goal="幂等目标", snapshot_ref="snap-idem")

    first = await _post_campaign(api_client, project_id, key="idem-shared", body=body)
    assert first.status_code == 201, first.text
    first_data = first.json()["data"]

    replay = await _post_campaign(api_client, project_id, key="idem-shared", body=body)
    assert replay.status_code == 201, replay.text
    assert replay.json()["data"] == first_data
    assert await _count(db_session, Campaign) == 1
    assert await _count(db_session, CampaignRevision) == 1
    assert await _count(db_session, AgentSession) == 1

    conflict = await _post_campaign(
        api_client,
        project_id,
        key="idem-shared",
        body=_create_body(goal="不同的目标", snapshot_ref="snap-idem"),
    )
    assert conflict.status_code == 409, conflict.text
    assert conflict.json()["code"] == 40905
    assert first_data["campaign_id"] not in conflict.text
    assert await _count(db_session, Campaign) == 1

    # 不同用户使用同一个幂等键互不干扰（scope 带 user_id）。
    other_user = await _post_campaign(
        api_client,
        project_id,
        token=EDITOR_TOKEN,
        key="idem-shared",
        body=body,
    )
    assert other_user.status_code == 201, other_user.text
    other_data = other_user.json()["data"]
    assert other_data["campaign_id"] != first_data["campaign_id"]
    assert other_data["thread_id"] != first_data["thread_id"]
    assert await _count(db_session, Campaign) == 2
    assert await _count(db_session, CampaignRevision) == 2
    assert await _count(db_session, AgentSession) == 2


# ---------------------------------------------------------------------------
# 权限
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_create_campaign_service_failure_rolls_back_and_allows_retry(
    api_client: httpx.AsyncClient,
    db_session: AsyncSession,
    project_env: SimpleNamespace,
    research_mode_enabled: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """写入过程失败：业务三件套不落库，幂等键被释放，同键可重试成功。"""
    project_id = project_env.project_id
    key = "retry-after-service-failure"

    def _explode(*args, **kwargs):
        raise RuntimeError("injected failure while creating research thread")

    failing_transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(
        transport=failing_transport, base_url="http://testserver"
    ) as failing_client:
        with monkeypatch.context() as patch:
            # 在 Campaign 已 flush、Revision 已 add 之后失败，验证部分写入会被回滚。
            patch.setattr("app.services.campaigns.creation.AgentSession", _explode)
            failed = await _post_campaign(failing_client, project_id, key=key)

    assert failed.status_code == 500, failed.text
    assert await _count(db_session, Campaign) == 0
    assert await _count(db_session, CampaignRevision) == 0
    assert await _count(db_session, AgentSession) == 0
    remaining_keys = (
        await db_session.execute(
            select(IdempotencyKey).where(IdempotencyKey.key == key)
        )
    ).scalars().all()
    assert remaining_keys == []

    # 失败路径的 rollback 会让共享测试会话里的对象过期，异步环境需显式刷新，
    # 避免后续请求访问 current_user.id 时触发同步懒加载。
    await db_session.refresh(project_env.users["owner"])
    retried = await _post_campaign(api_client, project_id, key=key)
    assert retried.status_code == 201, retried.text
    assert await _count(db_session, Campaign) == 1
    assert await _count(db_session, CampaignRevision) == 1
    assert await _count(db_session, AgentSession) == 1

    replay = await _post_campaign(api_client, project_id, key=key)
    assert replay.status_code == 201, replay.text
    assert replay.json()["data"] == retried.json()["data"]
    assert await _count(db_session, Campaign) == 1


@pytest.mark.asyncio
async def test_create_campaign_complete_request_failure_is_atomic_and_retryable(
    api_client: httpx.AsyncClient,
    db_session: AsyncSession,
    project_env: SimpleNamespace,
    research_mode_enabled: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """幂等快照提交失败：业务写入随同回滚、不留半成品，键释放后可重试。"""
    project_id = project_env.project_id
    key = "retry-after-complete-failure"

    async def _explode_complete(*args, **kwargs):
        raise RuntimeError("injected idempotency snapshot failure")

    failing_transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(
        transport=failing_transport, base_url="http://testserver"
    ) as failing_client:
        with monkeypatch.context() as patch:
            patch.setattr(
                "app.middleware.idempotency.complete_request", _explode_complete
            )
            failed = await _post_campaign(failing_client, project_id, key=key)

    assert failed.status_code == 500, failed.text
    assert await _count(db_session, Campaign) == 0
    assert await _count(db_session, CampaignRevision) == 0
    assert await _count(db_session, AgentSession) == 0
    remaining_keys = (
        await db_session.execute(
            select(IdempotencyKey).where(IdempotencyKey.key == key)
        )
    ).scalars().all()
    assert remaining_keys == []

    await db_session.refresh(project_env.users["owner"])
    retried = await _post_campaign(api_client, project_id, key=key)
    assert retried.status_code == 201, retried.text
    assert await _count(db_session, Campaign) == 1
    assert await _count(db_session, CampaignRevision) == 1
    assert await _count(db_session, AgentSession) == 1
    completed = (
        await db_session.execute(
            select(IdempotencyKey)
            .where(IdempotencyKey.key == key)
            .execution_options(populate_existing=True)
        )
    ).scalar_one()
    assert completed.state == "COMPLETED"


@pytest.mark.asyncio
async def test_non_member_cannot_access_campaign_resources(
    api_client: httpx.AsyncClient,
    project_env: SimpleNamespace,
    research_mode_enabled: None,
) -> None:
    project_id = project_env.project_id

    create_response = await _post_campaign(
        api_client, project_id, token=OUTSIDER_TOKEN, key="outsider-create"
    )
    assert create_response.status_code in {403, 404}

    definitions_response = await api_client.get(
        f"/api/v1/projects/{project_id}/agent-definitions",
        headers=_headers(OUTSIDER_TOKEN),
    )
    assert definitions_response.status_code in {403, 404}


@pytest.mark.asyncio
async def test_viewer_can_read_definitions_but_cannot_create(
    api_client: httpx.AsyncClient,
    project_env: SimpleNamespace,
    research_mode_enabled: None,
) -> None:
    project_id = project_env.project_id

    definitions_response = await api_client.get(
        f"/api/v1/projects/{project_id}/agent-definitions",
        headers=_headers(VIEWER_TOKEN),
    )
    assert definitions_response.status_code == 200, definitions_response.text
    assert definitions_response.json()["data"]["items"]

    create_response = await _post_campaign(
        api_client, project_id, token=VIEWER_TOKEN, key="viewer-create"
    )
    assert create_response.status_code == 403


# ---------------------------------------------------------------------------
# 专家目录
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_agent_definitions_shape_filter_and_cursor(
    api_client: httpx.AsyncClient,
    project_env: SimpleNamespace,
    research_mode_enabled: None,
) -> None:
    project_id = project_env.project_id
    url = f"/api/v1/projects/{project_id}/agent-definitions"

    response = await api_client.get(url, headers=_headers(VIEWER_TOKEN))
    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert set(data) == {"items"}
    items = data["items"]
    assert items, "Phase A 至少应返回 lead 与 reviewer"
    for item in items:
        assert set(item) == {"definition_ref", "name", "base_role"}
        assert item["definition_ref"] == f"{item['base_role']}@v1"
        assert item["name"]
    by_role = {item["base_role"]: item for item in items}
    assert {"lead", "reviewer"} <= set(by_role)
    assert by_role["lead"]["name"] == "主智能体"
    assert by_role["reviewer"]["name"] == "复核专家"
    # 顺序确定：按 base_role 升序。
    assert [item["base_role"] for item in items] == sorted(by_role)

    # q 过滤：大小写不敏感，匹配 name / definition_ref / base_role。
    by_name = await api_client.get(
        f"{url}?q=复核", headers=_headers(OWNER_TOKEN)
    )
    assert by_name.status_code == 200
    assert [i["base_role"] for i in by_name.json()["data"]["items"]] == ["reviewer"]

    by_ref = await api_client.get(
        f"{url}?q=LEAD@", headers=_headers(OWNER_TOKEN)
    )
    assert by_ref.status_code == 200
    assert [i["base_role"] for i in by_ref.json()["data"]["items"]] == ["lead"]

    by_role_query = await api_client.get(
        f"{url}?q=Reviewer", headers=_headers(OWNER_TOKEN)
    )
    assert by_role_query.status_code == 200
    assert [i["base_role"] for i in by_role_query.json()["data"]["items"]] == [
        "reviewer"
    ]

    no_match = await api_client.get(
        f"{url}?q=no-such-role", headers=_headers(OWNER_TOKEN)
    )
    assert no_match.status_code == 200
    assert no_match.json()["data"]["items"] == []

    # cursor 为 offset 游标，分页结果确定。
    first_item = await api_client.get(
        f"{url}?cursor=1", headers=_headers(OWNER_TOKEN)
    )
    assert first_item.status_code == 200
    assert first_item.json()["data"]["items"] == items[1:]

    beyond = await api_client.get(
        f"{url}?cursor={len(items)}", headers=_headers(OWNER_TOKEN)
    )
    assert beyond.status_code == 200
    assert beyond.json()["data"]["items"] == []

    invalid_cursor = await api_client.get(
        f"{url}?cursor=not-a-number", headers=_headers(OWNER_TOKEN)
    )
    assert invalid_cursor.status_code == 200
    assert invalid_cursor.json()["data"]["items"] == items

    repeated = await api_client.get(
        f"{url}?cursor=1", headers=_headers(OWNER_TOKEN)
    )
    assert repeated.json()["data"]["items"] == first_item.json()["data"]["items"]
