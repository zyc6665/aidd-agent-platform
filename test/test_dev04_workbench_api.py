"""DEV04 研究模式工作台读取接口测试。

覆盖：
- ``GET /projects/{p}/campaigns``：契约字段严格一致、项目隔离、``updated_at desc,
  id desc`` 稳定排序、cursor/limit 分页、非法游标/条数 422、权限（只读成员可读，
  非成员 403）、研究模式关闭时整组 404；
- ``GET /campaigns/{c}/members``：从研究线程只读投影（含 DEV01 创建的 lead 主线程）、
  额外字段映射、去重排序、不返回其他 Campaign/项目线程与快捷会话、空名单、
  不存在 404、权限边界。
"""

from __future__ import annotations

from datetime import datetime
from types import SimpleNamespace

import httpx
import pytest
import pytest_asyncio
from fastapi import Header, HTTPException
from sqlalchemy import event, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from app.agent.models import AgentSession
from app.auth.dependencies import get_current_user
from app.auth.jwt_handler import create_access_token
from app.database.base import Base
from app.database.session import get_db
from app.main import app
from app.models.campaigns import Campaign
from app.models.projects import Organization, Project, ProjectMember
from app.models.users import User, UserRole, UserStatus
from app.services.campaigns.workspace import (
    DEFAULT_CAMPAIGN_LIMIT,
    MAX_CURSOR_OFFSET,
    parse_cursor_offset,
    parse_limit,
    project_campaign_members,
)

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


async def _seed_project(
    db: AsyncSession, users: dict[str, User], *, name: str, slug: str
) -> Project:
    organization = Organization(name=f"{name} Org", slug=f"{slug}-org")
    db.add(organization)
    await db.flush()
    project = Project(
        organization_id=str(organization.id),
        created_by=str(users["owner"].id),
        name=name,
        goal=f"{name} goal",
    )
    db.add(project)
    await db.flush()
    db.add_all(
        [
            ProjectMember(
                project_id=str(project.id), user_id=str(users["owner"].id), role="owner"
            ),
            ProjectMember(
                project_id=str(project.id), user_id=str(users["viewer"].id), role="viewer"
            ),
            ProjectMember(
                project_id=str(project.id), user_id=str(users["editor"].id), role="editor"
            ),
        ]
    )
    await db.commit()
    return project


@pytest_asyncio.fixture
async def project_env(db_session: AsyncSession, users: dict[str, User]) -> SimpleNamespace:
    project = await _seed_project(db_session, users, name="RIPK1 研究项目", slug="research")
    other = await _seed_project(db_session, users, name="其他项目", slug="other")
    return SimpleNamespace(
        project_id=str(project.id),
        other_project_id=str(other.id),
        users=users,
    )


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
        transport=transport, base_url="http://testserver"
    ) as client:
        yield client
    app.dependency_overrides.clear()


@pytest_asyncio.fixture
async def real_auth_client(db_session: AsyncSession):
    """真实认证路径：只替换 get_db，不覆盖 get_current_user（JWT + 用户表查询）。"""
    async def override_get_db():
        yield db_session

    app.dependency_overrides[get_db] = override_get_db
    app.dependency_overrides.pop(get_current_user, None)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(
        transport=transport, base_url="http://testserver"
    ) as client:
        yield client
    app.dependency_overrides.pop(get_db, None)
    app.dependency_overrides.pop(get_current_user, None)


@pytest.fixture
def sql_statements(db_session: AsyncSession):
    """记录测试引擎实际执行的每条 SQL，验证非法分页零 DB 访问。"""
    statements: list[str] = []
    sync_engine = db_session.bind.sync_engine

    def _before_cursor_execute(
        conn, cursor, statement, parameters, context, executemany
    ):
        statements.append(statement)

    event.listen(sync_engine, "before_cursor_execute", _before_cursor_execute)
    try:
        yield statements
    finally:
        event.remove(sync_engine, "before_cursor_execute", _before_cursor_execute)


@pytest.fixture
def research_mode_enabled(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings_flag(), "AIDD_RESEARCH_MODE_ENABLED", True, raising=False)


@pytest.fixture
def research_mode_disabled(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings_flag(), "AIDD_RESEARCH_MODE_ENABLED", False, raising=False)
    monkeypatch.setattr(settings_flag(), "AIDD_ROLLOUT_USER_EMAILS", [], raising=False)
    monkeypatch.setattr(settings_flag(), "AIDD_ROLLOUT_USER_IDS", [], raising=False)


def settings_flag():
    from app.config import settings

    return settings


def _headers(token: str = OWNER_TOKEN, *, key: str | None = None) -> dict[str, str]:
    headers = {"Authorization": f"Bearer {token}"}
    if key is not None:
        headers["X-Idempotency-Key"] = key
    return headers


def _real_access_token(user: User) -> str:
    """为真实 get_current_user 路径签发合法的 access token。"""
    return create_access_token(
        str(user.id),
        email=user.email,
        role=user.role,
        username=user.username,
    )


async def _create_campaign(
    client: httpx.AsyncClient,
    project_id: str,
    *,
    key: str,
    token: str = OWNER_TOKEN,
    goal: str = "设计 RIPK1 抑制剂",
    snapshot_ref: str = "snap-1",
) -> dict[str, str]:
    response = await client.post(
        f"/api/v1/projects/{project_id}/campaigns",
        headers=_headers(token, key=key),
        json={"goal": goal, "snapshot_ref": snapshot_ref},
    )
    assert response.status_code == 201, response.text
    return response.json()["data"]


async def _add_research_thread(
    db: AsyncSession,
    *,
    project_id: str,
    user_id: str,
    state: dict,
    title: str = "研究线程",
) -> AgentSession:
    session = AgentSession(
        project_id=project_id,
        user_id=user_id,
        title=title,
        status="research",
        state=state,
    )
    db.add(session)
    await db.commit()
    await db.refresh(session)
    return session


# ---------------------------------------------------------------------------
# 纯函数：游标 / 条数校验
# ---------------------------------------------------------------------------


def test_pagination_parsers() -> None:
    assert parse_cursor_offset(None) == 0
    assert parse_cursor_offset("12") == 12
    assert parse_cursor_offset(str(MAX_CURSOR_OFFSET)) == MAX_CURSOR_OFFSET
    assert parse_limit(None) == DEFAULT_CAMPAIGN_LIMIT == 20
    assert parse_limit("1") == 1
    assert parse_limit("100") == 100

    # 非 ASCII 数字（² 会被 str.isdigit() 误判为 True，却无法 int()）、
    # 超长数字与超出 INTEGER 范围的 cursor 都必须统一映射 422。
    for bad_cursor in (
        "abc",
        "-1",
        "1.5",
        "",
        "²",
        "١٢",
        "１２",
        str(MAX_CURSOR_OFFSET + 1),
        "9" * 11,
        "9" * 5000,
    ):
        with pytest.raises(HTTPException) as exc:
            parse_cursor_offset(bad_cursor)
        assert exc.value.status_code == 422, bad_cursor

    for bad_limit in (
        "abc",
        "0",
        "-1",
        "101",
        "1.5",
        "",
        "²",
        "１２",
        "9" * 11,
        "9" * 5000,
    ):
        with pytest.raises(HTTPException) as exc:
            parse_limit(bad_limit)
        assert exc.value.status_code == 422, bad_limit


def test_pagination_whitespace_trim_and_raw_length_limit() -> None:
    # 少量前后空白仍按去空白后的数字解析。
    assert parse_cursor_offset(" 12 ") == 12
    assert parse_cursor_offset("  0") == 0
    assert parse_cursor_offset("7\t") == 7
    assert parse_limit(" 5 ") == 5
    assert parse_limit(" 100 ") == 100
    assert parse_cursor_offset(f" {MAX_CURSOR_OFFSET} ") == MAX_CURSOR_OFFSET

    # 超长空白必须在 strip 之前按原始长度拦截，不能绕过后返回 200。
    for long_raw in (
        " " * 5000 + "1",
        "1" + " " * 5000,
        " " * 5000,
        " " * 4 + "9" * 10 + " " * 4,
    ):
        for parser in (parse_cursor_offset, parse_limit):
            with pytest.raises(HTTPException) as exc:
                parser(long_raw)
            assert exc.value.status_code == 422, (parser.__name__, len(long_raw))


# ---------------------------------------------------------------------------
# GET /projects/{p}/campaigns
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_list_campaigns_returns_strict_fields_order_and_project_isolation(
    api_client: httpx.AsyncClient,
    db_session: AsyncSession,
    project_env: SimpleNamespace,
    research_mode_enabled: None,
) -> None:
    project_id = project_env.project_id
    first = await _create_campaign(api_client, project_id, key="c-1", goal="目标一")
    second = await _create_campaign(api_client, project_id, key="c-2", goal="目标二")
    third = await _create_campaign(api_client, project_id, key="c-3", goal="目标三")
    other_project_campaign = await _create_campaign(
        api_client, project_env.other_project_id, key="c-other", goal="别的项目"
    )

    # 显式设置 updated_at：second 最新，first/third 同时间时按 id desc 兜底。
    await db_session.execute(
        update(Campaign)
        .where(Campaign.id == first["campaign_id"])
        .values(updated_at=datetime(2026, 1, 1, 8, 0, 0))
    )
    await db_session.execute(
        update(Campaign)
        .where(Campaign.id == third["campaign_id"])
        .values(updated_at=datetime(2026, 1, 1, 8, 0, 0))
    )
    await db_session.execute(
        update(Campaign)
        .where(Campaign.id == second["campaign_id"])
        .values(updated_at=datetime(2026, 1, 2, 8, 0, 0))
    )
    await db_session.commit()

    response = await api_client.get(
        f"/api/v1/projects/{project_id}/campaigns", headers=_headers(VIEWER_TOKEN)
    )
    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["code"] == 200
    data = payload["data"]
    assert set(data) == {"items"}

    expected_order = [second["campaign_id"]] + sorted(
        [first["campaign_id"], third["campaign_id"]], reverse=True
    )
    assert [item["campaign_id"] for item in data["items"]] == expected_order
    assert other_project_campaign["campaign_id"] not in {
        item["campaign_id"] for item in data["items"]
    }
    for item in data["items"]:
        assert set(item) == {"campaign_id", "revision", "status"}
        assert item["revision"] == 1
        assert item["status"] == "draft"


@pytest.mark.asyncio
async def test_list_campaigns_cursor_limit_validation_and_permissions(
    api_client: httpx.AsyncClient,
    project_env: SimpleNamespace,
    research_mode_enabled: None,
) -> None:
    project_id = project_env.project_id
    created = [
        await _create_campaign(api_client, project_id, key=f"page-{index}")
        for index in range(3)
    ]
    expected_ids = [item["campaign_id"] for item in created]
    url = f"/api/v1/projects/{project_id}/campaigns"

    page_one = await api_client.get(
        f"{url}?cursor=0&limit=2", headers=_headers(OWNER_TOKEN)
    )
    assert page_one.status_code == 200, page_one.text
    first_page_ids = [item["campaign_id"] for item in page_one.json()["data"]["items"]]
    assert len(first_page_ids) == 2
    page_two = await api_client.get(
        f"{url}?cursor=2&limit=2", headers=_headers(OWNER_TOKEN)
    )
    assert page_two.status_code == 200, page_two.text
    second_page_ids = [item["campaign_id"] for item in page_two.json()["data"]["items"]]
    assert len(second_page_ids) == 1
    assert set(first_page_ids + second_page_ids) == set(expected_ids)

    beyond = await api_client.get(f"{url}?cursor=99", headers=_headers(OWNER_TOKEN))
    assert beyond.status_code == 200
    assert beyond.json()["data"]["items"] == []

    for bad_query in (
        "cursor=abc",
        "cursor=-1",
        "limit=abc",
        "limit=0",
        "limit=101",
    ):
        invalid = await api_client.get(
            f"{url}?{bad_query}", headers=_headers(OWNER_TOKEN)
        )
        assert invalid.status_code == 422, (bad_query, invalid.text)

    outsider = await api_client.get(url, headers=_headers(OUTSIDER_TOKEN))
    assert outsider.status_code in {403, 404}
    unauthenticated = await api_client.get(url)
    assert unauthenticated.status_code == 401


@pytest.mark.asyncio
async def test_list_campaigns_rejects_non_ascii_and_out_of_range_pagination(
    api_client: httpx.AsyncClient,
    project_env: SimpleNamespace,
    research_mode_enabled: None,
) -> None:
    """ASGI 内存回归：非法分页参数必须 422，不能因转换/SQL 越界变成 500。"""
    project_id = project_env.project_id
    url = f"/api/v1/projects/{project_id}/campaigns"

    # 边界合法值仍可正常分页。
    boundary = await api_client.get(
        url,
        params={"cursor": str(MAX_CURSOR_OFFSET), "limit": "100"},
        headers=_headers(OWNER_TOKEN),
    )
    assert boundary.status_code == 200, boundary.text

    bad_params_cases = (
        {"cursor": "²"},
        {"cursor": "１"},
        {"cursor": str(MAX_CURSOR_OFFSET + 1)},
        {"cursor": "1" + "0" * 30},
        {"cursor": "9" * 5000},
        {"cursor": " " * 5000 + "1"},
        {"cursor": "1" + " " * 5000},
        {"limit": "²"},
        {"limit": "9" * 5000},
        {"limit": " " * 5000 + "1"},
    )
    for params in bad_params_cases:
        invalid = await api_client.get(
            url, params=params, headers=_headers(OWNER_TOKEN)
        )
        assert invalid.status_code == 422, (params.keys(), invalid.text)

    # 少量前后空白仍按去空白后的数字正常分页。
    padded = await api_client.get(
        url, params={"cursor": " 0 ", "limit": " 1 "}, headers=_headers(OWNER_TOKEN)
    )
    assert padded.status_code == 200, padded.text


@pytest.mark.asyncio
async def test_list_campaigns_validates_pagination_before_any_db_query(
    api_client: httpx.AsyncClient,
    project_env: SimpleNamespace,
    research_mode_enabled: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """非法分页参数必须在权限/查询 SQL 之前被拦截（不触发任何 DB 访问）。"""
    from app.api.v1 import campaigns as campaigns_module
    from app.services.campaigns import workspace as workspace_module

    calls: list[str] = []

    async def tracking_project_role(*args, **kwargs):
        calls.append("require_project_role")
        return "owner"

    async def tracking_list(*args, **kwargs):
        calls.append("list_project_campaigns")
        return {"items": []}

    monkeypatch.setattr(
        campaigns_module, "require_project_role", tracking_project_role
    )
    monkeypatch.setattr(workspace_module, "list_project_campaigns", tracking_list)

    url = f"/api/v1/projects/{project_env.project_id}/campaigns"
    for params in (
        {"cursor": "abc"},
        {"cursor": " " * 5000 + "1"},
        {"cursor": str(MAX_CURSOR_OFFSET + 1)},
        {"limit": "0"},
        {"limit": "101"},
        {"limit": " " * 5000 + "1"},
    ):
        response = await api_client.get(
            url, params=params, headers=_headers(OWNER_TOKEN)
        )
        assert response.status_code == 422, (params.keys(), response.text)
    assert calls == []

    # 合法请求才会进入权限校验与查询（证明上面的计数器确实生效）。
    ok = await api_client.get(
        url, params={"cursor": "0", "limit": "1"}, headers=_headers(OWNER_TOKEN)
    )
    assert ok.status_code == 200, ok.text
    assert calls == ["require_project_role", "list_project_campaigns"]


@pytest.mark.asyncio
async def test_list_campaigns_invalid_pagination_returns_422_with_zero_sql_on_real_auth(
    real_auth_client: httpx.AsyncClient,
    db_session: AsyncSession,
    project_env: SimpleNamespace,
    research_mode_enabled: None,
    sql_statements: list[str],
) -> None:
    """真实 JWT 认证路径：非法分页必须在 get_current_user/任何 SQL 之前返回 422。"""
    project_id = project_env.project_id
    owner = project_env.users["owner"]
    outsider = project_env.users["outsider"]
    db_session.add(
        Campaign(
            project_id=project_id,
            owner_id=str(owner.id),
            status="draft",
            current_revision=1,
            event_seq=0,
        )
    )
    await db_session.commit()

    url = f"/api/v1/projects/{project_id}/campaigns"
    owner_headers = _headers(_real_access_token(owner))

    bad_param_cases = (
        {"cursor": "abc"},
        {"cursor": "-1"},
        {"cursor": "²"},
        {"cursor": "１"},
        {"cursor": str(MAX_CURSOR_OFFSET + 1)},
        {"cursor": "1" + "0" * 30},
        {"cursor": "9" * 5000},
        {"cursor": " " * 5000 + "1"},
        {"cursor": "1" + " " * 5000},
        {"limit": "abc"},
        {"limit": "0"},
        {"limit": "101"},
        {"limit": "²"},
        {"limit": "9" * 5000},
        {"limit": " " * 5000 + "1"},
    )
    for params in bad_param_cases:
        sql_statements.clear()
        response = await real_auth_client.get(
            url, params=params, headers=owner_headers
        )
        assert response.status_code == 422, (params, response.text)
        assert sql_statements == [], (params, sql_statements)

    # 合法分页参数走真实认证与分页查询，返回 200 且确实执行了 users 等 SQL。
    sql_statements.clear()
    ok = await real_auth_client.get(
        url, params={"cursor": "0", "limit": "1"}, headers=owner_headers
    )
    assert ok.status_code == 200, ok.text
    assert len(ok.json()["data"]["items"]) == 1
    assert sql_statements, "valid request must execute real auth/query SQL"
    assert any("users" in statement.lower() for statement in sql_statements)

    # 未认证/无权限在合法分页参数下的行为不回退。
    sql_statements.clear()
    unauthenticated = await real_auth_client.get(
        url, params={"cursor": "0", "limit": "1"}
    )
    assert unauthenticated.status_code == 401
    assert sql_statements == []

    sql_statements.clear()
    forbidden = await real_auth_client.get(
        url,
        params={"cursor": "0", "limit": "1"},
        headers=_headers(_real_access_token(outsider)),
    )
    assert forbidden.status_code in {403, 404}

    # 校验先于认证/权限：未认证携带非法分页也先 422，且不产生任何 SQL。
    sql_statements.clear()
    unauthenticated_bad = await real_auth_client.get(
        url, params={"cursor": "²"}
    )
    assert unauthenticated_bad.status_code == 422
    assert sql_statements == []


@pytest.mark.asyncio
async def test_list_campaigns_hidden_when_research_mode_disabled(
    api_client: httpx.AsyncClient,
    project_env: SimpleNamespace,
    research_mode_disabled: None,
) -> None:
    response = await api_client.get(
        f"/api/v1/projects/{project_env.project_id}/campaigns",
        headers=_headers(OWNER_TOKEN),
    )
    assert response.status_code == 404


# ---------------------------------------------------------------------------
# GET /campaigns/{c}/members
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_members_projects_lead_thread_and_isolates_other_campaigns(
    api_client: httpx.AsyncClient,
    db_session: AsyncSession,
    project_env: SimpleNamespace,
    research_mode_enabled: None,
) -> None:
    project_id = project_env.project_id
    owner_id = str(project_env.users["owner"].id)
    owner = await _create_campaign(api_client, project_id, key="members-1")
    other = await _create_campaign(api_client, project_id, key="members-2")
    other_project = await _create_campaign(
        api_client, project_env.other_project_id, key="members-other-project"
    )

    # DEV01 创建的 lead 主线程自动出现在成员名单。
    only_lead = await api_client.get(
        f"/api/v1/campaigns/{owner['campaign_id']}/members",
        headers=_headers(VIEWER_TOKEN),
    )
    assert only_lead.status_code == 200, only_lead.text
    data = only_lead.json()["data"]
    assert set(data) == {"roster_version", "items"}
    assert data["roster_version"] == 0
    assert data["items"] == [
        {
            "instance_id": "lead",
            "thread_id": owner["thread_id"],
            "mode": "lead",
            "member_epoch": 0,
            "status": "active",
        }
    ]

    # 额外研究线程：显式字段映射 / 回退默认值 / 空 state 字段。
    explicit = await _add_research_thread(
        db_session,
        project_id=project_id,
        user_id=owner_id,
        state={
            "campaign_id": owner["campaign_id"],
            "instance_id": "reviewer-1",
            "mode": "review",
            "member_epoch": 3,
            "member_status": "queued",
        },
    )
    fallback = await _add_research_thread(
        db_session,
        project_id=project_id,
        user_id=owner_id,
        state={
            "campaign_id": owner["campaign_id"],
            "thread_role": "member",
        },
    )
    # 其他 Campaign、其他项目、快捷会话线程都不得出现在名单里。
    await _add_research_thread(
        db_session,
        project_id=project_id,
        user_id=owner_id,
        state={"campaign_id": other["campaign_id"], "instance_id": "other-campaign"},
    )
    await _add_research_thread(
        db_session,
        project_id=project_env.other_project_id,
        user_id=owner_id,
        state={"campaign_id": owner["campaign_id"], "instance_id": "cross-project"},
    )
    await _add_research_thread(
        db_session,
        project_id=project_env.other_project_id,
        user_id=owner_id,
        state={"campaign_id": other_project["campaign_id"], "instance_id": "x"},
    )
    quick_session = AgentSession(
        project_id=project_id,
        user_id=owner_id,
        title="快捷会话",
        status="active",
        state={"campaign_id": owner["campaign_id"], "thread_role": "lead"},
    )
    db_session.add(quick_session)
    await db_session.commit()

    response = await api_client.get(
        f"/api/v1/campaigns/{owner['campaign_id']}/members",
        headers=_headers(OWNER_TOKEN),
    )
    assert response.status_code == 200, response.text
    members = response.json()["data"]["items"]
    assert [item["instance_id"] for item in members] == [
        "lead",
        "member",
        "reviewer-1",
    ]
    by_instance = {item["instance_id"]: item for item in members}
    assert by_instance["lead"] == {
        "instance_id": "lead",
        "thread_id": owner["thread_id"],
        "mode": "lead",
        "member_epoch": 0,
        "status": "active",
    }
    assert by_instance["reviewer-1"] == {
        "instance_id": "reviewer-1",
        "thread_id": str(explicit.id),
        "mode": "review",
        "member_epoch": 3,
        "status": "queued",
    }
    assert by_instance["member"] == {
        "instance_id": "member",
        "thread_id": str(fallback.id),
        "mode": "member",
        "member_epoch": 0,
        "status": "active",
    }
    for item in members:
        assert set(item) == {
            "instance_id",
            "thread_id",
            "mode",
            "member_epoch",
            "status",
        }
        assert item["thread_id"] != str(quick_session.id)

    # 另一个 Campaign 只有自己的 lead 线程，不混入 owner 的线程。
    other_response = await api_client.get(
        f"/api/v1/campaigns/{other['campaign_id']}/members",
        headers=_headers(OWNER_TOKEN),
    )
    assert other_response.status_code == 200, other_response.text
    other_items = other_response.json()["data"]["items"]
    assert [item["instance_id"] for item in other_items] == ["lead", "other-campaign"]
    other_by_instance = {item["instance_id"]: item for item in other_items}
    assert other_by_instance["lead"]["thread_id"] == other["thread_id"]
    assert owner["thread_id"] not in {item["thread_id"] for item in other_items}


@pytest.mark.asyncio
async def test_members_empty_404_and_permissions(
    api_client: httpx.AsyncClient,
    db_session: AsyncSession,
    project_env: SimpleNamespace,
    research_mode_enabled: None,
) -> None:
    project_id = project_env.project_id
    owner_id = str(project_env.users["owner"].id)

    # 直接构造没有研究线程的 Campaign：成员名单为空，roster_version 仍为 0。
    bare = Campaign(
        project_id=project_id,
        owner_id=owner_id,
        status="draft",
        current_revision=1,
        event_seq=0,
    )
    db_session.add(bare)
    await db_session.commit()
    await db_session.refresh(bare)

    empty = await api_client.get(
        f"/api/v1/campaigns/{bare.id}/members", headers=_headers(VIEWER_TOKEN)
    )
    assert empty.status_code == 200, empty.text
    assert empty.json()["data"] == {"roster_version": 0, "items": []}

    missing = await api_client.get(
        "/api/v1/campaigns/no-such-campaign/members", headers=_headers(OWNER_TOKEN)
    )
    assert missing.status_code == 404

    outsider = await api_client.get(
        f"/api/v1/campaigns/{bare.id}/members", headers=_headers(OUTSIDER_TOKEN)
    )
    assert outsider.status_code in {403, 404}

    unauthenticated = await api_client.get(f"/api/v1/campaigns/{bare.id}/members")
    assert unauthenticated.status_code == 401

    # 显式查询确认该 campaign 下确实无研究线程。
    sessions = (
        await db_session.execute(
            select(AgentSession).where(AgentSession.status == "research")
        )
    ).scalars().all()
    assert sessions == []


@pytest.mark.asyncio
async def test_members_hidden_when_research_mode_disabled(
    api_client: httpx.AsyncClient,
    project_env: SimpleNamespace,
    research_mode_disabled: None,
) -> None:
    response = await api_client.get(
        "/api/v1/campaigns/anything/members", headers=_headers(OWNER_TOKEN)
    )
    assert response.status_code == 404


def test_project_campaign_members_dedupes_and_sorts() -> None:
    campaign = Campaign(id="campaign-1", project_id="project-1")
    session_one = AgentSession(
        id="thread-b",
        project_id="project-1",
        user_id="user-1",
        state={"campaign_id": "campaign-1", "instance_id": "b", "mode": "review"},
    )
    session_two = AgentSession(
        id="thread-a",
        project_id="project-1",
        user_id="user-1",
        state={"campaign_id": "campaign-1", "thread_role": "lead"},
    )

    projected = project_campaign_members(
        campaign, [session_one, session_one, session_two]
    )
    assert projected == {
        "roster_version": 0,
        "items": [
            {
                "instance_id": "b",
                "thread_id": "thread-b",
                "mode": "review",
                "member_epoch": 0,
                "status": "active",
            },
            {
                "instance_id": "lead",
                "thread_id": "thread-a",
                "mode": "lead",
                "member_epoch": 0,
                "status": "active",
            },
        ],
    }
