"""DEV06 主智能体与能力发现测试。

覆盖：
- 统一能力投影：真实可用工具（agent_capability 配置 / Tool Package v2 manifest /
  DB 能力行）与内置虚拟能力；停用 / 草稿 / 废弃状态 / 非公开 / 失活版本 / 废弃
  版本工具不进入可执行集；
- 虚拟能力以 ``version="virtual"``、``execution_type="virtual"`` 明确标识；
- 两套既有目录（``build_tool_catalog`` / ``load_available_tool_capabilities``）
  与统一投影对照自洽，停用工具一致排除；
- ``GET /campaigns/{c}/capabilities``：契约两字段条目、``q`` 过滤、游标分页、
  limit 上限与非法参数 422、项目成员权限；
- ``POST /campaigns/{c}/preview``：字段/摘要公式、幂等重放/同键异文/缺头、
  STALE_REVISION 409、只读无业务写入、0 派发、无能力时阻塞项。
"""

from __future__ import annotations

import copy
import logging
from dataclasses import replace
from types import SimpleNamespace

import httpx
import pytest
import pytest_asyncio
from fastapi import Header, HTTPException
from sqlalchemy import delete, func, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from app.agent.context import build_tool_catalog
from app.agent.models import AgentSession
from app.auth.dependencies import get_current_user
from app.common.exceptions import ValidationException
from app.config import settings
from app.database.base import Base
from app.database.session import get_db
from app.main import app
from app.models.campaigns import Campaign, CampaignGrant, CampaignRevision, ResearchBranch
from app.models.projects import Organization, Project, ProjectMember
from app.models.tasks import Task
from app.models.tool_capabilities import ToolCapability as ToolCapabilityModel
from app.models.tools import Tool, ToolStatus, ToolVersion
from app.models.users import User, UserRole, UserStatus
from app.models.workflows import WorkflowRun
from app.services.campaigns import capabilities as capability_service
from app.agent import context as agent_context
from app.services.campaigns.capabilities import (
    DEFAULT_CAPABILITY_PAGE_SIZE,
    EXECUTION_TYPE_VIRTUAL,
    MAX_CAPABILITY_PAGE_SIZE,
    REAL_TOOL_VERSION_PREFIX,
    VIRTUAL_CAPABILITY_VERSION,
    compare_catalog_views,
    discover_capabilities,
    discover_capabilities_with_diagnostics,
    list_capabilities,
    minimal_capability_context,
    parse_capability_cursor,
    parse_capability_limit,
)
from app.services.campaigns.compiler import BLOCKER_MISSING_CAPABILITY, compute_plan_digest
from app.tools import capability_registry
from app.tools.capabilities import AIDD_TOOL_CAPABILITIES
from app.tools.capability_registry import load_available_tool_capabilities

OWNER_TOKEN = "owner-token"
VIEWER_TOKEN = "viewer-token"
EDITOR_TOKEN = "editor-token"
OUTSIDER_TOKEN = "outsider-token"

REAL_TOOL_IDS = {
    "dev06-admet-tool",
    "dev06-v2-tool",
    "dev06-db-cap-tool",
}
UNAVAILABLE_TOOL_SLUGS = {
    "dev06-disabled-tool",
    "dev06-draft-tool",
    "dev06-deprecated-tool",
    "dev06-private-tool",
    "dev06-inactive-tool",
    "dev06-deprecated-version-tool",
    "dev06-no-capability-tool",
}
VIRTUAL_IDS = sorted(
    {
        str(capability.tool_slug)
        for capability in AIDD_TOOL_CAPABILITIES.values()
        if capability.virtual
    }
)
EXPECTED_KEYS = sorted(
    [(tool_id, "1.0.0") for tool_id in REAL_TOOL_IDS]
    + [(virtual_id, VIRTUAL_CAPABILITY_VERSION) for virtual_id in VIRTUAL_IDS]
)


# ---------------------------------------------------------------------------
# 测试数据构造
# ---------------------------------------------------------------------------


def _agent_config(*, capability: str = "admet_prediction", enabled: bool = True) -> dict:
    return {
        "type": "python_script",
        "agent_capability": {
            "enabled": enabled,
            "capability": capability,
            "stage": capability,
            "inputs": [
                {
                    "semantic_type": "smiles_csv",
                    "field": "smiles_csv",
                    "accepted_extensions": [".csv"],
                }
            ],
            "outputs": [
                {
                    "semantic_type": "admet_report",
                    "source": "output_files",
                    "match": {"extension": ".csv", "filename_contains_any": ["admet"]},
                }
            ],
            "defaults": {"device": "cpu"},
        },
    }


def _minimal_runtime_manifest(slug: str) -> dict:
    return {
        "python": "3.10",
        "executor_support": ["ssh_docker_exec"],
        "selection_policy": "test runtime fixture",
        "artifacts": {
            "primary": {
                "kind": "container",
                "image": f"registry.example/aidd/{slug}:1.0.0",
                "image_digest": "sha256:test",
            },
            "fallback": {
                "kind": "conda_pack",
                "uri": f"artifacts://model-envs/{slug}/1.0.0/conda-env.tar.gz",
                "sha256": "test",
            },
        },
        "weights": {
            "manifest_uri": f"artifacts://model-weights/{slug}/1.0.0/weights.json",
            "manifest_sha256": "test",
        },
        "cache_policy": {
            "key_fields": ["metadata.slug", "metadata.version"],
            "mutable_host_paths_forbidden": True,
        },
    }


def _v2_manifest(slug: str) -> dict:
    return {
        "api_version": "aidd.platform/tool-package",
        "kind": "ToolPackage",
        "metadata": {"slug": slug, "name": slug, "version": "1.0.0"},
        "artifacts": {
            "inputs": [
                {"name": "protein", "type": "protein_structure@1", "required": True}
            ],
            "outputs": [
                {
                    "name": "pocket",
                    "type": "binding_pocket@1",
                    "cardinality": "one",
                    "required": True,
                }
            ],
        },
        "parameters_schema": {"type": "object"},
        "exposure": {"agent": True, "workflow": True, "direct_run": True},
        "runtime": _minimal_runtime_manifest(slug),
        "variants": [
            {
                "name": "cpu",
                "accelerator": "cpu",
                "executor_types": ["cli"],
                "entrypoint": ["/app/runner/entrypoint.sh"],
            }
        ],
    }


async def _create_tool(
    db: AsyncSession,
    owner: User,
    *,
    slug: str,
    status: str = ToolStatus.PUBLISHED.value,
    is_public: bool = True,
    version_active: bool = True,
    deprecated: bool = False,
    config: dict | None = None,
    name: str | None = None,
    version: str = "1.0.0",
) -> Tool:
    tool = Tool(
        owner_id=str(owner.id),
        name=name or slug,
        slug=slug,
        status=status,
        is_public=is_public,
    )
    db.add(tool)
    await db.flush()
    version_row = ToolVersion(
        tool_id=tool.id,
        version=version,
        config=config if config is not None else _agent_config(),
        is_active=version_active,
        deprecated=deprecated,
    )
    db.add(version_row)
    await db.flush()
    tool.current_version_id = version_row.id
    await db.commit()
    await db.refresh(tool)
    return tool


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
async def tool_env(project_env: SimpleNamespace, db_session: AsyncSession) -> SimpleNamespace:
    """在项目环境中种入可用 / 不可用真实工具与虚拟能力场景。"""
    owner = project_env.users["owner"]

    await _create_tool(
        db_session,
        owner,
        slug="dev06-admet-tool",
        name="ADMET 预测",
        config=_agent_config(capability="admet_prediction"),
    )
    await _create_tool(
        db_session,
        owner,
        slug="dev06-v2-tool",
        name="V2 口袋工具",
        config={"type": "python_script", "tool_package_manifest": _v2_manifest("dev06-v2-tool")},
    )
    db_cap_tool = await _create_tool(
        db_session,
        owner,
        slug="dev06-db-cap-tool",
        name="DB 能力工具",
        config={"type": "python_script"},
    )
    db_session.add(
        ToolCapabilityModel(
            tool_id=db_cap_tool.id,
            capability="property_prediction",
            stage="property_prediction",
            inputs=[
                {"semantic_type": "smiles_csv", "field": "smiles_csv", "required": True}
            ],
            outputs=[
                {"semantic_type": "property_report", "source": "output_files", "required": True}
            ],
            defaults={},
            is_builtin=False,
            is_enabled=True,
        )
    )
    await db_session.commit()

    # 不可执行工具：任何一项都不得进入能力目录 / 最小上下文 / 可执行集。
    await _create_tool(
        db_session, owner, slug="dev06-disabled-tool", status=ToolStatus.DISABLED.value
    )
    await _create_tool(
        db_session, owner, slug="dev06-draft-tool", status=ToolStatus.DRAFT.value
    )
    await _create_tool(
        db_session, owner, slug="dev06-deprecated-tool", status=ToolStatus.DEPRECATED.value
    )
    await _create_tool(db_session, owner, slug="dev06-private-tool", is_public=False)
    await _create_tool(db_session, owner, slug="dev06-inactive-tool", version_active=False)
    await _create_tool(db_session, owner, slug="dev06-deprecated-version-tool", deprecated=True)
    await _create_tool(
        db_session,
        owner,
        slug="dev06-no-capability-tool",
        config=_agent_config(capability="none", enabled=False),
    )

    return SimpleNamespace(
        project_id=project_env.project_id,
        users=project_env.users,
        owner=owner,
    )


@pytest_asyncio.fixture
async def api_client(db_session: AsyncSession, users: dict[str, User]):
    async def override_get_db():
        yield db_session

    token_to_user = {
        OWNER_TOKEN: users["owner"],
        VIEWER_TOKEN: users["viewer"],
        EDITOR_TOKEN: users["editor"],
        OUTSIDER_TOKEN: users["outsider"],
    }

    async def override_get_current_user(
        authorization: str | None = Header(default=None),
    ) -> User:
        token = (authorization or "").removeprefix("Bearer ")
        key = token_to_user.get(token)
        if key is None:
            raise HTTPException(status_code=401, detail="未提供认证凭证")
        return key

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


def _headers(token: str = OWNER_TOKEN, *, key: str | None = None) -> dict[str, str]:
    headers = {"Authorization": f"Bearer {token}"}
    if key is not None:
        headers["X-Idempotency-Key"] = key
    return headers


async def _create_campaign(
    client: httpx.AsyncClient,
    project_id: str,
    *,
    token: str = OWNER_TOKEN,
    key: str = "dev06-create",
    goal: str = "设计 RIPK1 抑制剂",
    snapshot_ref: str = "snap-dev06",
) -> str:
    response = await client.post(
        f"/api/v1/projects/{project_id}/campaigns",
        headers=_headers(token, key=key),
        json={"goal": goal, "snapshot_ref": snapshot_ref},
    )
    assert response.status_code == 201, response.text
    return response.json()["data"]["campaign_id"]


async def _count(db: AsyncSession, model) -> int:
    return int((await db.execute(select(func.count()).select_from(model))).scalar_one())


# ---------------------------------------------------------------------------
# 统一能力发现与最小上下文
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_discover_capabilities_projects_real_and_virtual(
    tool_env: SimpleNamespace, db_session: AsyncSession
) -> None:
    assert VIRTUAL_IDS, "静态注册表至少应有一个虚拟内置能力"
    entries = await discover_capabilities(db_session)

    real = [entry for entry in entries if not entry.virtual]
    virtual = [entry for entry in entries if entry.virtual]

    assert {entry.id for entry in real} == REAL_TOOL_IDS
    assert {entry.id for entry in virtual} == set(VIRTUAL_IDS)

    for entry in real:
        assert entry.version == "1.0.0"
        assert entry.execution_type != EXECUTION_TYPE_VIRTUAL
        assert entry.capability
        assert entry.inputs and entry.outputs
        assert len(entry.signature) == 64

    for entry in virtual:
        assert entry.version == VIRTUAL_CAPABILITY_VERSION == "virtual"
        assert entry.execution_type == EXECUTION_TYPE_VIRTUAL
        assert entry.capability == AIDD_TOOL_CAPABILITIES[entry.id].capability
        assert entry.inputs and entry.outputs

    # 停用/草稿/废弃/非公开/失活/废弃版本/无能力配置的工具全部不进入可执行集。
    discovered_ids = {entry.id for entry in entries}
    assert discovered_ids.isdisjoint(UNAVAILABLE_TOOL_SLUGS)

    # 排序稳定：(id, version) 升序，且无重复 id。
    assert [(entry.id, entry.version) for entry in entries] == sorted(
        (entry.id, entry.version) for entry in entries
    )
    assert len(discovered_ids) == len(entries)

    # 签名随真实/虚拟与能力契约区分。
    real_by_id = {entry.id: entry for entry in real}
    assert real_by_id["dev06-admet-tool"].capability == "admet_prediction"
    assert real_by_id["dev06-v2-tool"].capability == "dev06-v2-tool"
    assert real_by_id["dev06-db-cap-tool"].capability == "property_prediction"
    assert len({entry.signature for entry in entries}) == len(entries)


@pytest.mark.asyncio
async def test_discover_capabilities_skips_malformed_config_without_crashing(
    tool_env: SimpleNamespace, db_session: AsyncSession
) -> None:
    await _create_tool(
        db_session,
        tool_env.owner,
        slug="dev06-malformed-tool",
        config={"type": "python_script", "agent_capability": {"enabled": True}},
    )
    entries = await discover_capabilities(db_session)
    ids = {entry.id for entry in entries}
    assert "dev06-malformed-tool" not in ids
    assert REAL_TOOL_IDS <= ids


@pytest.mark.asyncio
async def test_minimal_capability_context_is_compact_and_has_no_internals(
    tool_env: SimpleNamespace, db_session: AsyncSession
) -> None:
    entries = await discover_capabilities(db_session)
    context = await minimal_capability_context(db_session)

    assert [(item["id"], item["version"]) for item in context] == [
        (entry.id, entry.version) for entry in entries
    ]
    for item in context:
        assert set(item) == {
            "id",
            "version",
            "virtual",
            "execution_type",
            "capability",
            "inputs",
            "outputs",
        }
        assert isinstance(item["virtual"], bool)
        assert item["inputs"]
        assert item["outputs"]
        for slot in item["inputs"]:
            assert set(slot) == {"semantic_type", "field", "required"}
        for slot in item["outputs"]:
            assert set(slot) == {"semantic_type", "source", "required"}

    virtual_items = [item for item in context if item["virtual"]]
    assert {item["id"] for item in virtual_items} == set(VIRTUAL_IDS)
    assert all(
        item["version"] == "virtual" and item["execution_type"] == "virtual"
        for item in virtual_items
    )

    rendered = repr(context)
    for forbidden in (
        "agent_capability",
        "tool_package_manifest",
        "defaults",
        "docker",
        "command",
        "registry.example",
        "test-hash",
    ):
        assert forbidden not in rendered
    assert {item["id"] for item in context}.isdisjoint(UNAVAILABLE_TOOL_SLUGS)


@pytest.mark.asyncio
async def test_list_capabilities_filter_pagination_and_validation(
    tool_env: SimpleNamespace, db_session: AsyncSession
) -> None:
    default_result = await list_capabilities(db_session)
    items = default_result["items"]
    assert set(default_result) == {"items"}
    assert [(item["id"], item["version"]) for item in items] == EXPECTED_KEYS
    for item in items:
        assert set(item) == {"id", "version"}

    # q 对 id / version / name / capability 不区分大小写子串过滤。
    by_id = await list_capabilities(db_session, q="DEV06-ADMET")
    assert [item["id"] for item in by_id["items"]] == ["dev06-admet-tool"]

    by_version = await list_capabilities(db_session, q="ViRtUaL")
    assert {item["id"] for item in by_version["items"]} == set(VIRTUAL_IDS)
    assert all(item["version"] == "virtual" for item in by_version["items"])
    assert await list_capabilities(db_session, q="不存在的关键词") == {"items": []}

    # limit 默认 50；分页按 offset 确定且重复请求一致。
    page_one = await list_capabilities(db_session, limit="2")
    assert [(item["id"], item["version"]) for item in page_one["items"]] == EXPECTED_KEYS[:2]
    page_two = await list_capabilities(db_session, cursor="2", limit="2")
    assert [(item["id"], item["version"]) for item in page_two["items"]] == EXPECTED_KEYS[2:4]
    repeated = await list_capabilities(db_session, cursor="2", limit="2")
    assert repeated == page_two
    beyond = await list_capabilities(db_session, cursor=str(len(EXPECTED_KEYS)))
    assert beyond == {"items": []}

    filtered_page = await list_capabilities(db_session, q="virtual", cursor="1", limit="2")
    assert [item["id"] for item in filtered_page["items"]] == VIRTUAL_IDS[1:3]

    # 解析器：默认 / 上限截断 / 非法值 422 语义。
    assert parse_capability_limit(None) == DEFAULT_CAPABILITY_PAGE_SIZE == 50
    assert parse_capability_limit("100") == MAX_CAPABILITY_PAGE_SIZE == 100
    assert parse_capability_limit("1000") == 100
    assert parse_capability_limit(3) == 3
    assert parse_capability_cursor(None) == 0
    assert parse_capability_cursor("0") == 0
    assert parse_capability_cursor(" 4 ") == 4

    for bad_limit in ("0", "-1", "abc", "1.5", "", "1e2"):
        with pytest.raises(ValidationException):
            parse_capability_limit(bad_limit)
        with pytest.raises(ValidationException):
            await list_capabilities(db_session, limit=bad_limit)
    for bad_cursor in ("-1", "abc", "1.5", ""):
        with pytest.raises(ValidationException):
            parse_capability_cursor(bad_cursor)
        with pytest.raises(ValidationException):
            await list_capabilities(db_session, cursor=bad_cursor)


@pytest.mark.asyncio
async def test_catalog_views_consistent_and_unavailable_tools_excluded(
    tool_env: SimpleNamespace, db_session: AsyncSession
) -> None:
    comparison = await compare_catalog_views(db_session)

    assert comparison["registry_loaded"] is True
    assert comparison["availability_consistent"] is True
    assert comparison["ineligible_leaked"] == []
    assert comparison["consistent"] is True
    assert comparison["ineligible_slugs"]

    assert set(comparison["unified_real"]) == REAL_TOOL_IDS
    assert comparison["unified_real"] == comparison["registry_real"]
    assert comparison["unified_virtual"] == comparison["registry_virtual"] == VIRTUAL_IDS
    assert comparison["only_in_registry"] == []
    assert comparison["only_in_unified"] == []
    # 已发布但无能力配置的工具只在上下文目录出现，不可执行。
    assert comparison["only_in_tool_catalog"] == ["dev06-no-capability-tool"]

    catalog_slugs = {item["slug"] for item in await build_tool_catalog(db_session)}
    assert catalog_slugs.isdisjoint(UNAVAILABLE_TOOL_SLUGS - {"dev06-no-capability-tool"})
    assert "dev06-no-capability-tool" in catalog_slugs
    assert {"dev06-malformed-tool"} & catalog_slugs == set()

    registry_caps = await load_available_tool_capabilities(db_session)
    registry_real_slugs = {cap.tool_slug for cap in registry_caps if not cap.virtual}
    registry_virtual_slugs = {cap.tool_slug for cap in registry_caps if cap.virtual}
    assert registry_real_slugs == REAL_TOOL_IDS
    assert registry_real_slugs.isdisjoint(UNAVAILABLE_TOOL_SLUGS)
    assert registry_virtual_slugs == set(VIRTUAL_IDS)


# ---------------------------------------------------------------------------
# GET /campaigns/{c}/capabilities
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_capabilities_endpoint_contract_filter_pagination_and_permissions(
    api_client: httpx.AsyncClient,
    tool_env: SimpleNamespace,
    research_mode_enabled: None,
) -> None:
    campaign_id = await _create_campaign(api_client, tool_env.project_id)
    url = f"/api/v1/campaigns/{campaign_id}/capabilities"

    viewer_response = await api_client.get(url, headers=_headers(VIEWER_TOKEN))
    assert viewer_response.status_code == 200, viewer_response.text
    data = viewer_response.json()["data"]
    assert set(data) == {"items"}
    items = data["items"]
    assert [(item["id"], item["version"]) for item in items] == EXPECTED_KEYS
    for item in items:
        assert set(item) == {"id", "version"}
    assert {item["id"] for item in items}.isdisjoint(UNAVAILABLE_TOOL_SLUGS)
    virtual_items = [item for item in items if item["version"] == "virtual"]
    assert {item["id"] for item in virtual_items} == set(VIRTUAL_IDS)

    # q 过滤 + 分页 + 上限截断。
    filtered = await api_client.get(f"{url}?q=DEV06", headers=_headers(OWNER_TOKEN))
    assert filtered.status_code == 200
    assert [item["id"] for item in filtered.json()["data"]["items"]] == sorted(REAL_TOOL_IDS)
    page = await api_client.get(
        f"{url}?limit=2&cursor=1", headers=_headers(VIEWER_TOKEN)
    )
    assert page.status_code == 200
    assert [(item["id"], item["version"]) for item in page.json()["data"]["items"]] == (
        EXPECTED_KEYS[1:3]
    )
    capped = await api_client.get(f"{url}?limit=1000", headers=_headers(VIEWER_TOKEN))
    assert capped.status_code == 200
    assert len(capped.json()["data"]["items"]) == len(EXPECTED_KEYS)

    # 非法数字参数 → 422（不是 500/200）。
    for query in ("limit=abc", "limit=0", "limit=-2", "cursor=abc", "cursor=-1"):
        bad = await api_client.get(f"{url}?{query}", headers=_headers(VIEWER_TOKEN))
        assert bad.status_code == 422, f"{query}: {bad.text}"

    # 权限：非成员 404/403；未知 Campaign 404；未认证 401。
    outsider = await api_client.get(url, headers=_headers(OUTSIDER_TOKEN))
    assert outsider.status_code in {403, 404}
    unknown = await api_client.get(
        "/api/v1/campaigns/no-such-campaign/capabilities", headers=_headers(OWNER_TOKEN)
    )
    assert unknown.status_code == 404
    anonymous = await api_client.get(url)
    assert anonymous.status_code == 401


# ---------------------------------------------------------------------------
# POST /campaigns/{c}/preview
# ---------------------------------------------------------------------------


def _expected_preview(
    *,
    campaign_id: str,
    goal: str,
    snapshot_ref: str,
    revision: int = 1,
) -> dict:
    payload = {
        "campaign_id": campaign_id,
        "revision": revision,
        "cycle": 1,
        "branch_id": "lead",
        "goal": goal,
        "input_refs": [snapshot_ref] if snapshot_ref else [],
        "hard": {},
        "preference": {},
        "steps": [],
        "stop_if": [],
    }
    digest = compute_plan_digest(payload)
    return {
        "plan_ref": f"plan:{campaign_id}:{revision}:{digest[:16]}",
        "plan_digest": digest,
        "scope_ref": f"scope:{campaign_id}:{revision}",
        "cost_bound": 0,
        "blockers": [],
        "inputs": [snapshot_ref] if snapshot_ref else [],
    }


@pytest.mark.asyncio
async def test_preview_matches_formula_and_idempotency_semantics(
    api_client: httpx.AsyncClient,
    tool_env: SimpleNamespace,
    research_mode_enabled: None,
) -> None:
    goal = "设计 RIPK1 抑制剂"
    snapshot_ref = "snap-dev06"
    campaign_id = await _create_campaign(
        api_client, tool_env.project_id, key="dev06-create-preview", goal=goal, snapshot_ref=snapshot_ref
    )
    url = f"/api/v1/campaigns/{campaign_id}/preview"
    body = {"expected_revision": 1}

    first = await api_client.post(url, headers=_headers(OWNER_TOKEN, key="prev-1"), json=body)
    assert first.status_code == 200, first.text
    payload = first.json()
    assert payload["code"] == 200
    data = payload["data"]
    expected = _expected_preview(
        campaign_id=campaign_id, goal=goal, snapshot_ref=snapshot_ref
    )
    assert data == expected
    assert set(data) == {
        "plan_ref",
        "plan_digest",
        "scope_ref",
        "cost_bound",
        "blockers",
        "inputs",
    }

    # 同键同文重放原 200 回执。
    replay = await api_client.post(url, headers=_headers(OWNER_TOKEN, key="prev-1"), json=body)
    assert replay.status_code == 200, replay.text
    assert replay.json()["data"] == data

    # 同键异文 → 409（40905）。
    conflict = await api_client.post(
        url, headers=_headers(OWNER_TOKEN, key="prev-1"), json={"expected_revision": 2}
    )
    assert conflict.status_code == 409, conflict.text
    assert conflict.json()["code"] == 40905

    # 缺幂等键 → 422。
    missing_key = await api_client.post(url, headers=_headers(OWNER_TOKEN), json=body)
    assert missing_key.status_code == 422

    # 旧 expected_revision → 409 STALE_REVISION，且失败后同键释放可重试。
    stale = await api_client.post(
        url, headers=_headers(OWNER_TOKEN, key="prev-stale"), json={"expected_revision": 2}
    )
    assert stale.status_code == 409, stale.text
    stale_body = stale.json()
    assert stale_body["code"] == 409
    assert stale_body["data"]["reason"] == "STALE_REVISION"
    assert stale_body["data"]["fields"] == ["expected_revision"]
    retried = await api_client.post(
        url, headers=_headers(OWNER_TOKEN, key="prev-stale"), json=body
    )
    assert retried.status_code == 200, retried.text
    assert retried.json()["data"] == data

    # 请求体校验与可见性。
    invalid_revision = await api_client.post(
        url, headers=_headers(OWNER_TOKEN, key="prev-invalid"), json={"expected_revision": 0}
    )
    assert invalid_revision.status_code == 422

    viewer = await api_client.post(
        url, headers=_headers(VIEWER_TOKEN, key="prev-viewer"), json=body
    )
    assert viewer.status_code == 200, viewer.text
    assert viewer.json()["data"] == data

    outsider = await api_client.post(
        url, headers=_headers(OUTSIDER_TOKEN, key="prev-outsider"), json=body
    )
    assert outsider.status_code in {403, 404}

    unknown = await api_client.post(
        "/api/v1/campaigns/no-such-campaign/preview",
        headers=_headers(OWNER_TOKEN, key="prev-unknown"),
        json=body,
    )
    assert unknown.status_code == 404


@pytest.mark.asyncio
async def test_preview_is_read_only_and_dispatches_nothing(
    api_client: httpx.AsyncClient,
    db_session: AsyncSession,
    tool_env: SimpleNamespace,
    research_mode_enabled: None,
) -> None:
    campaign_id = await _create_campaign(
        api_client, tool_env.project_id, key="dev06-create-readonly"
    )
    url = f"/api/v1/campaigns/{campaign_id}/preview"
    tracked_models = (
        Campaign,
        CampaignRevision,
        CampaignGrant,
        ResearchBranch,
        WorkflowRun,
        Task,
        AgentSession,
    )
    counts_before = {model.__name__: await _count(db_session, model) for model in tracked_models}
    campaign_before = (
        await db_session.execute(
            select(Campaign)
            .where(Campaign.id == campaign_id)
            .execution_options(populate_existing=True)
        )
    ).scalar_one()
    campaign_snapshot = (
        campaign_before.status,
        campaign_before.current_revision,
        campaign_before.event_seq,
        campaign_before.current_rec_id,
        campaign_before.updated_at,
    )
    revision_before = (
        await db_session.execute(
            select(CampaignRevision)
            .where(CampaignRevision.campaign_id == campaign_id)
            .execution_options(populate_existing=True)
        )
    ).scalar_one()
    revision_snapshot = (
        revision_before.revision,
        revision_before.goal,
        revision_before.snapshot_ref,
        dict(revision_before.hard or {}),
        dict(revision_before.preferences or {}),
        revision_before.plan_ref,
        revision_before.digest,
    )

    response = await api_client.post(
        url, headers=_headers(OWNER_TOKEN, key="prev-readonly"), json={"expected_revision": 1}
    )
    assert response.status_code == 200, response.text

    counts_after = {model.__name__: await _count(db_session, model) for model in tracked_models}
    assert counts_after == counts_before
    assert counts_after["Task"] == 0
    assert counts_after["WorkflowRun"] == 0
    assert counts_after["CampaignGrant"] == 0
    assert counts_after["ResearchBranch"] == 0

    campaign_after = (
        await db_session.execute(
            select(Campaign)
            .where(Campaign.id == campaign_id)
            .execution_options(populate_existing=True)
        )
    ).scalar_one()
    assert campaign_after.status == campaign_snapshot[0]
    assert campaign_after.current_revision == campaign_snapshot[1]
    assert campaign_after.event_seq == campaign_snapshot[2]
    assert campaign_after.current_rec_id == campaign_snapshot[3]
    assert campaign_after.updated_at == campaign_snapshot[4]

    revision_after = (
        await db_session.execute(
            select(CampaignRevision)
            .where(CampaignRevision.campaign_id == campaign_id)
            .execution_options(populate_existing=True)
        )
    ).scalar_one()
    assert (
        revision_after.revision,
        revision_after.goal,
        revision_after.snapshot_ref,
        dict(revision_after.hard or {}),
        dict(revision_after.preferences or {}),
        revision_after.plan_ref,
        revision_after.digest,
    ) == revision_snapshot
    assert revision_after.plan_ref is None


@pytest.mark.asyncio
async def test_preview_reports_missing_capability_blocker(
    api_client: httpx.AsyncClient,
    tool_env: SimpleNamespace,
    research_mode_enabled: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    campaign_id = await _create_campaign(
        api_client, tool_env.project_id, key="dev06-create-blocker"
    )

    async def _no_capabilities(db) -> list:
        return []

    monkeypatch.setattr(capability_service, "discover_capabilities", _no_capabilities)

    response = await api_client.post(
        f"/api/v1/campaigns/{campaign_id}/preview",
        headers=_headers(OWNER_TOKEN, key="prev-blocker"),
        json={"expected_revision": 1},
    )
    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert data["blockers"] == [BLOCKER_MISSING_CAPABILITY]
    assert data["cost_bound"] == 0
    expected = _expected_preview(
        campaign_id=campaign_id, goal="设计 RIPK1 抑制剂", snapshot_ref="snap-dev06"
    )
    expected["blockers"] = [BLOCKER_MISSING_CAPABILITY]
    assert data == expected


# ---------------------------------------------------------------------------
# 评审修复回归
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_preview_idempotent_replay_rechecks_permission(
    api_client: httpx.AsyncClient,
    db_session: AsyncSession,
    tool_env: SimpleNamespace,
    research_mode_enabled: None,
) -> None:
    campaign_id = await _create_campaign(
        api_client, tool_env.project_id, key="{{SECRET_1a2b3c4d}}"
    )
    url = f"/api/v1/campaigns/{campaign_id}/preview"
    body = {"expected_revision": 1}

    # 正常成员（editor）首次预览成功。
    first = await api_client.post(
        url, headers=_headers(EDITOR_TOKEN, key="prev-editor"), json=body
    )
    assert first.status_code == 200, first.text
    cached = first.json()["data"]

    # 另一正常成员（viewer）也成功，用于验证权限未变时重放仍 200。
    viewer_first = await api_client.post(
        url, headers=_headers(VIEWER_TOKEN, key="prev-viewer-stable"), json=body
    )
    assert viewer_first.status_code == 200, viewer_first.text

    # 撤销 editor 的项目成员资格后，同键同文重放必须先复验权限并拒绝，
    # 不能从幂等快照短路返回缓存 200。
    await db_session.execute(
        delete(ProjectMember).where(
            ProjectMember.project_id == tool_env.project_id,
            ProjectMember.user_id == str(tool_env.users["editor"].id),
        )
    )
    await db_session.commit()

    replay = await api_client.post(
        url, headers=_headers(EDITOR_TOKEN, key="prev-editor"), json=body
    )
    assert replay.status_code in {403, 404}, replay.text
    assert replay.status_code != 200
    assert "data" not in replay.json() or replay.json().get("data") != cached

    # 正常成员重放仍返回原 200 快照。
    viewer_replay = await api_client.post(
        url, headers=_headers(VIEWER_TOKEN, key="prev-viewer-stable"), json=body
    )
    assert viewer_replay.status_code == 200, viewer_replay.text
    assert viewer_replay.json()["data"] == viewer_first.json()["data"]

    # GET /capabilities 权限行为不回退：被移出成员仍被拒。
    removed = await api_client.get(
        f"/api/v1/campaigns/{campaign_id}/capabilities",
        headers=_headers(EDITOR_TOKEN),
    )
    assert removed.status_code in {403, 404}
    viewer_caps = await api_client.get(
        f"/api/v1/campaigns/{campaign_id}/capabilities",
        headers=_headers(VIEWER_TOKEN),
    )
    assert viewer_caps.status_code == 200, viewer_caps.text


@pytest.mark.asyncio
async def test_create_campaign_idempotent_replay_rechecks_permission(
    api_client: httpx.AsyncClient,
    db_session: AsyncSession,
    tool_env: SimpleNamespace,
    research_mode_enabled: None,
) -> None:
    url = f"/api/v1/projects/{tool_env.project_id}/campaigns"
    body = {"goal": "设计 RIPK1 抑制剂", "snapshot_ref": "snap-dev06"}
    first = await api_client.post(
        url, headers=_headers(EDITOR_TOKEN, key="create-editor"), json=body
    )
    assert first.status_code == 201, first.text

    # 移除创建者项目成员资格后，同键同文重放必须先复验写权限并拒绝。
    await db_session.execute(
        delete(ProjectMember).where(
            ProjectMember.project_id == tool_env.project_id,
            ProjectMember.user_id == str(tool_env.users["editor"].id),
        )
    )
    await db_session.commit()
    replay = await api_client.post(
        url, headers=_headers(EDITOR_TOKEN, key="create-editor"), json=body
    )
    assert replay.status_code in {403, 404}, replay.text
    assert replay.status_code != 201

    # 正常成员（owner）仍可创建。
    owner_create = await api_client.post(
        url, headers=_headers(OWNER_TOKEN, key="create-owner"), json=body
    )
    assert owner_create.status_code == 201, owner_create.text


@pytest.mark.asyncio
async def test_malformed_published_tool_configs_isolated_from_catalog_and_preview(
    api_client: httpx.AsyncClient,
    db_session: AsyncSession,
    tool_env: SimpleNamespace,
    research_mode_enabled: None,
) -> None:
    owner = tool_env.owner
    bad_non_dict = await _create_tool(
        db_session,
        owner,
        slug="dev06-bad-config-type-tool",
        config=["not-a-dict"],  # type: ignore[arg-type]
    )
    await _create_tool(
        db_session,
        owner,
        slug="dev06-bad-inputs-type-tool",
        config={
            "type": "python_script",
            "agent_capability": {
                "enabled": True,
                "capability": "bad",
                "inputs": 123,
                "outputs": {"semantic_type": "x"},
                "defaults": ["broken"],
            },
        },
    )
    await _create_tool(
        db_session,
        owner,
        slug="dev06-bad-manifest-tool",
        config={
            "type": "python_script",
            "tool_package_manifest": {
                "api_version": "aidd.platform/tool-package",
                "kind": "ToolPackage",
                "metadata": "broken",
            },
        },
    )
    await _create_tool(
        db_session,
        owner,
        slug="dev06-bad-manifest-shell-tool",
        config={"type": "python_script", "tool_package_manifest": "broken"},
    )
    await _create_tool(
        db_session,
        owner,
        slug="dev06-bad-agent-shell-tool",
        config={"type": "python_script", "agent_capability": "broken"},
    )

    bad_slugs = {
        "dev06-bad-config-type-tool",
        "dev06-bad-inputs-type-tool",
        "dev06-bad-manifest-tool",
        "dev06-bad-manifest-shell-tool",
        "dev06-bad-agent-shell-tool",
    }
    diagnostics = await discover_capabilities_with_diagnostics(db_session)
    assert set(diagnostics["invalid_tools"]) == bad_slugs
    assert diagnostics["invalid_count"] == len(bad_slugs)
    discovered_ids = {entry.id for entry in diagnostics["entries"]}
    assert discovered_ids.isdisjoint(bad_slugs)
    assert REAL_TOOL_IDS <= discovered_ids

    campaign_id = await _create_campaign(
        api_client, tool_env.project_id, key="{{SECRET_5e6f7a8b}}"
    )
    caps = await api_client.get(
        f"/api/v1/campaigns/{campaign_id}/capabilities",
        headers=_headers(OWNER_TOKEN),
    )
    assert caps.status_code == 200, caps.text
    item_ids = {item["id"] for item in caps.json()["data"]["items"]}
    assert item_ids.isdisjoint(bad_slugs)
    assert REAL_TOOL_IDS <= item_ids

    preview = await api_client.post(
        f"/api/v1/campaigns/{campaign_id}/preview",
        headers=_headers(OWNER_TOKEN, key="prev-malformed"),
        json={"expected_revision": 1},
    )
    assert preview.status_code == 200, preview.text
    assert preview.json()["data"]["blockers"] == []

    # 畸形 DB 能力行同样只隔离对应工具，不拖垮目录。
    db_session.add(
        ToolCapabilityModel(
            tool_id=bad_non_dict.id,
            capability="broken",
            stage="broken",
            inputs=["not-a-slot"],
            outputs=[{"semantic_type": "x", "source": "output_files"}],
            defaults={},
            is_builtin=False,
            is_enabled=True,
        )
    )
    await db_session.commit()
    after_db_row = await discover_capabilities_with_diagnostics(db_session)
    assert bad_non_dict.slug in after_db_row["invalid_tools"]
    assert bad_slugs <= set(after_db_row["invalid_tools"])
    assert {entry.id for entry in after_db_row["entries"]}.isdisjoint(bad_slugs)


@pytest.mark.asyncio
async def test_virtual_capability_kept_when_real_tool_shares_slug(
    tool_env: SimpleNamespace, db_session: AsyncSession
) -> None:
    virtual_id = VIRTUAL_IDS[0]
    real = await _create_tool(
        db_session,
        tool_env.owner,
        slug=virtual_id,
        name="同名真实工具",
        config=_agent_config(capability="admet_prediction"),
    )
    entries = await discover_capabilities(db_session)
    same_id = [entry for entry in entries if entry.id == virtual_id]
    assert len(same_id) == 2
    real_entries = [entry for entry in same_id if not entry.virtual]
    virtual_entries = [entry for entry in same_id if entry.virtual]
    assert len(real_entries) == 1 and real_entries[0].version == "1.0.0"
    assert real_entries[0].capability == "admet_prediction"
    assert len(virtual_entries) == 1
    assert virtual_entries[0].version == VIRTUAL_CAPABILITY_VERSION == "virtual"
    assert virtual_entries[0].execution_type == EXECUTION_TYPE_VIRTUAL

    result = await list_capabilities(db_session, q=virtual_id)
    assert [(item["id"], item["version"]) for item in result["items"]] == sorted(
        [(virtual_id, "1.0.0"), (virtual_id, VIRTUAL_CAPABILITY_VERSION)]
    )
    assert real.slug == virtual_id

    comparison = await compare_catalog_views(db_session)
    assert comparison["consistent"] is True, comparison
    assert comparison["attribute_mismatches"] == []


@pytest.mark.asyncio
async def test_compare_catalog_views_reports_attribute_and_filter_mismatches(
    tool_env: SimpleNamespace,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    baseline = await compare_catalog_views(db_session)
    assert baseline["consistent"] is True

    original_loader = capability_registry.load_available_tool_capabilities

    async def _tampered_loader(db):
        caps = await original_loader(db)
        changed = False
        result = []
        for cap in caps:
            if not cap.virtual and not changed:
                result.append(replace(cap, capability="tampered_capability"))
                changed = True
            else:
                result.append(cap)
        # 额外混入一个已停用工具，模拟停用过滤不一致。
        result.append(
            replace(
                next(cap for cap in caps if not cap.virtual),
                tool_slug="dev06-disabled-tool",
                capability="leaked_disabled",
            )
        )
        return result

    monkeypatch.setattr(
        capability_registry,
        "load_available_tool_capabilities",
        _tampered_loader,
    )
    mismatched = await compare_catalog_views(db_session)
    assert mismatched["consistent"] is False
    assert mismatched["availability_consistent"] is False
    assert "dev06-disabled-tool" in mismatched["ineligible_leaked"]
    assert mismatched["attribute_mismatches"], mismatched
    assert mismatched["version_mismatches"] == []


@pytest.mark.asyncio
async def test_compare_catalog_views_same_slug_set_attribute_mismatch_reports_inconsistent(
    tool_env: SimpleNamespace,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    original_loader = capability_registry.load_available_tool_capabilities

    async def _attribute_only_loader(db):
        caps = await original_loader(db)
        changed = False
        result = []
        for cap in caps:
            if not cap.virtual and not changed:
                result.append(replace(cap, stage="tampered_stage"))
                changed = True
            else:
                result.append(cap)
        return result

    monkeypatch.setattr(
        capability_registry,
        "load_available_tool_capabilities",
        _attribute_only_loader,
    )
    comparison = await compare_catalog_views(db_session)

    # slug 集合完全相同，仅属性不一致，也必须报告不一致（不能只比 slug 集合）。
    assert comparison["registry_real"] == comparison["unified_real"]
    assert comparison["registry_virtual"] == comparison["unified_virtual"]
    assert comparison["only_in_registry"] == []
    assert comparison["only_in_unified"] == []
    assert comparison["availability_consistent"] is True
    assert comparison["attribute_mismatches"]
    assert comparison["attributes_consistent"] is False
    assert comparison["consistent"] is False


@pytest.mark.asyncio
async def test_cursor_limit_overflow_and_extreme_values_map_to_validation(
    api_client: httpx.AsyncClient,
    tool_env: SimpleNamespace,
    db_session: AsyncSession,
    research_mode_enabled: None,
) -> None:
    huge = "9" * 5000
    for bad_limit in ("0", "-1", "abc", "1.5", "", "1e2", huge, "9" * 19):
        with pytest.raises(ValidationException):
            parse_capability_limit(bad_limit)
    for bad_cursor in ("-1", "abc", "1.5", "", huge, "9" * 19):
        with pytest.raises(ValidationException):
            parse_capability_cursor(bad_cursor)
    with pytest.raises(ValidationException):
        parse_capability_cursor(True)
    with pytest.raises(ValidationException):
        parse_capability_limit(False)
    with pytest.raises(ValidationException):
        parse_capability_cursor(10**18)
    with pytest.raises(ValidationException):
        parse_capability_limit(10**18)

    # 超长原始字符串即使全部是前导零，也必须先按原始长度拒绝（不能先去零再转 int）。
    for overlong in ("0" * 33, "0" * 5000 + "7", "0" * 5000 + "1000"):
        with pytest.raises(ValidationException):
            parse_capability_cursor(overlong)
        with pytest.raises(ValidationException):
            parse_capability_limit(overlong)
    # 合法长度（≤32 位）内的前导零仍可安全解析。
    assert parse_capability_cursor("0" * 31 + "7") == 7
    assert parse_capability_cursor("0000000000000000000000000007") == 7
    assert parse_capability_limit("0" * 28 + "1000") == MAX_CAPABILITY_PAGE_SIZE

    with pytest.raises(ValidationException):
        await list_capabilities(db_session, limit=huge)
    with pytest.raises(ValidationException):
        await list_capabilities(db_session, cursor=huge)
    with pytest.raises(ValidationException):
        await list_capabilities(db_session, cursor="0" * 5000 + "7")

    campaign_id = await _create_campaign(
        api_client, tool_env.project_id, key="{{SECRET_9c8d7e6f}}"
    )
    url = f"/api/v1/campaigns/{campaign_id}/capabilities"
    for query in (
        f"limit={huge}",
        f"cursor={huge}",
        f"cursor={'0' * 5000 + '7'}",
        f"limit={'9' * 19}",
        "cursor=-1",
    ):
        response = await api_client.get(f"{url}?{query}", headers=_headers(OWNER_TOKEN))
        assert response.status_code == 422, f"{query}: {response.text}"
    # limit 上限仍按契约截断为 100（不是 500）。
    capped = await api_client.get(f"{url}?limit=1000", headers=_headers(OWNER_TOKEN))
    assert capped.status_code == 200, capped.text

@pytest.mark.asyncio
async def test_strict_declaration_validation_rejects_malformed_slots_and_missing_manifest_version(
    tool_env: SimpleNamespace, db_session: AsyncSession
) -> None:
    owner = tool_env.owner
    await _create_tool(
        db_session,
        owner,
        slug="dev06-mixed-input-slots-tool",
        config={
            "type": "python_script",
            "agent_capability": {
                "enabled": True,
                "capability": "admet_prediction",
                "stage": "admet_prediction",
                "inputs": [
                    {"semantic_type": "smiles_csv", "field": "smiles_csv"},
                    {"field": "missing-semantic-type"},
                ],
                "outputs": [{"semantic_type": "admet_report"}],
            },
        },
    )
    await _create_tool(
        db_session,
        owner,
        slug="dev06-mixed-output-slots-tool",
        config={
            "type": "python_script",
            "agent_capability": {
                "enabled": True,
                "capability": "admet_prediction",
                "stage": "admet_prediction",
                "inputs": [{"semantic_type": "smiles_csv"}],
                "outputs": [
                    {"semantic_type": "admet_report", "source": "output_files"},
                    {"semantic_type": "admet_report", "match": "broken"},
                ],
            },
        },
    )
    missing_api_version = _v2_manifest("dev06-missing-manifest-version-tool")
    missing_api_version.pop("api_version", None)
    await _create_tool(
        db_session,
        owner,
        slug="dev06-missing-manifest-version-tool",
        config={"type": "python_script", "tool_package_manifest": missing_api_version},
    )
    missing_metadata_version = _v2_manifest("dev06-missing-metadata-version-tool")
    missing_metadata_version["metadata"].pop("version", None)
    await _create_tool(
        db_session,
        owner,
        slug="dev06-missing-metadata-version-tool",
        config={
            "type": "python_script",
            "tool_package_manifest": missing_metadata_version,
        },
    )
    # 缺省可选字段（capability/stage/defaults/field/source/match 等）合法。
    await _create_tool(
        db_session,
        owner,
        slug="dev06-minimal-optional-fields-tool",
        config={
            "type": "python_script",
            "agent_capability": {
                "enabled": True,
                "inputs": [{"semantic_type": "smiles_csv"}],
                "outputs": [{"semantic_type": "property_report"}],
            },
        },
    )

    bad_slugs = {
        "dev06-mixed-input-slots-tool",
        "dev06-mixed-output-slots-tool",
        "dev06-missing-manifest-version-tool",
        "dev06-missing-metadata-version-tool",
    }
    diagnostics = await discover_capabilities_with_diagnostics(db_session)
    assert bad_slugs <= set(diagnostics["invalid_tools"])
    assert diagnostics["invalid_count"] == len(diagnostics["invalid_tools"])
    assert "dev06-minimal-optional-fields-tool" not in diagnostics["invalid_tools"]
    entry_ids = {entry.id for entry in diagnostics["entries"]}
    assert entry_ids.isdisjoint(bad_slugs)
    assert {"dev06-minimal-optional-fields-tool"} <= entry_ids
    assert REAL_TOOL_IDS <= entry_ids


@pytest.mark.asyncio
async def test_empty_slot_db_capability_rows_are_malformed_and_diagnosed(
    tool_env: SimpleNamespace, db_session: AsyncSession
) -> None:
    owner = tool_env.owner
    empty_inputs_tool = await _create_tool(
        db_session,
        owner,
        slug="dev06-empty-inputs-db-cap-tool",
        config={"type": "python_script"},
    )
    empty_outputs_tool = await _create_tool(
        db_session,
        owner,
        slug="dev06-empty-outputs-db-cap-tool",
        config={"type": "python_script"},
    )
    valid_slot = {"semantic_type": "smiles_csv", "field": "smiles_csv"}
    valid_output = {"semantic_type": "property_report", "source": "output_files"}
    db_session.add_all(
        [
            ToolCapabilityModel(
                tool_id=empty_inputs_tool.id,
                capability="property_prediction",
                stage="property_prediction",
                inputs=[],
                outputs=[valid_output],
                defaults={},
                is_builtin=False,
                is_enabled=True,
            ),
            ToolCapabilityModel(
                tool_id=empty_outputs_tool.id,
                capability="property_prediction",
                stage="property_prediction",
                inputs=[valid_slot],
                outputs=[],
                defaults={},
                is_builtin=False,
                is_enabled=True,
            ),
        ]
    )
    await db_session.commit()

    bad_slugs = {
        "dev06-empty-inputs-db-cap-tool",
        "dev06-empty-outputs-db-cap-tool",
    }
    diagnostics = await discover_capabilities_with_diagnostics(db_session)
    assert bad_slugs <= set(diagnostics["invalid_tools"])
    assert diagnostics["invalid_count"] == len(diagnostics["invalid_tools"])
    entry_ids = {entry.id for entry in diagnostics["entries"]}
    assert entry_ids.isdisjoint(bad_slugs)
    assert REAL_TOOL_IDS <= entry_ids

    comparison = await compare_catalog_views(db_session)
    assert bad_slugs <= set(comparison["invalid_tools"])


@pytest.mark.asyncio
async def test_tool_package_without_valid_manifest_never_falls_back_to_agent_capability(
    tool_env: SimpleNamespace, db_session: AsyncSession
) -> None:
    owner = tool_env.owner
    base_agent_config = _agent_config(capability="admet_prediction")
    await _create_tool(
        db_session,
        owner,
        slug="dev06-tool-package-empty-shell-tool",
        config={**base_agent_config, "tool_package": {}},
    )
    await _create_tool(
        db_session,
        owner,
        slug="dev06-tool-package-missing-manifest-tool",
        config={**base_agent_config, "tool_package": {"metadata": {"slug": "x"}}},
    )
    await _create_tool(
        db_session,
        owner,
        slug="dev06-tool-package-empty-manifest-tool",
        config={**base_agent_config, "tool_package": {"manifest": {}}},
    )
    await _create_tool(
        db_session,
        owner,
        slug="dev06-tool-package-malformed-manifest-tool",
        config={
            **base_agent_config,
            "tool_package": {
                "manifest": {
                    "api_version": "aidd.platform/tool-package",
                    "kind": "ToolPackage",
                    "metadata": "broken",
                }
            },
        },
    )
    # 合法 tool_package 声明仍可正常投影，不受严格校验收紧影响。
    await _create_tool(
        db_session,
        owner,
        slug="dev06-tool-package-valid-tool",
        config={
            "type": "python_script",
            "tool_package": {"manifest": _v2_manifest("dev06-tool-package-valid-tool")},
        },
    )

    bad_slugs = {
        "dev06-tool-package-empty-shell-tool",
        "dev06-tool-package-missing-manifest-tool",
        "dev06-tool-package-empty-manifest-tool",
        "dev06-tool-package-malformed-manifest-tool",
    }
    diagnostics = await discover_capabilities_with_diagnostics(db_session)
    assert bad_slugs <= set(diagnostics["invalid_tools"])
    assert diagnostics["invalid_count"] == len(diagnostics["invalid_tools"])
    entry_ids = {entry.id for entry in diagnostics["entries"]}
    assert entry_ids.isdisjoint(bad_slugs)
    assert "dev06-tool-package-valid-tool" in entry_ids
    # 未声明 tool_package 的既有合法路径（agent_capability / v2 manifest）不受影响。
    assert REAL_TOOL_IDS <= entry_ids


@pytest.mark.asyncio
async def test_all_manifests_strictly_validated_and_exposure_false_never_falls_back(
    tool_env: SimpleNamespace, db_session: AsyncSession
) -> None:
    owner = tool_env.owner
    base_agent_config = _agent_config(capability="admet_prediction")

    # 顶层合法 + 嵌套 schema 畸形（API 版本合法）：不得被顶层合法声明掩盖。
    top_valid = _v2_manifest("dev06-top-valid-nested-schema-bad-tool")
    nested_bad_schema = copy.deepcopy(top_valid)
    nested_bad_schema["metadata"].pop("version", None)
    nested_bad_schema["runtime"] = {}
    await _create_tool(
        db_session,
        owner,
        slug="dev06-top-valid-nested-schema-bad-tool",
        config={
            **base_agent_config,
            "tool_package_manifest": top_valid,
            "tool_package": {"manifest": nested_bad_schema},
        },
    )

    # 嵌套合法 + 顶层 schema 畸形：同样整体判畸形。
    nested_valid = _v2_manifest("dev06-nested-valid-top-schema-bad-tool")
    top_bad_schema = copy.deepcopy(nested_valid)
    top_bad_schema["artifacts"]["inputs"] = [{"name": "protein", "required": True}]
    await _create_tool(
        db_session,
        owner,
        slug="dev06-nested-valid-top-schema-bad-tool",
        config={
            **base_agent_config,
            "tool_package_manifest": top_bad_schema,
            "tool_package": {"manifest": nested_valid},
        },
    )

    # 顶层合法 + 嵌套外壳畸形（非 dict manifest）。
    await _create_tool(
        db_session,
        owner,
        slug="dev06-top-valid-nested-shell-bad-tool",
        config={
            **base_agent_config,
            "tool_package_manifest": _v2_manifest(
                "dev06-top-valid-nested-shell-bad-tool"
            ),
            "tool_package": {"manifest": "broken"},
        },
    )

    # 顶层 exposure.agent=false + 有效 agent_capability：按非 agent 暴露排除，不回退。
    top_exposure_false = _v2_manifest("dev06-exposure-false-top-tool")
    top_exposure_false["exposure"] = {
        "agent": False,
        "workflow": True,
        "direct_run": True,
    }
    await _create_tool(
        db_session,
        owner,
        slug="dev06-exposure-false-top-tool",
        config={**base_agent_config, "tool_package_manifest": top_exposure_false},
    )

    # 顶层暴露但嵌套声明 exposure.agent=false：任一声明为 False 即排除，不回退。
    nested_exposure_false = _v2_manifest("dev06-exposure-false-nested-tool")
    nested_exposure_false["exposure"] = {
        "agent": False,
        "workflow": True,
        "direct_run": True,
    }
    await _create_tool(
        db_session,
        owner,
        slug="dev06-exposure-false-nested-tool",
        config={
            **base_agent_config,
            "tool_package_manifest": _v2_manifest(
                "dev06-exposure-false-nested-tool"
            ),
            "tool_package": {"manifest": nested_exposure_false},
        },
    )

    # 顶层与嵌套均合法且暴露：正常可发现（正向对照）。
    both_valid = _v2_manifest("dev06-both-manifests-valid-tool")
    await _create_tool(
        db_session,
        owner,
        slug="dev06-both-manifests-valid-tool",
        config={
            "type": "python_script",
            "tool_package_manifest": both_valid,
            "tool_package": {"manifest": copy.deepcopy(both_valid)},
        },
    )

    malformed_slugs = {
        "dev06-top-valid-nested-schema-bad-tool",
        "dev06-nested-valid-top-schema-bad-tool",
        "dev06-top-valid-nested-shell-bad-tool",
    }
    non_agent_slugs = {
        "dev06-exposure-false-top-tool",
        "dev06-exposure-false-nested-tool",
    }

    diagnostics = await discover_capabilities_with_diagnostics(db_session)
    assert set(diagnostics["invalid_tools"]) == malformed_slugs
    assert diagnostics["invalid_count"] == len(malformed_slugs)
    assert set(diagnostics["non_agent_exposed_tools"]) == non_agent_slugs
    assert diagnostics["non_agent_exposed_count"] == len(non_agent_slugs)
    entry_ids = {entry.id for entry in diagnostics["entries"]}
    assert entry_ids.isdisjoint(malformed_slugs | non_agent_slugs)
    assert "dev06-both-manifests-valid-tool" in entry_ids
    assert REAL_TOOL_IDS <= entry_ids

    listed_ids = {
        item["id"]
        for item in (await list_capabilities(db_session, limit="100"))["items"]
    }
    assert listed_ids.isdisjoint(malformed_slugs | non_agent_slugs)
    assert "dev06-both-manifests-valid-tool" in listed_ids

    comparison = await compare_catalog_views(db_session)
    assert set(comparison["invalid_tools"]) == malformed_slugs
    assert set(comparison["non_agent_exposed_tools"]) == non_agent_slugs


@pytest.mark.asyncio
async def test_every_manifest_uses_normalized_exposure_and_required_slots(
    tool_env: SimpleNamespace, db_session: AsyncSession
) -> None:
    owner = tool_env.owner
    base_agent_config = _agent_config(capability="admet_prediction")

    # 嵌套 exposure.agent 为可被 Pydantic 规范化为 False 的非布尔值：
    # 顶层合法声明不得掩盖，必须按非 agent 暴露排除。
    non_agent_slugs: set[str] = set()
    for suffix, raw_agent in (("str-false", "false"), ("int-zero", 0), ("str-zero", "0")):
        slug = f"dev06-nested-exposure-{suffix}-tool"
        nested = _v2_manifest(slug)
        nested["exposure"] = {"agent": raw_agent, "workflow": True, "direct_run": True}
        await _create_tool(
            db_session,
            owner,
            slug=slug,
            config={
                **base_agent_config,
                "tool_package_manifest": _v2_manifest(slug),
                "tool_package": {"manifest": nested},
            },
        )
        non_agent_slugs.add(slug)

    # 顶层 exposure.agent 为规范化 False 的非布尔值，嵌套合法：同样按非 agent 暴露排除。
    top_non_agent = _v2_manifest("dev06-top-exposure-str-false-tool")
    top_non_agent["exposure"] = {"agent": "false", "workflow": True, "direct_run": True}
    await _create_tool(
        db_session,
        owner,
        slug="dev06-top-exposure-str-false-tool",
        config={
            **base_agent_config,
            "tool_package_manifest": top_non_agent,
            "tool_package": {"manifest": _v2_manifest("dev06-top-exposure-str-false-tool")},
        },
    )
    non_agent_slugs.add("dev06-top-exposure-str-false-tool")

    # 任一 manifest 缺少必需可投影槽位（缺失或为空）即整体隔离，不得被另一份合法声明掩盖。
    malformed_slugs: set[str] = set()
    slot_mutations = {
        "nested-empty-inputs": ("nested", "inputs", "empty"),
        "nested-missing-inputs": ("nested", "inputs", "missing"),
        "nested-empty-outputs": ("nested", "outputs", "empty"),
        "top-empty-inputs": ("top", "inputs", "empty"),
        "top-missing-outputs": ("top", "outputs", "missing"),
    }
    for name, (position, slot, mode) in slot_mutations.items():
        slug = f"dev06-{name}-tool"
        top_manifest = _v2_manifest(slug)
        nested_manifest = copy.deepcopy(top_manifest)
        target = top_manifest if position == "top" else nested_manifest
        if mode == "empty":
            target["artifacts"][slot] = []
        else:
            target["artifacts"].pop(slot, None)
        await _create_tool(
            db_session,
            owner,
            slug=slug,
            config={
                **base_agent_config,
                "tool_package_manifest": top_manifest,
                "tool_package": {"manifest": nested_manifest},
            },
        )
        malformed_slugs.add(slug)

    diagnostics = await discover_capabilities_with_diagnostics(db_session)
    assert set(diagnostics["invalid_tools"]) == malformed_slugs
    assert diagnostics["invalid_count"] == len(malformed_slugs)
    assert set(diagnostics["non_agent_exposed_tools"]) == non_agent_slugs
    assert diagnostics["non_agent_exposed_count"] == len(non_agent_slugs)
    entry_ids = {entry.id for entry in diagnostics["entries"]}
    assert entry_ids.isdisjoint(malformed_slugs | non_agent_slugs)
    assert REAL_TOOL_IDS <= entry_ids

    comparison = await compare_catalog_views(db_session)
    assert set(comparison["invalid_tools"]) == malformed_slugs
    assert set(comparison["non_agent_exposed_tools"]) == non_agent_slugs


@pytest.mark.asyncio
async def test_cursor_limit_raw_length_checked_before_strip(
    api_client: httpx.AsyncClient,
    tool_env: SimpleNamespace,
    db_session: AsyncSession,
    research_mode_enabled: None,
) -> None:
    # 原始长度 >32 的输入，即使 strip 后是合法数字也必须 422。
    overlong_raw_values = (
        " " * 32 + "7",
        "7" + " " * 32,
        " " * 30 + "007",
        "\t" * 32 + "7",
        "7" + "\n" * 32,
    )
    for raw in overlong_raw_values:
        with pytest.raises(ValidationException):
            parse_capability_cursor(raw)
        with pytest.raises(ValidationException):
            parse_capability_limit(raw)

    # 原始长度 ≤32 时，允许首尾空白与合法前导零。
    assert parse_capability_cursor(" " * 31 + "7") == 7
    assert parse_capability_cursor("7" + " " * 31) == 7
    assert parse_capability_cursor("\t7\n") == 7
    assert parse_capability_limit(" " * 31 + "5") == 5
    assert parse_capability_limit("5" + " " * 31) == 5
    assert parse_capability_limit("0" * 31 + "5") == 5

    campaign_id = await _create_campaign(
        api_client, tool_env.project_id, key="dev06-raw-length-key"
    )
    url = f"/api/v1/campaigns/{campaign_id}/capabilities"
    for params in (
        {"cursor": " " * 32 + "7"},
        {"limit": " " * 32 + "7"},
        {"cursor": "7" + " " * 32},
        {"limit": "7" + " " * 32},
        {"cursor": " " * 30 + "007"},
        {"limit": " " * 30 + "007"},
    ):
        response = await api_client.get(
            url, params=params, headers=_headers(OWNER_TOKEN)
        )
        assert response.status_code == 422, f"{params}: {response.text}"

    valid = await api_client.get(
        url,
        params={"cursor": " " * 20 + "0", "limit": " " * 17 + "2"},
        headers=_headers(OWNER_TOKEN),
    )
    assert valid.status_code == 200, valid.text
    assert len(valid.json()["data"]["items"]) == 2

    within_limit = await api_client.get(
        url,
        params={"cursor": " " * 31 + "0", "limit": "2" + " " * 31},
        headers=_headers(OWNER_TOKEN),
    )
    assert within_limit.status_code == 200, within_limit.text


@pytest.mark.asyncio
async def test_malformed_parse_logs_do_not_leak_raw_field_values(
    tool_env: SimpleNamespace,
    db_session: AsyncSession,
    caplog: pytest.LogCaptureFixture,
) -> None:
    marker = "RAW-FIELD-SECRET-9f3a"
    leaky_manifest = _v2_manifest("dev06-leaky-manifest-tool")
    leaky_manifest["metadata"]["version"] = marker
    await _create_tool(
        db_session,
        tool_env.owner,
        slug="dev06-leaky-manifest-tool",
        config={"type": "python_script", "tool_package_manifest": leaky_manifest},
    )
    await _create_tool(
        db_session,
        tool_env.owner,
        slug="dev06-leaky-agent-tool",
        config={
            "type": "python_script",
            "agent_capability": {
                "enabled": True,
                "inputs": [
                    {
                        "semantic_type": marker,
                        "accepted_extensions": [123],
                    }
                ],
                "outputs": [{"semantic_type": "property_report"}],
            },
        },
    )

    caplog.clear()
    with caplog.at_level(logging.WARNING):
        diagnostics = await discover_capabilities_with_diagnostics(db_session)
    assert {"dev06-leaky-manifest-tool", "dev06-leaky-agent-tool"} <= set(
        diagnostics["invalid_tools"]
    )
    assert marker not in caplog.text
    assert marker not in repr(diagnostics)
    assert "dev06-leaky-manifest-tool" in caplog.text

    caplog.clear()
    with caplog.at_level(logging.WARNING):
        comparison = await compare_catalog_views(db_session)
    assert marker not in caplog.text
    assert marker not in repr(comparison)
    assert "dev06-leaky-manifest-tool" in comparison["invalid_tools"]


@pytest.mark.asyncio
async def test_compare_catalog_views_detects_execution_attributes_and_catalog_gaps(
    tool_env: SimpleNamespace,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    original_loader = capability_registry.load_available_tool_capabilities
    target_slug = "dev06-admet-tool"

    async def _path_tampered_loader(db):
        caps = await original_loader(db)
        result = []
        changed = False
        for cap in caps:
            if not cap.virtual and cap.tool_slug == target_slug and not changed:
                outputs = (
                    replace(cap.outputs[0], path="/tampered/output/path"),
                    *cap.outputs[1:],
                )
                result.append(replace(cap, outputs=outputs))
                changed = True
            else:
                result.append(cap)
        assert changed
        return result

    with monkeypatch.context() as patch:
        patch.setattr(
            capability_registry,
            "load_available_tool_capabilities",
            _path_tampered_loader,
        )
        path_comparison = await compare_catalog_views(db_session)
    assert path_comparison["registry_real"] == path_comparison["unified_real"]
    assert path_comparison["only_in_registry"] == []
    assert path_comparison["only_in_unified"] == []
    assert target_slug in path_comparison["attribute_mismatches"]
    assert path_comparison["attributes_consistent"] is False
    assert path_comparison["consistent"] is False

    original_build_entry = capability_service._build_entry

    def _execution_tampered_build_entry(**kwargs):
        entry = original_build_entry(**kwargs)
        if not entry.virtual and entry.id == target_slug:
            return replace(entry, execution_type="tampered_executor")
        return entry

    with monkeypatch.context() as patch:
        patch.setattr(
            capability_service, "_build_entry", _execution_tampered_build_entry
        )
        execution_comparison = await compare_catalog_views(db_session)
    assert execution_comparison["registry_real"] == execution_comparison["unified_real"]
    assert target_slug in execution_comparison["attribute_mismatches"]
    assert execution_comparison["attributes_consistent"] is False
    assert execution_comparison["consistent"] is False

    original_catalog_builder = agent_context.build_tool_catalog

    async def _catalog_missing_executable(db):
        items = await original_catalog_builder(db)
        return [item for item in items if item.get("slug") != target_slug]

    with monkeypatch.context() as patch:
        patch.setattr(
            agent_context, "build_tool_catalog", _catalog_missing_executable
        )
        catalog_comparison = await compare_catalog_views(db_session)
    assert catalog_comparison["missing_from_tool_catalog"] == [target_slug]
    assert catalog_comparison["catalog_consistent"] is False
    assert catalog_comparison["consistent"] is False
    assert catalog_comparison["only_in_tool_catalog"] == ["dev06-no-capability-tool"]


@pytest.mark.asyncio
async def test_real_tool_version_virtual_disambiguated_from_virtual_capability(
    tool_env: SimpleNamespace, db_session: AsyncSession
) -> None:
    virtual_id = VIRTUAL_IDS[0]
    escaped_version = f"{REAL_TOOL_VERSION_PREFIX}{VIRTUAL_CAPABILITY_VERSION}"
    await _create_tool(
        db_session,
        tool_env.owner,
        slug=virtual_id,
        name="同名真实工具",
        version="virtual",
        config=_agent_config(capability="admet_prediction"),
    )
    await _create_tool(
        db_session,
        tool_env.owner,
        slug="dev06-real-virtual-version-tool",
        name="保留字版本真实工具",
        version="virtual",
        config=_agent_config(capability="admet_prediction"),
    )

    entries = await discover_capabilities(db_session)
    same_id = [entry for entry in entries if entry.id == virtual_id]
    assert len(same_id) == 2
    real_same = [entry for entry in same_id if not entry.virtual]
    virtual_same = [entry for entry in same_id if entry.virtual]
    assert len(real_same) == 1
    assert real_same[0].version == escaped_version == "real:virtual"
    assert real_same[0].execution_type != EXECUTION_TYPE_VIRTUAL
    assert len(virtual_same) == 1
    assert virtual_same[0].version == VIRTUAL_CAPABILITY_VERSION == "virtual"
    assert virtual_same[0].execution_type == EXECUTION_TYPE_VIRTUAL

    other_real = [
        entry for entry in entries if entry.id == "dev06-real-virtual-version-tool"
    ]
    assert len(other_real) == 1
    assert other_real[0].version == escaped_version
    assert other_real[0].virtual is False
    assert other_real[0].execution_type != EXECUTION_TYPE_VIRTUAL

    items = (await list_capabilities(db_session, q=virtual_id))["items"]
    pairs = [(item["id"], item["version"]) for item in items]
    assert pairs == [(virtual_id, escaped_version), (virtual_id, "virtual")]
    assert len(set(pairs)) == len(pairs) == 2
    assert {entry.id for entry in entries}.isdisjoint(UNAVAILABLE_TOOL_SLUGS)

    context = await minimal_capability_context(db_session)
    same_context = [item for item in context if item["id"] == virtual_id]
    assert len(same_context) == 2
    assert {(item["version"], item["virtual"]) for item in same_context} == {
        (escaped_version, False),
        ("virtual", True),
    }

    comparison = await compare_catalog_views(db_session)
    assert comparison["consistent"] is True, comparison
    assert comparison["version_mismatches"] == []
    assert comparison["invariant_violations"] == []
    assert comparison["attribute_mismatches"] == []
