"""A16 静态签名技能清单 / 权限过滤 / 依赖固定 / 撤销测试。

覆盖：
- 清单：内置清单全部验签有效、依赖全部固定版本；篡改字段、缺签名、未固定依赖、
  结构非法、重复 skill_ref 的条目 fail closed 并暴露诊断；YAML 无公网地址/密钥；
  清单路径缺失/损坏安全降级为空；``RESEARCH_SKILLS_MANIFEST_PATH`` 覆盖路径。
- 权限过滤：viewer/runner/editor/owner/admin 可见集合不同；不可见项不出现、
  不占分页偏移与计数；``allowed_roles="*"`` 对所有项目成员可见。
- 分页/q/非法参数：q 对 skill_ref/summary 不区分大小写过滤；cursor/limit 确定性
  分页；超长/非 ASCII/越界/空白绕过统一 422；非法分页在校验前不触发任何 SQL。
- 依赖固定与撤销：依赖精确匹配 available/unavailable；缺依赖/版本不符拒绝执行；
  revoked 技能列表可标识且 resolve/assert 阻止新执行；环境变量覆盖模拟撤销；
  多次调用结果确定。
- API 契约：``GET /campaigns/{c}/skills`` 字段严格、统一信封、权限与跨项目隔离。
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
import pytest_asyncio
import yaml
from fastapi import Header, HTTPException
from sqlalchemy import event, text, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from app.auth.dependencies import get_current_user
from app.auth.jwt_handler import create_access_token
from app.common.exceptions import ValidationException
from app.config import settings
from app.database.base import Base
from app.database.session import get_db
from app.main import app
from app.models.campaigns import Campaign
from app.models.projects import Organization, Project, ProjectMember
from app.models.tools import Tool, ToolStatus, ToolVersion
from app.models.users import User, UserRole, UserStatus
from app.services.campaigns import skills as skill_service
from app.services.campaigns.skills import (
    DEFAULT_SKILL_LIMIT,
    DEFAULT_SKILLS_MANIFEST_PATH,
    MAX_SKILL_CURSOR,
    MAX_SKILL_LIMIT,
    REASON_REQUIREMENTS_NOT_SATISFIED,
    REASON_REVOKED,
    REASON_ROLE_NOT_ALLOWED,
    REASON_SKILL_NOT_FOUND,
    SKILL_PROJECTION_AVAILABLE,
    SKILL_PROJECTION_REVOKED,
    SKILL_PROJECTION_UNAVAILABLE,
    SKILLS_MANIFEST_ENV_VAR,
    SkillExecutionBlocked,
    assert_skill_executable,
    compute_skill_signature,
    filter_visible_skills,
    is_pinned_requirement,
    is_skill_executable,
    list_campaign_skills,
    load_signed_skills,
    parse_requirement,
    parse_skill_cursor,
    parse_skill_limit,
    resolve_skill_for_execution,
)

OWNER_TOKEN = "owner-token"
VIEWER_TOKEN = "viewer-token"
EDITOR_TOKEN = "editor-token"
RUNNER_TOKEN = "runner-token"
ADMIN_TOKEN = "admin-token"
OUTSIDER_TOKEN = "outsider-token"

VIRTUAL_RDKIT = "capability:builtin-rdkit-properties@virtual"


# ---------------------------------------------------------------------------
# 测试数据构造工具
# ---------------------------------------------------------------------------


def _signed(entry: dict[str, Any]) -> dict[str, Any]:
    entry = dict(entry)
    entry["signature"] = compute_skill_signature(entry)
    return entry


def _skill(
    skill_ref: str,
    *,
    summary: str | None = None,
    roles: Any = ("*",),
    requirements: list[str] | None = None,
    state: str = "active",
    name: str = "测试技能",
) -> dict[str, Any]:
    return _signed(
        {
            "skill_ref": skill_ref,
            "name": name,
            "summary": summary or f"{skill_ref} 摘要",
            "allowed_roles": list(roles) if not isinstance(roles, str) else roles,
            "requirements": [VIRTUAL_RDKIT] if requirements is None else requirements,
            "state": state,
        }
    )


def _write_manifest(
    path: Path, skills: list[dict[str, Any]], *, version: Any = "1.0"
) -> Path:
    document: dict[str, Any] = {"skills": skills}
    if version is not None:
        document["version"] = version
    path.write_text(
        yaml.safe_dump(document, allow_unicode=True, sort_keys=False),
        encoding="utf-8",
    )
    return path


def _load_raw_manifest() -> dict[str, Any]:
    return yaml.safe_load(DEFAULT_SKILLS_MANIFEST_PATH.read_text(encoding="utf-8"))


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
        "runner": await _create_user(db_session, "runner@example.com", "runner"),
        "admin": await _create_user(
            db_session, "admin@example.com", "admin", role=UserRole.ADMIN.value
        ),
        "outsider": await _create_user(db_session, "outsider@example.com", "outsider"),
    }


async def _seed_project(
    db: AsyncSession,
    users: dict[str, User],
    *,
    name: str,
    slug: str,
    members: tuple[str, ...] = ("owner", "viewer", "editor", "runner"),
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
                project_id=str(project.id), user_id=str(users[key].id), role=key
            )
            for key in members
        ]
    )
    await db.commit()
    return project


@pytest_asyncio.fixture
async def project_env(
    db_session: AsyncSession, users: dict[str, User]
) -> SimpleNamespace:
    project = await _seed_project(db_session, users, name="RIPK1 研究项目", slug="research")
    other = await _seed_project(
        db_session, users, name="其他项目", slug="other", members=("owner",)
    )
    # admin 不是项目成员：仍应可见全部技能。
    campaign = Campaign(
        project_id=str(project.id),
        owner_id=str(users["owner"].id),
        status="draft",
        current_revision=1,
        event_seq=0,
    )
    other_campaign = Campaign(
        project_id=str(other.id),
        owner_id=str(users["owner"].id),
        status="draft",
        current_revision=1,
        event_seq=0,
    )
    db_session.add_all([campaign, other_campaign])
    await db_session.commit()
    await db_session.refresh(campaign)
    await db_session.refresh(other_campaign)
    return SimpleNamespace(
        project_id=str(project.id),
        other_project_id=str(other.id),
        campaign_id=str(campaign.id),
        other_campaign_id=str(other_campaign.id),
        users=users,
    )


@pytest_asyncio.fixture
async def api_client(db_session: AsyncSession, users: dict[str, User]):
    async def override_get_db():
        yield db_session

    token_to_user = {
        OWNER_TOKEN: users["owner"],
        VIEWER_TOKEN: users["viewer"],
        EDITOR_TOKEN: users["editor"],
        RUNNER_TOKEN: users["runner"],
        ADMIN_TOKEN: users["admin"],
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
        transport=transport, base_url="http://testserver"
    ) as client:
        yield client
    app.dependency_overrides.clear()


@pytest_asyncio.fixture
async def real_auth_client(db_session: AsyncSession):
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


@pytest.fixture(autouse=True)
def _clean_manifest_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(SKILLS_MANIFEST_ENV_VAR, raising=False)


@pytest.fixture
def research_mode_enabled(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "AIDD_RESEARCH_MODE_ENABLED", True, raising=False)


@pytest.fixture
def research_mode_disabled(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "AIDD_RESEARCH_MODE_ENABLED", False, raising=False)
    monkeypatch.setattr(settings, "AIDD_ROLLOUT_USER_EMAILS", [], raising=False)
    monkeypatch.setattr(settings, "AIDD_ROLLOUT_USER_IDS", [], raising=False)


def _headers(token: str = OWNER_TOKEN) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _real_access_token(user: User) -> str:
    return create_access_token(
        str(user.id),
        email=user.email,
        role=user.role,
        username=user.username,
    )


async def _create_real_tool(
    db: AsyncSession,
    owner: User,
    *,
    slug: str,
    version: str = "2.1.0",
) -> Tool:
    tool = Tool(
        owner_id=str(owner.id),
        name=slug,
        slug=slug,
        status=ToolStatus.PUBLISHED.value,
        is_public=True,
    )
    db.add(tool)
    await db.flush()
    version_row = ToolVersion(
        tool_id=tool.id,
        version=version,
        config={"type": "python_script"},
        is_active=True,
        deprecated=False,
    )
    db.add(version_row)
    await db.flush()
    tool.current_version_id = version_row.id
    await db.commit()
    await db.refresh(tool)
    return tool


# ---------------------------------------------------------------------------
# 清单与签名
# ---------------------------------------------------------------------------


def test_builtin_manifest_signatures_valid_and_offline_clean() -> None:
    result = load_signed_skills()
    assert len(result.skills) >= 4
    assert result.diagnostics == ()
    refs = [skill.skill_ref for skill in result.skills]
    assert refs == sorted(refs)
    assert len(set(refs)) == len(refs)
    assert any(skill.state == "revoked" for skill in result.skills)
    assert any(
        "*" not in skill.allowed_roles and len(skill.allowed_roles) > 0
        for skill in result.skills
    )

    raw_document = _load_raw_manifest()
    raw_by_ref = {item["skill_ref"]: item for item in raw_document["skills"]}
    for skill in result.skills:
        raw = raw_by_ref[skill.skill_ref]
        assert raw["signature"] == compute_skill_signature(raw)
        assert len(skill.requirements) >= 1
        for requirement in skill.requirements:
            assert is_pinned_requirement(requirement)
            assert parse_requirement(requirement) is not None
            assert "@" in requirement

    text = DEFAULT_SKILLS_MANIFEST_PATH.read_text(encoding="utf-8")
    assert "http://" not in text and "https://" not in text
    lowered = text.lower()
    for forbidden in ("api_key", "apikey", "password", "secret", "bearer ", "{{"):
        assert forbidden not in lowered


def test_tampering_any_field_breaks_signature(tmp_path: Path) -> None:
    raw_skills = _load_raw_manifest()["skills"]
    mutations: list[tuple[str, Any]] = [
        ("summary", "被篡改的摘要"),
        ("name", "被篡改的名称"),
        ("allowed_roles", ["owner"]),
        ("requirements", []),
        ("state", "revoked"),
        ("skill_ref", "tampered-skill@9.9.9"),
    ]
    for field, new_value in mutations:
        tampered = [dict(item) for item in raw_skills]
        tampered[0][field] = new_value
        path = _write_manifest(tmp_path / f"tamper-{field}.yaml", tampered)
        result = load_signed_skills(path)
        reasons = {diag.reason for diag in result.diagnostics}
        assert "signature_mismatch" in reasons, (field, result.diagnostics)
        assert tampered[0]["skill_ref"] not in {
            skill.skill_ref for skill in result.skills
        }
        # 篡改条目经环境变量覆盖后同样不可执行。
        assert not is_skill_executable(
            tampered[0]["skill_ref"],
            manifest_path=path,
            project_role="admin",
            available_capabilities=[
                {"id": "builtin-rdkit-properties", "version": "virtual", "virtual": True}
            ],
        )


def test_fail_closed_invalid_entries_and_diagnostics(tmp_path: Path) -> None:
    good = _skill("good-skill@1.0.0", roles=["*"], requirements=[VIRTUAL_RDKIT])
    good_resolver = resolve_skill_for_execution(
        "good-skill@1.0.0",
        manifest_path=_write_manifest(tmp_path / "base.yaml", [good]),
        available_capabilities=[
            {"id": "builtin-rdkit-properties", "version": "virtual", "virtual": True}
        ],
    )
    assert good_resolver.executable is True

    unpinned_missing = _signed(
        {
            "skill_ref": "unpinned-missing@1.0.0",
            "name": "x",
            "summary": "x",
            "allowed_roles": ["*"],
            "requirements": ["capability:builtin-rdkit-properties"],
            "state": "active",
        }
    )
    unpinned_wildcard = _signed(
        {
            "skill_ref": "unpinned-wildcard@1.0.0",
            "name": "x",
            "summary": "x",
            "allowed_roles": ["*"],
            "requirements": ["capability:builtin-rdkit-properties@*"],
            "state": "active",
        }
    )
    unpinned_latest = _signed(
        {
            "skill_ref": "unpinned-latest@1.0.0",
            "name": "x",
            "summary": "x",
            "allowed_roles": ["*"],
            "requirements": ["tool:autodock-vina-docking@latest"],
            "state": "active",
        }
    )
    empty_requirement = _signed(
        {
            "skill_ref": "empty-req@1.0.0",
            "name": "x",
            "summary": "x",
            "allowed_roles": ["*"],
            "requirements": [""],
            "state": "active",
        }
    )
    missing_signature = {
        "skill_ref": "missing-signature@1.0.0",
        "name": "x",
        "summary": "x",
        "allowed_roles": ["*"],
        "requirements": [VIRTUAL_RDKIT],
        "state": "active",
    }
    bad_signature = _signed(
        {
            "skill_ref": "bad-signature@1.0.0",
            "name": "x",
            "summary": "x",
            "allowed_roles": ["*"],
            "requirements": [VIRTUAL_RDKIT],
            "state": "active",
        }
    )
    bad_signature["signature"] = "sha256:" + "0" * 64
    bad_roles = _signed(
        {
            "skill_ref": "bad-role@1.0.0",
            "name": "x",
            "summary": "x",
            "allowed_roles": ["guest"],
            "requirements": [VIRTUAL_RDKIT],
            "state": "active",
        }
    )
    bad_state = _signed(
        {
            "skill_ref": "bad-state@1.0.0",
            "name": "x",
            "summary": "x",
            "allowed_roles": ["*"],
            "requirements": [VIRTUAL_RDKIT],
            "state": "draft",
        }
    )
    bad_ref = _signed(
        {
            "skill_ref": "not a ref",
            "name": "x",
            "summary": "x",
            "allowed_roles": ["*"],
            "requirements": [VIRTUAL_RDKIT],
            "state": "active",
        }
    )
    duplicate_a = _skill("dup@1.0.0")
    duplicate_b = _skill("dup@1.0.0")
    path = _write_manifest(
        tmp_path / "broken-entries.yaml",
        [
            good,
            unpinned_missing,
            unpinned_wildcard,
            unpinned_latest,
            empty_requirement,
            missing_signature,
            bad_signature,
            bad_roles,
            bad_state,
            bad_ref,
            duplicate_a,
            duplicate_b,
            "not-a-mapping",
        ],
    )
    result = load_signed_skills(path)
    assert [skill.skill_ref for skill in result.skills] == ["good-skill@1.0.0"]
    reasons_by_ref: dict[str, set[str]] = {}
    for diag in result.diagnostics:
        reasons_by_ref.setdefault(diag.skill_ref, set()).add(diag.reason)
    for ref in (
        "unpinned-missing@1.0.0",
        "unpinned-wildcard@1.0.0",
        "unpinned-latest@1.0.0",
        "empty-req@1.0.0",
    ):
        assert reasons_by_ref[ref] == {"unpinned_requirement"}, ref
    assert reasons_by_ref["missing-signature@1.0.0"] == {"missing_signature"}
    assert reasons_by_ref["bad-signature@1.0.0"] == {"signature_mismatch"}
    assert reasons_by_ref["bad-role@1.0.0"] == {"invalid_allowed_roles"}
    assert reasons_by_ref["bad-state@1.0.0"] == {"invalid_state"}
    assert reasons_by_ref["not a ref"] == {"invalid_skill_ref"}
    assert reasons_by_ref["dup@1.0.0"] == {"duplicate_skill_ref"}
    assert any(
        diag.reason == "invalid_entry" for diag in result.diagnostics
    )

    # 被隔离条目全部不可执行（fail closed），即使依赖可用。
    capabilities = [
        {"id": "builtin-rdkit-properties", "version": "virtual", "virtual": True},
        {"id": "autodock-vina-docking", "version": "latest", "virtual": False},
    ]
    for ref in (
        "unpinned-missing@1.0.0",
        "unpinned-wildcard@1.0.0",
        "unpinned-latest@1.0.0",
        "empty-req@1.0.0",
        "missing-signature@1.0.0",
        "bad-signature@1.0.0",
        "bad-role@1.0.0",
        "bad-state@1.0.0",
        "dup@1.0.0",
    ):
        decision = resolve_skill_for_execution(
            ref,
            manifest_path=path,
            project_role="admin",
            available_capabilities=capabilities,
        )
        assert decision.executable is False, ref
        assert decision.reason == REASON_SKILL_NOT_FOUND


def test_missing_or_corrupt_manifest_degrades_safely(tmp_path: Path) -> None:
    missing = load_signed_skills(tmp_path / "no-such.yaml")
    assert missing.skills == ()
    assert missing.diagnostics[0].reason == "manifest_unreadable"

    broken_path = tmp_path / "broken.yaml"
    broken_path.write_text("skills: [unclosed", encoding="utf-8")
    broken = load_signed_skills(broken_path)
    assert broken.skills == ()
    assert broken.diagnostics[0].reason == "manifest_invalid"

    no_version = _write_manifest(tmp_path / "no-version.yaml", [_skill("x@1.0.0")], version=None)
    assert load_signed_skills(no_version).skills == ()
    not_mapping = tmp_path / "list.yaml"
    not_mapping.write_text("- just\n- a\n- list\n", encoding="utf-8")
    assert load_signed_skills(not_mapping).diagnostics[0].reason == "manifest_invalid"


# ---------------------------------------------------------------------------
# 权限过滤与不可见项不计数
# ---------------------------------------------------------------------------


def _role_manifest(tmp_path: Path) -> Path:
    skills = [
        _skill("a@1.0.0", roles=["*"]),
        _skill("b@1.0.0", roles=["editor", "owner"]),
        _skill("c@1.0.0", roles=["viewer"]),
        _skill("d@1.0.0", roles=["*"], state="revoked"),
        _skill("e@1.0.0", roles=["owner"]),
        _skill("f@1.0.0", roles=["*"]),
        _skill("g@1.0.0", roles=["runner"]),
    ]
    return _write_manifest(tmp_path / "roles.yaml", skills)


def test_visible_skills_differ_by_role_and_admin_sees_all(tmp_path: Path) -> None:
    manifest = _role_manifest(tmp_path)
    loaded = load_signed_skills(manifest).skills
    expected = {
        "viewer": ["a@1.0.0", "c@1.0.0", "d@1.0.0", "f@1.0.0"],
        "runner": ["a@1.0.0", "d@1.0.0", "f@1.0.0", "g@1.0.0"],
        "editor": ["a@1.0.0", "b@1.0.0", "d@1.0.0", "f@1.0.0"],
        "owner": [
            "a@1.0.0",
            "b@1.0.0",
            "d@1.0.0",
            "e@1.0.0",
            "f@1.0.0",
        ],
        "admin": [
            "a@1.0.0",
            "b@1.0.0",
            "c@1.0.0",
            "d@1.0.0",
            "e@1.0.0",
            "f@1.0.0",
            "g@1.0.0",
        ],
        "": ["a@1.0.0", "d@1.0.0", "f@1.0.0"],
    }
    for role, refs in expected.items():
        visible = filter_visible_skills(loaded, project_role=role)
        assert [item.skill_ref for item in visible] == refs, role

    # allowed_roles 为标量 "*" 与列表 ["*"] 等价。
    scalar_all = load_signed_skills(
        _write_manifest(tmp_path / "scalar.yaml", [_skill("s@1.0.0", roles="*")])
    )
    assert scalar_all.diagnostics == ()
    assert filter_visible_skills(scalar_all.skills, project_role="viewer")


@pytest.mark.asyncio
async def test_invisible_skills_do_not_occupy_pagination_or_counts(
    tmp_path: Path,
) -> None:
    manifest = _role_manifest(tmp_path)
    capabilities = [
        {"id": "builtin-rdkit-properties", "version": "virtual", "virtual": True}
    ]
    viewer_expected = ["a@1.0.0", "c@1.0.0", "d@1.0.0", "f@1.0.0"]
    collected: list[str] = []
    cursor = 0
    while True:
        page = await list_campaign_skills(
            None,
            "campaign-any",
            project_role="viewer",
            manifest_path=manifest,
            available_capabilities=capabilities,
            cursor=str(cursor),
            limit="2",
        )
        refs = [item["skill_ref"] for item in page["items"]]
        if not refs:
            break
        collected.extend(refs)
        assert len(refs) <= 2
        cursor += 2
    assert collected == viewer_expected
    # 不可见 b/e/g 不出现；cursor 到达可见集长度后即为空（不因隐藏项产生空位偏移）。
    beyond = await list_campaign_skills(
        None,
        "campaign-any",
        project_role="viewer",
        manifest_path=manifest,
        available_capabilities=capabilities,
        cursor=str(len(viewer_expected)),
    )
    assert beyond == {"items": []}
    only_visible_page = await list_campaign_skills(
        None,
        "campaign-any",
        project_role="viewer",
        manifest_path=manifest,
        available_capabilities=capabilities,
        cursor="0",
        limit="3",
    )
    assert [item["skill_ref"] for item in only_visible_page["items"]] == [
        "a@1.0.0",
        "c@1.0.0",
        "d@1.0.0",
    ]
    # 不可见项即使命中 q 也不泄露。
    hidden_q = await list_campaign_skills(
        None,
        "campaign-any",
        project_role="viewer",
        manifest_path=manifest,
        available_capabilities=capabilities,
        q="b@1.0.0",
    )
    assert hidden_q == {"items": []}
    editor_all = await list_campaign_skills(
        None,
        "campaign-any",
        project_role="editor",
        manifest_path=manifest,
        available_capabilities=capabilities,
        limit="100",
    )
    assert [item["skill_ref"] for item in editor_all["items"]] == [
        "a@1.0.0",
        "b@1.0.0",
        "d@1.0.0",
        "f@1.0.0",
    ]


# ---------------------------------------------------------------------------
# 分页 / q / 非法参数
# ---------------------------------------------------------------------------


def test_pagination_parsers_and_invalid_values() -> None:
    assert parse_skill_cursor(None) == 0
    assert parse_skill_limit(None) == DEFAULT_SKILL_LIMIT == 50
    assert parse_skill_limit("1") == 1
    assert parse_skill_limit("100") == MAX_SKILL_LIMIT == 100
    assert parse_skill_cursor(" 12 ") == 12
    assert parse_skill_cursor(str(MAX_SKILL_CURSOR)) == MAX_SKILL_CURSOR

    for bad_cursor in (
        "abc",
        "-1",
        "1.5",
        "",
        "²",
        "１２",
        "١٢",
        "1e3",
        str(MAX_SKILL_CURSOR + 1),
        "9" * 5000,
        " " * 5000 + "1",
        "1" + " " * 5000,
        "0" * 33,
    ):
        with pytest.raises(ValidationException):
            parse_skill_cursor(bad_cursor)
    for bad_limit in (
        "abc",
        "0",
        "-1",
        "101",
        "1.5",
        "",
        "²",
        "１２",
        "9" * 5000,
        " " * 5000 + "1",
        "1" + " " * 5000,
        "0" * 33,
    ):
        with pytest.raises(ValidationException):
            parse_skill_limit(bad_limit)


@pytest.mark.asyncio
async def test_q_filter_and_pagination_deterministic(tmp_path: Path) -> None:
    manifest = _write_manifest(
        tmp_path / "q.yaml",
        [
            _skill("alpha-check@1.0.0", summary="证据核查流程"),
            _skill("beta-compare@1.0.0", summary="候选比较流程"),
            _skill("gamma-summary@1.0.0", summary="Evidence 汇总"),
        ],
    )
    capabilities = [
        {"id": "builtin-rdkit-properties", "version": "virtual", "virtual": True}
    ]
    by_ref = await list_campaign_skills(
        None,
        "c",
        project_role="viewer",
        manifest_path=manifest,
        available_capabilities=capabilities,
        q="ALPHA",
    )
    assert [item["skill_ref"] for item in by_ref["items"]] == ["alpha-check@1.0.0"]
    by_summary = await list_campaign_skills(
        None,
        "c",
        project_role="viewer",
        manifest_path=manifest,
        available_capabilities=capabilities,
        q="evidence",
    )
    assert [item["skill_ref"] for item in by_summary["items"]] == [
        "gamma-summary@1.0.0"
    ]
    by_chinese = await list_campaign_skills(
        None,
        "c",
        project_role="viewer",
        manifest_path=manifest,
        available_capabilities=capabilities,
        q="候选",
    )
    assert [item["skill_ref"] for item in by_chinese["items"]] == [
        "beta-compare@1.0.0"
    ]
    none_match = await list_campaign_skills(
        None,
        "c",
        project_role="viewer",
        manifest_path=manifest,
        available_capabilities=capabilities,
        q="不存在",
    )
    assert none_match == {"items": []}

    page_one = await list_campaign_skills(
        None,
        "c",
        project_role="viewer",
        manifest_path=manifest,
        available_capabilities=capabilities,
        cursor="0",
        limit="2",
    )
    page_two = await list_campaign_skills(
        None,
        "c",
        project_role="viewer",
        manifest_path=manifest,
        available_capabilities=capabilities,
        cursor="2",
        limit="2",
    )
    assert [item["skill_ref"] for item in page_one["items"]] == [
        "alpha-check@1.0.0",
        "beta-compare@1.0.0",
    ]
    assert [item["skill_ref"] for item in page_two["items"]] == [
        "gamma-summary@1.0.0"
    ]
    repeated = await list_campaign_skills(
        None,
        "c",
        project_role="viewer",
        manifest_path=manifest,
        available_capabilities=capabilities,
        cursor="2",
        limit="2",
    )
    assert repeated == page_two


# ---------------------------------------------------------------------------
# 依赖固定与撤销
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_dependency_pinning_available_unavailable_and_role(tmp_path: Path) -> None:
    skills = [
        _skill(
            "needs-cap@1.0.0",
            roles=["*"],
            requirements=[VIRTUAL_RDKIT],
        ),
        _skill(
            "needs-tool@1.0.0",
            roles=["*"],
            requirements=["tool:autodock-vina-docking@2.1.0"],
        ),
        _skill(
            "editor-only@1.0.0",
            roles=["editor"],
            requirements=[VIRTUAL_RDKIT],
        ),
    ]
    manifest = _write_manifest(tmp_path / "deps.yaml", skills)

    matching = [
        {"id": "builtin-rdkit-properties", "version": "virtual", "virtual": True},
        {"id": "autodock-vina-docking", "version": "2.1.0", "virtual": False},
    ]
    for ref in ("needs-cap@1.0.0", "needs-tool@1.0.0"):
        decision = resolve_skill_for_execution(
            ref,
            manifest_path=manifest,
            project_role="viewer",
            available_capabilities=matching,
        )
        assert decision.executable is True, (ref, decision)
        assert decision.reason == "ok"
        assert decision.state == SKILL_PROJECTION_AVAILABLE
        assert assert_skill_executable(
            ref,
            manifest_path=manifest,
            project_role="viewer",
            available_capabilities=matching,
        ).skill_ref == ref
        assert is_skill_executable(
            ref,
            manifest_path=manifest,
            project_role="viewer",
            available_capabilities=matching,
        )

    # 依赖版本不符 / 缺失 -> unavailable + 执行拒绝。
    wrong_version = [
        {"id": "builtin-rdkit-properties", "version": "virtual2", "virtual": True},
        {"id": "autodock-vina-docking", "version": "2.2.0", "virtual": False},
    ]
    for ref in ("needs-cap@1.0.0", "needs-tool@1.0.0"):
        decision = resolve_skill_for_execution(
            ref,
            manifest_path=manifest,
            project_role="viewer",
            available_capabilities=wrong_version,
        )
        assert decision.executable is False
        assert decision.reason == REASON_REQUIREMENTS_NOT_SATISFIED
        assert decision.state == SKILL_PROJECTION_UNAVAILABLE
        assert decision.missing_requirements
        with pytest.raises(SkillExecutionBlocked) as exc:
            assert_skill_executable(
                ref,
                manifest_path=manifest,
                project_role="viewer",
                available_capabilities=wrong_version,
            )
        assert exc.value.reason == REASON_REQUIREMENTS_NOT_SATISFIED
        assert is_skill_executable(
            ref,
            manifest_path=manifest,
            project_role="viewer",
            available_capabilities=wrong_version,
        ) is False

    # tool 依赖要求真实工具（非 virtual）条目；同名 virtual 条目不匹配 tool: 形式。
    virtual_tool_only = [
        {"id": "autodock-vina-docking", "version": "2.1.0", "virtual": True},
        {"id": "builtin-rdkit-properties", "version": "virtual", "virtual": True},
    ]
    tool_decision = resolve_skill_for_execution(
        "needs-tool@1.0.0",
        manifest_path=manifest,
        project_role="viewer",
        available_capabilities=virtual_tool_only,
    )
    assert tool_decision.executable is False
    assert tool_decision.reason == REASON_REQUIREMENTS_NOT_SATISFIED

    # 角色不可见 -> 拒绝执行。
    role_decision = resolve_skill_for_execution(
        "editor-only@1.0.0",
        manifest_path=manifest,
        project_role="viewer",
        available_capabilities=matching,
    )
    assert role_decision.executable is False
    assert role_decision.reason == REASON_ROLE_NOT_ALLOWED
    assert resolve_skill_for_execution(
        "editor-only@1.0.0",
        manifest_path=manifest,
        project_role="editor",
        available_capabilities=matching,
    ).executable is True

    # list 状态投影：available / unavailable。
    listed = await list_campaign_skills(
        None,
        "c",
        project_role="viewer",
        manifest_path=manifest,
        available_capabilities=wrong_version,
        limit="100",
    )
    states = {item["skill_ref"]: item["state"] for item in listed["items"]}
    assert states == {
        "needs-cap@1.0.0": SKILL_PROJECTION_UNAVAILABLE,
        "needs-tool@1.0.0": SKILL_PROJECTION_UNAVAILABLE,
    }
    listed_ok = await list_campaign_skills(
        None,
        "c",
        project_role="viewer",
        manifest_path=manifest,
        available_capabilities=matching,
        limit="100",
    )
    assert {item["state"] for item in listed_ok["items"]} == {
        SKILL_PROJECTION_AVAILABLE
    }


@pytest.mark.asyncio
async def test_revoked_skill_listed_but_blocks_new_execution_and_env_override(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    active_path = _write_manifest(
        tmp_path / "active.yaml",
        [
            _skill(
                "evolve-skill@1.0.0",
                roles=["*"],
                requirements=[VIRTUAL_RDKIT],
                state="active",
            )
        ],
    )
    revoked_path = _write_manifest(
        tmp_path / "revoked.yaml",
        [
            _skill(
                "evolve-skill@1.0.0",
                roles=["*"],
                requirements=[VIRTUAL_RDKIT],
                state="revoked",
            )
        ],
    )
    capabilities = [
        {"id": "builtin-rdkit-properties", "version": "virtual", "virtual": True}
    ]

    monkeypatch.setenv(SKILLS_MANIFEST_ENV_VAR, str(active_path))
    assert skill_service.skills_manifest_path() == active_path
    before = await list_campaign_skills(
        None,
        "c",
        project_role="viewer",
        available_capabilities=capabilities,
    )
    assert before["items"][0]["state"] == SKILL_PROJECTION_AVAILABLE
    assert is_skill_executable(
        "evolve-skill@1.0.0",
        project_role="viewer",
        available_capabilities=capabilities,
    )

    # 环境变量指向撤销后的清单：新解析立即阻断，即使此前可见/已加载。
    monkeypatch.setenv(SKILLS_MANIFEST_ENV_VAR, str(revoked_path))
    after = await list_campaign_skills(
        None,
        "c",
        project_role="viewer",
        available_capabilities=capabilities,
    )
    assert after["items"][0]["state"] == SKILL_PROJECTION_REVOKED
    decision = resolve_skill_for_execution(
        "evolve-skill@1.0.0",
        project_role="viewer",
        available_capabilities=capabilities,
    )
    assert decision.executable is False
    assert decision.reason == REASON_REVOKED
    assert decision.state == SKILL_PROJECTION_REVOKED
    assert is_skill_executable(
        "evolve-skill@1.0.0",
        project_role="viewer",
        available_capabilities=capabilities,
    ) is False
    with pytest.raises(SkillExecutionBlocked) as exc:
        assert_skill_executable(
            "evolve-skill@1.0.0",
            project_role="viewer",
            available_capabilities=capabilities,
        )
    assert exc.value.reason == REASON_REVOKED
    # 多次调用确定性。
    assert resolve_skill_for_execution(
        "evolve-skill@1.0.0",
        project_role="viewer",
        available_capabilities=capabilities,
    ) == decision


@pytest.mark.asyncio
async def test_stale_skills_snapshot_cannot_bypass_current_manifest_checks(
    tmp_path: Path,
) -> None:
    """旧 skills 快照只是提示：当前清单撤销/篡改/不可用时必须 fail closed。"""
    manifest = _write_manifest(
        tmp_path / "changing.yaml",
        [
            _skill(
                "snapshot-skill@1.0.0",
                roles=["*"],
                requirements=[VIRTUAL_RDKIT],
                state="active",
            )
        ],
    )
    capabilities = [
        {"id": "builtin-rdkit-properties", "version": "virtual", "virtual": True}
    ]
    stale_snapshot = load_signed_skills(manifest).skills
    assert stale_snapshot

    # 正常未变更：快照与当前清单一致，仍可执行。
    unchanged = resolve_skill_for_execution(
        "snapshot-skill@1.0.0",
        project_role="viewer",
        available_capabilities=capabilities,
        skills=stale_snapshot,
        manifest_path=manifest,
    )
    assert unchanged.executable is True
    assert unchanged.reason == "ok"
    assert is_skill_executable(
        "snapshot-skill@1.0.0",
        project_role="viewer",
        available_capabilities=capabilities,
        skills=stale_snapshot,
        manifest_path=manifest,
    )
    assert assert_skill_executable(
        "snapshot-skill@1.0.0",
        project_role="viewer",
        available_capabilities=capabilities,
        skills=stale_snapshot,
        manifest_path=manifest,
    ).skill_ref == "snapshot-skill@1.0.0"

    # 清单在快照加载后被撤销：旧 active 快照不得放行。
    _write_manifest(
        manifest,
        [
            _skill(
                "snapshot-skill@1.0.0",
                roles=["*"],
                requirements=[VIRTUAL_RDKIT],
                state="revoked",
            )
        ],
    )
    revoked = resolve_skill_for_execution(
        "snapshot-skill@1.0.0",
        project_role="viewer",
        available_capabilities=capabilities,
        skills=stale_snapshot,
        manifest_path=manifest,
    )
    assert revoked.executable is False
    assert revoked.reason == REASON_REVOKED
    assert revoked.state == SKILL_PROJECTION_REVOKED
    assert is_skill_executable(
        "snapshot-skill@1.0.0",
        project_role="viewer",
        available_capabilities=capabilities,
        skills=stale_snapshot,
        manifest_path=manifest,
    ) is False
    with pytest.raises(SkillExecutionBlocked) as exc:
        assert_skill_executable(
            "snapshot-skill@1.0.0",
            project_role="viewer",
            available_capabilities=capabilities,
            skills=stale_snapshot,
            manifest_path=manifest,
        )
    assert exc.value.reason == REASON_REVOKED

    # 恢复 active 但篡改签名：验签失败条目按 skill_not_found fail closed。
    tampered = _skill(
        "snapshot-skill@1.0.0",
        roles=["*"],
        requirements=[VIRTUAL_RDKIT],
        state="active",
    )
    tampered["summary"] = "被篡改的摘要"
    _write_manifest(manifest, [tampered])
    tampered_decision = resolve_skill_for_execution(
        "snapshot-skill@1.0.0",
        project_role="viewer",
        available_capabilities=capabilities,
        skills=stale_snapshot,
        manifest_path=manifest,
    )
    assert tampered_decision.executable is False
    assert tampered_decision.reason == REASON_SKILL_NOT_FOUND
    assert is_skill_executable(
        "snapshot-skill@1.0.0",
        project_role="viewer",
        available_capabilities=capabilities,
        skills=stale_snapshot,
        manifest_path=manifest,
    ) is False
    with pytest.raises(SkillExecutionBlocked) as tampered_exc:
        assert_skill_executable(
            "snapshot-skill@1.0.0",
            project_role="viewer",
            available_capabilities=capabilities,
            skills=stale_snapshot,
            manifest_path=manifest,
        )
    assert tampered_exc.value.reason == REASON_SKILL_NOT_FOUND

    # 当前清单不可用（被删除）：旧快照同样不得放行。
    manifest.unlink()
    missing_decision = resolve_skill_for_execution(
        "snapshot-skill@1.0.0",
        project_role="viewer",
        available_capabilities=capabilities,
        skills=stale_snapshot,
        manifest_path=manifest,
    )
    assert missing_decision.executable is False
    assert missing_decision.reason == REASON_SKILL_NOT_FOUND

    # 清单恢复为签名有效但内容变化（依赖/摘要不同）：与旧快照不一致仍拒绝。
    _write_manifest(
        manifest,
        [
            _skill(
                "snapshot-skill@1.0.0",
                summary="新摘要",
                roles=["*"],
                requirements=[VIRTUAL_RDKIT],
                state="active",
            )
        ],
    )
    changed_decision = resolve_skill_for_execution(
        "snapshot-skill@1.0.0",
        project_role="viewer",
        available_capabilities=capabilities,
        skills=stale_snapshot,
        manifest_path=manifest,
    )
    assert changed_decision.executable is False
    assert changed_decision.reason == REASON_SKILL_NOT_FOUND


@pytest.mark.asyncio
async def test_builtin_revoked_example_is_blocked() -> None:
    listed = await list_campaign_skills(None, "c", project_role="viewer", limit="100")
    by_ref = {item["skill_ref"]: item for item in listed["items"]}
    revoked_refs = [
        ref for ref, item in by_ref.items() if item["state"] == SKILL_PROJECTION_REVOKED
    ]
    assert revoked_refs, by_ref
    for ref in revoked_refs:
        assert is_skill_executable(ref, project_role="viewer") is False
        decision = resolve_skill_for_execution(ref, project_role="viewer")
        assert decision.reason == REASON_REVOKED


# ---------------------------------------------------------------------------
# API：GET /campaigns/{c}/skills
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_api_contract_fields_states_and_role_visibility(
    api_client: httpx.AsyncClient,
    project_env: SimpleNamespace,
    research_mode_enabled: None,
) -> None:
    url = f"/api/v1/campaigns/{project_env.campaign_id}/skills"

    viewer_response = await api_client.get(url, headers=_headers(VIEWER_TOKEN))
    assert viewer_response.status_code == 200, viewer_response.text
    payload = viewer_response.json()
    assert payload["code"] == 200
    assert set(payload) >= {"code", "message", "data", "requestId", "timestamp"}
    data = payload["data"]
    assert set(data) == {"items"}
    viewer_items = data["items"]
    viewer_refs = [item["skill_ref"] for item in viewer_items]
    assert viewer_refs == sorted(viewer_refs)
    assert "candidate-compare@1.0.0" not in viewer_refs
    assert "review-checklist@1.0.0" in viewer_refs
    for item in viewer_items:
        assert set(item) == {"skill_ref", "summary", "requirements", "state"}
        assert item["summary"]
        assert isinstance(item["requirements"], list)
        assert all(
            isinstance(req, str) and "@" in req for req in item["requirements"]
        )
        assert item["state"] in {"available", "unavailable", "revoked"}
    states = {item["skill_ref"]: item["state"] for item in viewer_items}
    assert states["evidence-check@1.0.0"] == "available"
    assert states["result-summary@1.0.0"] == "available"
    assert states["docking-review@1.0.0"] == "unavailable"
    assert states["legacy-evidence-digest@0.8.0"] == "revoked"
    # requirements 顺序稳定且为固定版本字符串。
    assert (
        next(
            item["requirements"]
            for item in viewer_items
            if item["skill_ref"] == "result-summary@1.0.0"
        )
        == [
            "capability:builtin-rdkit-properties@virtual",
            "capability:builtin-ligand-preparation@virtual",
        ]
    )

    editor_response = await api_client.get(url, headers=_headers(EDITOR_TOKEN))
    assert editor_response.status_code == 200, editor_response.text
    editor_refs = [item["skill_ref"] for item in editor_response.json()["data"]["items"]]
    assert "candidate-compare@1.0.0" in editor_refs
    assert "review-checklist@1.0.0" not in editor_refs

    owner_response = await api_client.get(url, headers=_headers(OWNER_TOKEN))
    assert owner_response.status_code == 200
    assert [
        item["skill_ref"] for item in owner_response.json()["data"]["items"]
    ] == editor_refs

    runner_response = await api_client.get(url, headers=_headers(RUNNER_TOKEN))
    assert runner_response.status_code == 200
    runner_refs = [item["skill_ref"] for item in runner_response.json()["data"]["items"]]
    assert "review-checklist@1.0.0" in runner_refs
    assert "candidate-compare@1.0.0" not in runner_refs

    # 平台管理员（非项目成员）可见全部。
    admin_response = await api_client.get(url, headers=_headers(ADMIN_TOKEN))
    assert admin_response.status_code == 200, admin_response.text
    admin_refs = [item["skill_ref"] for item in admin_response.json()["data"]["items"]]
    assert len(admin_refs) == len(load_signed_skills().skills)
    assert "candidate-compare@1.0.0" in admin_refs
    assert "review-checklist@1.0.0" in admin_refs


@pytest.mark.asyncio
async def test_api_q_pagination_and_invisible_not_counted(
    api_client: httpx.AsyncClient,
    project_env: SimpleNamespace,
    research_mode_enabled: None,
) -> None:
    url = f"/api/v1/campaigns/{project_env.campaign_id}/skills"

    q_hidden = await api_client.get(
        url, params={"q": "candidate-compare"}, headers=_headers(VIEWER_TOKEN)
    )
    assert q_hidden.status_code == 200, q_hidden.text
    assert q_hidden.json()["data"]["items"] == []

    q_visible = await api_client.get(
        url, params={"q": "汇总"}, headers=_headers(VIEWER_TOKEN)
    )
    assert q_visible.status_code == 200, q_visible.text
    assert [item["skill_ref"] for item in q_visible.json()["data"]["items"]] == [
        "result-summary@1.0.0"
    ]

    q_case = await api_client.get(
        url, params={"q": "EVIDENCE"}, headers=_headers(VIEWER_TOKEN)
    )
    assert q_case.status_code == 200
    assert [
        item["skill_ref"] for item in q_case.json()["data"]["items"]
    ] == ["evidence-check@1.0.0", "legacy-evidence-digest@0.8.0"]

    page_one = await api_client.get(
        url, params={"cursor": "0", "limit": "2"}, headers=_headers(VIEWER_TOKEN)
    )
    page_two = await api_client.get(
        url, params={"cursor": "2", "limit": "2"}, headers=_headers(VIEWER_TOKEN)
    )
    page_three = await api_client.get(
        url, params={"cursor": "4", "limit": "2"}, headers=_headers(VIEWER_TOKEN)
    )
    assert page_one.status_code == page_two.status_code == 200
    refs_one = [item["skill_ref"] for item in page_one.json()["data"]["items"]]
    refs_two = [item["skill_ref"] for item in page_two.json()["data"]["items"]]
    refs_three = [item["skill_ref"] for item in page_three.json()["data"]["items"]]
    assert len(refs_one) == 2 and len(refs_two) == 2 and len(refs_three) == 1
    assert "candidate-compare@1.0.0" not in refs_one + refs_two + refs_three
    assert len(set(refs_one + refs_two + refs_three)) == 5
    beyond = await api_client.get(
        url, params={"cursor": "5"}, headers=_headers(VIEWER_TOKEN)
    )
    assert beyond.status_code == 200
    assert beyond.json()["data"]["items"] == []
    # 编辑者看到不同集合（包含 candidate-compare，不含 review-checklist）。
    editor_page = await api_client.get(
        url, params={"cursor": "0", "limit": "10"}, headers=_headers(EDITOR_TOKEN)
    )
    assert len(editor_page.json()["data"]["items"]) == 5


@pytest.mark.asyncio
async def test_api_invalid_pagination_returns_422_and_no_sql(
    real_auth_client: httpx.AsyncClient,
    project_env: SimpleNamespace,
    research_mode_enabled: None,
    sql_statements: list[str],
) -> None:
    url = f"/api/v1/campaigns/{project_env.campaign_id}/skills"
    owner = project_env.users["owner"]
    owner_headers = _headers(_real_access_token(owner))

    bad_cases = (
        {"cursor": "abc"},
        {"cursor": "-1"},
        {"cursor": "²"},
        {"cursor": "１２"},
        {"cursor": str(MAX_SKILL_CURSOR + 1)},
        {"cursor": "9" * 5000},
        {"cursor": " " * 5000 + "1"},
        {"cursor": "1" + " " * 5000},
        {"cursor": "0" * 33},
        {"limit": "abc"},
        {"limit": "0"},
        {"limit": "101"},
        {"limit": "²"},
        {"limit": "9" * 5000},
        {"limit": " " * 5000 + "1"},
        {"limit": "1" + " " * 5000},
    )
    for params in bad_cases:
        sql_statements.clear()
        response = await real_auth_client.get(url, params=params, headers=owner_headers)
        assert response.status_code == 422, (params, response.text)
        assert sql_statements == [], (params, sql_statements)

    # 合法分页正常执行认证/查询 SQL 并返回 200。
    sql_statements.clear()
    ok = await real_auth_client.get(
        url, params={"cursor": " 0 ", "limit": " 2 "}, headers=owner_headers
    )
    assert ok.status_code == 200, ok.text
    assert len(ok.json()["data"]["items"]) == 2
    assert sql_statements, "valid request must execute auth/query SQL"
    assert any("users" in statement.lower() for statement in sql_statements)

    # 未认证携带非法分页也先 422，且不产生任何 SQL。
    sql_statements.clear()
    unauthenticated_bad = await real_auth_client.get(url, params={"limit": "101"})
    assert unauthenticated_bad.status_code == 422
    assert sql_statements == []

    # 未认证/无权限在合法分页下行为不回退。
    anonymous = await real_auth_client.get(url)
    assert anonymous.status_code == 401
    outsider = await real_auth_client.get(
        url,
        headers=_headers(_real_access_token(project_env.users["outsider"])),
    )
    assert outsider.status_code in {403, 404}


@pytest.mark.asyncio
async def test_api_permissions_isolation_and_mode_flag(
    api_client: httpx.AsyncClient,
    project_env: SimpleNamespace,
    research_mode_enabled: None,
) -> None:
    url = f"/api/v1/campaigns/{project_env.campaign_id}/skills"

    outsider = await api_client.get(url, headers=_headers(OUTSIDER_TOKEN))
    assert outsider.status_code in {403, 404}
    unauthenticated = await api_client.get(url)
    assert unauthenticated.status_code == 401
    missing = await api_client.get(
        "/api/v1/campaigns/no-such-campaign/skills", headers=_headers(OWNER_TOKEN)
    )
    assert missing.status_code == 404

    # 跨项目隔离：其他项目 Campaign 由本项目成员访问拒绝（该用户不是其他项目成员）。
    other_url = f"/api/v1/campaigns/{project_env.other_campaign_id}/skills"
    cross = await api_client.get(other_url, headers=_headers(VIEWER_TOKEN))
    assert cross.status_code in {403, 404}
    other_owner = await api_client.get(other_url, headers=_headers(OWNER_TOKEN))
    assert other_owner.status_code == 200, other_owner.text


@pytest.mark.asyncio
async def test_api_hidden_when_research_mode_disabled(
    api_client: httpx.AsyncClient,
    project_env: SimpleNamespace,
    research_mode_disabled: None,
) -> None:
    response = await api_client.get(
        f"/api/v1/campaigns/{project_env.campaign_id}/skills",
        headers=_headers(OWNER_TOKEN),
    )
    assert response.status_code == 404


@pytest.mark.asyncio
async def test_api_dependency_state_matches_real_tool_catalog(
    api_client: httpx.AsyncClient,
    db_session: AsyncSession,
    project_env: SimpleNamespace,
    research_mode_enabled: None,
) -> None:
    url = f"/api/v1/campaigns/{project_env.campaign_id}/skills"

    async def _state(ref: str) -> str:
        response = await api_client.get(url, headers=_headers(OWNER_TOKEN))
        assert response.status_code == 200, response.text
        items = {item["skill_ref"]: item for item in response.json()["data"]["items"]}
        return items[ref]["state"]

    # 初始无真实工具：依赖工具的技能 unavailable。
    assert await _state("docking-review@1.0.0") == "unavailable"

    tool = await _create_real_tool(
        db_session, project_env.users["owner"], slug="autodock-vina-docking", version="2.1.0"
    )
    # 版本精确匹配 -> available。
    assert await _state("docking-review@1.0.0") == "available"
    decision = await skill_service.resolve_skill_for_execution_async(
        db_session, "docking-review@1.0.0", project_role="owner"
    )
    assert decision.executable is True

    # 版本不符 -> unavailable 且执行拒绝。
    await db_session.execute(
        update(ToolVersion)
        .where(ToolVersion.tool_id == tool.id)
        .values(version="2.2.0")
    )
    await db_session.commit()
    assert await _state("docking-review@1.0.0") == "unavailable"
    decision_after = await skill_service.resolve_skill_for_execution_async(
        db_session, "docking-review@1.0.0", project_role="owner"
    )
    assert decision_after.executable is False
    assert decision_after.reason == REASON_REQUIREMENTS_NOT_SATISFIED


@pytest.mark.asyncio
async def test_api_custom_manifest_overrides_via_env(
    api_client: httpx.AsyncClient,
    project_env: SimpleNamespace,
    research_mode_enabled: None,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    manifest = _write_manifest(
        tmp_path / "api.yaml",
        [
            _skill(
                "custom-only@2.0.0",
                summary="自定义技能摘要",
                roles=["viewer"],
                requirements=[VIRTUAL_RDKIT],
                state="revoked",
            )
        ],
    )
    monkeypatch.setenv(SKILLS_MANIFEST_ENV_VAR, str(manifest))
    url = f"/api/v1/campaigns/{project_env.campaign_id}/skills"
    viewer = await api_client.get(url, headers=_headers(VIEWER_TOKEN))
    assert viewer.status_code == 200, viewer.text
    items = viewer.json()["data"]["items"]
    assert items == [
        {
            "skill_ref": "custom-only@2.0.0",
            "summary": "自定义技能摘要",
            "requirements": [VIRTUAL_RDKIT],
            "state": "revoked",
        }
    ]
    # 非 viewer 角色看不到 custom-only；管理员可见。
    editor = await api_client.get(url, headers=_headers(EDITOR_TOKEN))
    assert editor.status_code == 200
    assert editor.json()["data"]["items"] == []
    admin = await api_client.get(url, headers=_headers(ADMIN_TOKEN))
    assert admin.status_code == 200
    assert [item["skill_ref"] for item in admin.json()["data"]["items"]] == [
        "custom-only@2.0.0"
    ]


def test_requirement_parser_rejects_unpinned_forms() -> None:
    assert parse_requirement("capability:builtin-rdkit-properties@virtual") == (
        "capability",
        "builtin-rdkit-properties",
        "virtual",
    )
    assert parse_requirement("tool:autodock-vina-docking@2.1.0") == (
        "tool",
        "autodock-vina-docking",
        "2.1.0",
    )
    for bad in (
        "capability:builtin-rdkit-properties",
        "capability:builtin-rdkit-properties@",
        "capability:@virtual",
        "capability:builtin-rdkit-properties@*",
        "capability:builtin-rdkit-properties@latest",
        "capability:builtin-rdkit-properties@>=1.0.0",
        "unknown:builtin-rdkit-properties@virtual",
        " capability:builtin-rdkit-properties@virtual ",
        "",
        None,
        123,
    ):
        assert parse_requirement(bad) is None, bad
        assert is_pinned_requirement(bad) is False


def test_canonical_signature_deterministic_and_order_independent() -> None:
    payload_a = {
        "skill_ref": "x@1.0.0",
        "name": "n",
        "summary": "s",
        "allowed_roles": ["*"],
        "requirements": [VIRTUAL_RDKIT],
        "state": "active",
    }
    payload_b = {key: payload_a[key] for key in reversed(list(payload_a))}
    sig_a = compute_skill_signature(payload_a)
    sig_b = compute_skill_signature(payload_b)
    assert sig_a == sig_b
    canonical = json.dumps(payload_a, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    assert sig_a == "sha256:" + hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    # 任一字段变化都会改变签名。
    changed = {**payload_a, "summary": "other"}
    assert compute_skill_signature(changed) != sig_a


def test_unknown_skill_ref_is_not_executable() -> None:
    decision = resolve_skill_for_execution("no-such-skill@1.0.0", project_role="admin")
    assert decision.executable is False
    assert decision.reason == REASON_SKILL_NOT_FOUND
    assert is_skill_executable("no-such-skill@1.0.0", project_role="admin") is False
    with pytest.raises(SkillExecutionBlocked):
        assert_skill_executable("no-such-skill@1.0.0", project_role="admin")
