"""项目间数据授权与化合物项目引用测试（DATA-01-5 / G7）。

覆盖：

* 授权创建（源项目 owner/editor、同项目拒绝、目标项目与资源归属校验、
  重复授权复用）、出站/入站列表筛选、撤销与撤销幂等；
* 授权过期：``ACTIVE`` 但 ``expires_at`` 已过的授权对外显示 ``EXPIRED``，
  列表筛选、跨项目可见性与 ``has_active_grant`` 同步失效；
* 化合物项目引用：导入 / 创建候选物 / 手工新增自动登记，``PRIVATE`` 仅所有者
  可见，PATCH 可见范围与标签，软删除与重新登记复活；
* 项目删除时显式清理 ``project_data_grant``（源 / 目标双向）与
  ``compound_project_ref``；
* 达梦 8 异步会话适配器（``Dm8AsyncSessionAdapter``）上的完整往返；
* Alembic 迁移 ``upgrade head`` -> ``downgrade 20261207_02`` -> ``upgrade head``
  以及离线 ``--sql``。
"""

from __future__ import annotations

import os
import sqlite3
import subprocess
import sys
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
import pytest_asyncio
from fastapi import Header, HTTPException
from sqlalchemy import create_engine, delete as sa_delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool, StaticPool

PROJECT_ROOT = Path(__file__).resolve().parents[1]
BACKEND_ROOT = PROJECT_ROOT / "apps" / "api"
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from app.auth.dependencies import get_current_user  # noqa: E402
from app.common.exceptions import NotFoundException  # noqa: E402
from app.common.time import utcnow  # noqa: E402
from app.database.base import Base  # noqa: E402
from app.database.dm8_async import (  # noqa: E402
    Dm8AsyncEngineAdapter,
    Dm8AsyncSessionAdapter,
)
from app.database.session import get_db  # noqa: E402
from app.main import app  # noqa: E402
from app.models.compounds import Candidate, Compound  # noqa: E402
from app.models.project_data_grants import (  # noqa: E402
    CompoundProjectRef,
    ProjectDataGrant,
)
from app.models.projects import Organization, Project, ProjectMember  # noqa: E402
from app.models.users import User, UserRole, UserStatus  # noqa: E402
from app.schemas.project_data_grants import (  # noqa: E402
    CompoundProjectRefUpdate,
    ProjectDataGrantCreate,
)
from app.services import domain_compounds  # noqa: E402
from app.services import project_data_grants as grants_service  # noqa: E402

OWNER = "owner"
VIEWER = "viewer"
OTHER = "other"
OUTSIDER = "outsider"
ADMIN = "admin"

ALEMBIC_TIMEOUT_SECONDS = int(os.getenv("AIDD_ALEMBIC_TEST_TIMEOUT_SECONDS", "600"))


# ---------------------------------------------------------------------------
# Fixtures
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
        yield session
    await engine.dispose()


async def _create_user(
    db: AsyncSession, email: str, *, role: str = UserRole.USER.value
) -> User:
    user = User(
        email=email,
        password_hash="hashed-password",
        display_name=email.split("@")[0],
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
        OWNER: await _create_user(db_session, "owner@example.com"),
        VIEWER: await _create_user(db_session, "viewer@example.com"),
        OTHER: await _create_user(db_session, "other@example.com"),
        OUTSIDER: await _create_user(db_session, "outsider@example.com"),
        ADMIN: await _create_user(
            db_session, "admin@example.com", role=UserRole.ADMIN.value
        ),
    }


@pytest_asyncio.fixture
async def projects(db_session: AsyncSession, users: dict[str, User]) -> dict[str, Project]:
    organization = Organization(name="Grant Lab", slug="grant-lab")
    db_session.add(organization)
    await db_session.flush()
    source = Project(
        organization_id=organization.id,
        created_by=users[OWNER].id,
        name="Source program",
        status="active",
    )
    target = Project(
        organization_id=organization.id,
        created_by=users[OTHER].id,
        name="Target program",
        status="active",
    )
    db_session.add_all([source, target])
    await db_session.flush()
    db_session.add_all(
        [
            ProjectMember(project_id=source.id, user_id=users[OWNER].id, role="owner"),
            ProjectMember(project_id=source.id, user_id=users[VIEWER].id, role="viewer"),
            ProjectMember(project_id=target.id, user_id=users[OTHER].id, role="owner"),
        ]
    )
    await db_session.commit()
    await db_session.refresh(source)
    await db_session.refresh(target)
    return {"source": source, "target": target}


@pytest_asyncio.fixture
async def api_client(db_session: AsyncSession, users: dict[str, User]):
    async def override_get_db():
        yield db_session

    async def override_get_current_user(
        authorization: str | None = Header(default=None),
    ) -> User:
        token = (authorization or "").removeprefix("Bearer ")
        if token in users:
            await db_session.refresh(users[token])
            return users[token]
        raise HTTPException(status_code=401, detail="未提供认证凭证")

    app.dependency_overrides[get_db] = override_get_db
    app.dependency_overrides[get_current_user] = override_get_current_user
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        yield client
    app.dependency_overrides.clear()


def _headers(user: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {user}"}


async def _create_compound(
    client: httpx.AsyncClient, project_id: str, *, user: str = OWNER, smiles: str = "CCO"
):
    return await client.post(
        f"/api/v1/projects/{project_id}/compounds",
        json={"smiles": smiles},
        headers=_headers(user),
    )


async def _create_grant(
    client: httpx.AsyncClient,
    project_id: str,
    *,
    target_project_id: str,
    resource_id: str,
    user: str = OWNER,
    **overrides,
):
    payload = {
        "target_project_id": target_project_id,
        "resource_type": "COMPOUND",
        "resource_id": resource_id,
        "permission_type": "READ",
    }
    payload.update(overrides)
    return await client.post(
        f"/api/v1/projects/{project_id}/data-grants",
        json=payload,
        headers=_headers(user),
    )


# ---------------------------------------------------------------------------
# Grant lifecycle / visibility / RBAC
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_data_grant_create_list_revoke_and_cross_project_visibility(
    api_client, db_session, projects
) -> None:
    source, target = projects["source"], projects["target"]
    compound = (await _create_compound(api_client, source.id)).json()["data"]
    compound_id = compound["id"]

    created = await _create_grant(
        api_client, source.id, target_project_id=target.id, resource_id=compound_id
    )
    assert created.status_code == 200
    grant = created.json()["data"]
    assert grant["grant_id"].startswith("pdg_")
    assert grant["source_project_id"] == source.id
    assert grant["target_project_id"] == target.id
    assert grant["resource_type"] == "COMPOUND"
    assert grant["resource_id"] == compound_id
    assert grant["permission_type"] == "READ"
    assert grant["status"] == "ACTIVE"
    assert grant["granted_by"] == str(projects["source"].created_by)
    assert grant["granted_at"].endswith("Z")
    assert grant["revoked_at"] is None
    grant_id = grant["grant_id"]

    # 重复创建同一授权：复用既有行，不再产生第二条。
    duplicated = await _create_grant(
        api_client, source.id, target_project_id=target.id, resource_id=compound_id
    )
    assert duplicated.status_code == 200
    assert duplicated.json()["data"]["grant_id"] == grant_id
    assert "已复用" in duplicated.json()["message"]

    outgoing = await api_client.get(
        f"/api/v1/projects/{source.id}/data-grants",
        params={"direction": "outgoing"},
        headers=_headers(VIEWER),
    )
    assert outgoing.status_code == 200
    assert outgoing.json()["data"]["total"] == 1

    incoming = await api_client.get(
        f"/api/v1/projects/{target.id}/data-grants",
        params={"direction": "incoming", "status": "ACTIVE", "resource_type": "COMPOUND"},
        headers=_headers(OTHER),
    )
    assert incoming.status_code == 200
    assert incoming.json()["data"]["total"] == 1

    # 授权生效期间：目标项目可以在自己的化合物列表看到该分子。
    target_compounds = await api_client.get(
        f"/api/v1/projects/{target.id}/compounds", headers=_headers(OTHER)
    )
    assert target_compounds.status_code == 200
    assert target_compounds.json()["data"]["total"] == 1
    assert target_compounds.json()["data"]["items"][0]["id"] == compound_id

    # viewer 只读：可列出，不能撤销；outsider 一律 404。
    assert (
        await api_client.post(
            f"/api/v1/projects/{source.id}/data-grants/{grant_id}:revoke",
            headers=_headers(VIEWER),
        )
    ).status_code == 403
    assert (
        await api_client.get(
            f"/api/v1/projects/{source.id}/data-grants",
            headers=_headers(OUTSIDER),
        )
    ).status_code == 404
    # 撤销权限归源项目：目标项目访问同一 grant 表现为不存在。
    assert (
        await api_client.post(
            f"/api/v1/projects/{target.id}/data-grants/{grant_id}:revoke",
            headers=_headers(OTHER),
        )
    ).status_code == 404

    revoked = await api_client.post(
        f"/api/v1/projects/{source.id}/data-grants/{grant_id}:revoke",
        json={"remark": "合作结束"},
        headers=_headers(OWNER),
    )
    assert revoked.status_code == 200
    revoked_data = revoked.json()["data"]
    assert revoked_data["status"] == "REVOKED"
    assert revoked_data["revoked_at"].endswith("Z")
    assert revoked_data["remark"] == "合作结束"

    # 撤销幂等：再次撤销不报错，状态不变。
    revoked_again = await api_client.post(
        f"/api/v1/projects/{source.id}/data-grants/{grant_id}:revoke",
        headers=_headers(OWNER),
    )
    assert revoked_again.status_code == 200
    assert revoked_again.json()["data"]["status"] == "REVOKED"

    assert (
        await grants_service.has_active_grant(
            db_session,
            target_project_id=target.id,
            resource_type="COMPOUND",
            resource_id=compound_id,
        )
    ) is False

    target_compounds_after = await api_client.get(
        f"/api/v1/projects/{target.id}/compounds", headers=_headers(OTHER)
    )
    assert target_compounds_after.json()["data"]["total"] == 0


@pytest.mark.asyncio
async def test_data_grant_validation_rules(api_client, projects) -> None:
    source, target = projects["source"], projects["target"]
    compound_id = (await _create_compound(api_client, source.id)).json()["data"]["id"]

    self_grant = await _create_grant(
        api_client, source.id, target_project_id=source.id, resource_id=compound_id
    )
    assert self_grant.status_code == 422

    missing_target = await _create_grant(
        api_client,
        source.id,
        target_project_id="project-not-exists",
        resource_id=compound_id,
    )
    assert missing_target.status_code == 404

    target_compound_id = (
        await _create_compound(
            api_client, target.id, user=OTHER, smiles="c1ccccc1"
        )
    ).json()["data"]["id"]
    foreign_resource = await _create_grant(
        api_client,
        source.id,
        target_project_id=target.id,
        resource_id=target_compound_id,
    )
    assert foreign_resource.status_code == 422

    missing_resource = await _create_grant(
        api_client,
        source.id,
        target_project_id=target.id,
        resource_id="compound-not-exists",
    )
    assert missing_resource.status_code == 422

    past_expiry = await _create_grant(
        api_client,
        source.id,
        target_project_id=target.id,
        resource_id=compound_id,
        expires_at="2020-01-01T00:00:00",
    )
    assert past_expiry.status_code == 422

    assert (
        await _create_grant(
            api_client,
            source.id,
            target_project_id=target.id,
            resource_id=compound_id,
            user=VIEWER,
        )
    ).status_code == 403
    assert (
        await _create_grant(
            api_client,
            source.id,
            target_project_id=target.id,
            resource_id=compound_id,
            user=OUTSIDER,
        )
    ).status_code == 404

    # 平台管理员旁路：不需要项目成员身份。
    admin_created = await _create_grant(
        api_client,
        source.id,
        target_project_id=target.id,
        resource_id=compound_id,
        user=ADMIN,
    )
    assert admin_created.status_code == 200


@pytest.mark.asyncio
async def test_data_grant_expiration_and_permission_filter(
    api_client, db_session, projects
) -> None:
    source, target = projects["source"], projects["target"]
    compound_id = (await _create_compound(api_client, source.id)).json()["data"]["id"]

    created = await _create_grant(
        api_client,
        source.id,
        target_project_id=target.id,
        resource_id=compound_id,
        expires_at=(utcnow() + timedelta(days=1)).isoformat(),
    )
    assert created.status_code == 200
    grant_id = created.json()["data"]["grant_id"]
    assert created.json()["data"]["status"] == "ACTIVE"

    copy_grant = await _create_grant(
        api_client,
        source.id,
        target_project_id=target.id,
        resource_id=compound_id,
        permission_type="COPY",
    )
    assert copy_grant.status_code == 200
    assert copy_grant.json()["data"]["grant_id"] != grant_id

    record = await db_session.scalar(
        select(ProjectDataGrant).where(ProjectDataGrant.grant_id == grant_id)
    )
    record.expires_at = utcnow() - timedelta(seconds=5)
    await db_session.commit()

    outgoing = await api_client.get(
        f"/api/v1/projects/{source.id}/data-grants",
        params={"direction": "outgoing", "status": "EXPIRED"},
        headers=_headers(OWNER),
    )
    assert outgoing.status_code == 200
    assert outgoing.json()["data"]["total"] == 1
    expired_item = outgoing.json()["data"]["items"][0]
    assert expired_item["grant_id"] == grant_id
    assert expired_item["status"] == "EXPIRED"

    active = await api_client.get(
        f"/api/v1/projects/{source.id}/data-grants",
        params={"direction": "outgoing", "status": "ACTIVE"},
        headers=_headers(OWNER),
    )
    assert active.json()["data"]["total"] == 1
    assert active.json()["data"]["items"][0]["grant_id"] == copy_grant.json()["data"][
        "grant_id"
    ]

    assert (
        await grants_service.has_active_grant(
            db_session,
            target_project_id=target.id,
            resource_type="COMPOUND",
            resource_id=compound_id,
            required_permissions=("READ",),
        )
    ) is False
    assert (
        await grants_service.has_active_grant(
            db_session,
            target_project_id=target.id,
            resource_type="COMPOUND",
            resource_id=compound_id,
            required_permissions=("COPY",),
        )
    ) is True

    # COPY 授权仍然让目标项目可见（参考权限集合包含三类）。
    target_compounds = await api_client.get(
        f"/api/v1/projects/{target.id}/compounds", headers=_headers(OTHER)
    )
    assert target_compounds.json()["data"]["total"] == 1


# ---------------------------------------------------------------------------
# Compound project refs
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_compound_ref_visibility_patch_delete_and_resurrect(
    api_client, db_session, projects
) -> None:
    source = projects["source"]
    compound_id = (await _create_compound(api_client, source.id)).json()["data"]["id"]

    refs = await api_client.get(
        f"/api/v1/projects/{source.id}/compound-refs", headers=_headers(VIEWER)
    )
    assert refs.status_code == 200
    assert refs.json()["data"]["total"] == 1
    ref = refs.json()["data"]["items"][0]
    assert ref["ref_id"].startswith("cpr_")
    assert ref["compound_id"] == compound_id
    assert ref["owner_user_id"] == str(projects["source"].created_by)
    assert ref["visibility"] == "PROJECT"
    assert ref["source_type"] == "MANUAL"
    assert ref["deleted_at"] is None
    ref_id = ref["ref_id"]

    assert (
        await api_client.patch(
            f"/api/v1/projects/{source.id}/compound-refs/{ref_id}",
            json={"visibility": "PRIVATE"},
            headers=_headers(VIEWER),
        )
    ).status_code == 403
    assert (
        await api_client.patch(
            f"/api/v1/projects/{source.id}/compound-refs/{ref_id}",
            json={"visibility": "PRIVATE"},
            headers=_headers(OUTSIDER),
        )
    ).status_code == 404

    private = await api_client.patch(
        f"/api/v1/projects/{source.id}/compound-refs/{ref_id}",
        json={"visibility": "PRIVATE"},
        headers=_headers(OWNER),
    )
    assert private.status_code == 200
    assert private.json()["data"]["visibility"] == "PRIVATE"

    # PRIVATE 仅引用所有者可见：viewer 的引用列表与化合物列表都为空。
    assert (
        await api_client.get(
            f"/api/v1/projects/{source.id}/compound-refs", headers=_headers(VIEWER)
        )
    ).json()["data"]["total"] == 0
    assert (
        await api_client.get(
            f"/api/v1/projects/{source.id}/compounds", headers=_headers(VIEWER)
        )
    ).json()["data"]["total"] == 0
    assert (
        await api_client.get(
            f"/api/v1/projects/{source.id}/compound-refs", headers=_headers(OWNER)
        )
    ).json()["data"]["total"] == 1
    assert (
        await api_client.get(
            f"/api/v1/projects/{source.id}/compounds", headers=_headers(OWNER)
        )
    ).json()["data"]["total"] == 1

    # 显式 null / 空 body 均 422；admin 可改任意引用。
    assert (
        await api_client.patch(
            f"/api/v1/projects/{source.id}/compound-refs/{ref_id}",
            json={"visibility": None},
            headers=_headers(OWNER),
        )
    ).status_code == 422
    assert (
        await api_client.patch(
            f"/api/v1/projects/{source.id}/compound-refs/{ref_id}",
            json={},
            headers=_headers(OWNER),
        )
    ).status_code == 422
    admin_update = await api_client.patch(
        f"/api/v1/projects/{source.id}/compound-refs/{ref_id}",
        json={"tags": "priority", "note": "管理员标记"},
        headers=_headers(ADMIN),
    )
    assert admin_update.status_code == 200
    assert admin_update.json()["data"]["tags"] == "priority"

    # 软删除：默认列表与化合物列表不再包含；include_deleted 可查看。
    deleted = await api_client.delete(
        f"/api/v1/projects/{source.id}/compound-refs/{ref_id}",
        headers=_headers(OWNER),
    )
    assert deleted.status_code == 200
    assert deleted.json()["data"]["deleted_at"].endswith("Z")
    assert (
        await api_client.get(
            f"/api/v1/projects/{source.id}/compound-refs", headers=_headers(OWNER)
        )
    ).json()["data"]["total"] == 0
    assert (
        await api_client.get(
            f"/api/v1/projects/{source.id}/compounds", headers=_headers(OWNER)
        )
    ).json()["data"]["total"] == 0
    assert (
        await api_client.get(
            f"/api/v1/projects/{source.id}/compound-refs",
            params={"include_deleted": True},
            headers=_headers(OWNER),
        )
    ).json()["data"]["total"] == 1

    # 重新登记同一分子：复活原行（唯一约束 (project_id, compound_id)）。
    recreated = await _create_compound(api_client, source.id)
    assert recreated.status_code == 200
    refs_after = await api_client.get(
        f"/api/v1/projects/{source.id}/compound-refs", headers=_headers(OWNER)
    )
    assert refs_after.json()["data"]["total"] == 1
    resurrected = refs_after.json()["data"]["items"][0]
    assert resurrected["ref_id"] == ref_id
    assert resurrected["deleted_at"] is None


@pytest.mark.asyncio
async def test_compound_refs_created_by_candidate_and_import(
    api_client, db_session, users, projects
) -> None:
    source = projects["source"]

    manual_candidate = await api_client.post(
        f"/api/v1/projects/{source.id}/candidates",
        json={"candidate_type": "SMALL_MOLECULE", "smiles": "CCN", "source": "MANUAL"},
        headers=_headers(OWNER),
    )
    assert manual_candidate.status_code == 200
    manual_compound_id = manual_candidate.json()["data"]["compound_id"]

    design_candidate = await api_client.post(
        f"/api/v1/projects/{source.id}/candidates",
        json={
            "candidate_type": "SMALL_MOLECULE",
            "smiles": "CCC",
            "source": "DESIGN",
            "task_id": "task-design-1",
        },
        headers=_headers(OWNER),
    )
    assert design_candidate.status_code == 200
    design_compound_id = design_candidate.json()["data"]["compound_id"]

    manual_ref = await db_session.scalar(
        select(CompoundProjectRef).where(
            CompoundProjectRef.project_id == source.id,
            CompoundProjectRef.compound_id == manual_compound_id,
        )
    )
    assert manual_ref is not None
    assert manual_ref.source_type == "MANUAL"

    design_ref = await db_session.scalar(
        select(CompoundProjectRef).where(
            CompoundProjectRef.project_id == source.id,
            CompoundProjectRef.compound_id == design_compound_id,
        )
    )
    assert design_ref is not None
    assert design_ref.source_type == "DESIGN"
    assert design_ref.source_id == "task-design-1"

    outcome = await domain_compounds.import_compounds(
        db_session,
        project=source,
        user=users[OWNER],
        content=b"smiles,name\nCCBr,bromoethane\n",
        filename="mols.csv",
        source_id="file-42",
    )
    await db_session.commit()
    assert outcome.success == 1
    import_ref = await db_session.scalar(
        select(CompoundProjectRef).where(
            CompoundProjectRef.project_id == source.id,
            CompoundProjectRef.source_id == "file-42",
        )
    )
    assert import_ref is not None
    assert import_ref.source_type == "IMPORT"

    candidate_count = await db_session.scalar(
        select(func.count()).select_from(Candidate).where(
            Candidate.project_id == source.id
        )
    )
    assert int(candidate_count or 0) == 2


# ---------------------------------------------------------------------------
# PRIVATE refs, source exposure and unified compound read access
# ---------------------------------------------------------------------------


async def _load_ref(
    db_session: AsyncSession, project_id: str, compound_id: str
) -> CompoundProjectRef | None:
    return await db_session.scalar(
        select(CompoundProjectRef).where(
            CompoundProjectRef.project_id == project_id,
            CompoundProjectRef.compound_id == compound_id,
        )
    )


async def _add_member(
    db_session: AsyncSession, project_id: str, user_id: str, role: str
) -> None:
    db_session.add(
        ProjectMember(project_id=project_id, user_id=user_id, role=role)
    )
    await db_session.commit()


@pytest.mark.asyncio
async def test_grant_creation_and_read_follow_source_ref_exposure(
    api_client, db_session, projects
) -> None:
    """源引用转 PRIVATE / 软删除后，新授权被拒、已发出的授权立即失效。"""
    source, target = projects["source"], projects["target"]
    compound_id = (await _create_compound(api_client, source.id)).json()["data"]["id"]
    ref = await _load_ref(db_session, source.id, compound_id)
    assert ref is not None

    private = await api_client.patch(
        f"/api/v1/projects/{source.id}/compound-refs/{ref.ref_id}",
        json={"visibility": "PRIVATE"},
        headers=_headers(OWNER),
    )
    assert private.status_code == 200
    rejected = await _create_grant(
        api_client, source.id, target_project_id=target.id, resource_id=compound_id
    )
    assert rejected.status_code == 422

    # 改回项目可见后可正常授权。
    restored = await api_client.patch(
        f"/api/v1/projects/{source.id}/compound-refs/{ref.ref_id}",
        json={"visibility": "PROJECT"},
        headers=_headers(OWNER),
    )
    assert restored.status_code == 200
    created = await _create_grant(
        api_client, source.id, target_project_id=target.id, resource_id=compound_id
    )
    assert created.status_code == 200

    # 已生效的授权随源引用转私有立即失效：可见性判断、目标列表、详情同步。
    private_again = await api_client.patch(
        f"/api/v1/projects/{source.id}/compound-refs/{ref.ref_id}",
        json={"visibility": "PRIVATE"},
        headers=_headers(OWNER),
    )
    assert private_again.status_code == 200
    assert (
        await grants_service.has_active_grant(
            db_session,
            target_project_id=target.id,
            resource_type="COMPOUND",
            resource_id=compound_id,
        )
    ) is False
    target_compounds = await api_client.get(
        f"/api/v1/projects/{target.id}/compounds", headers=_headers(OTHER)
    )
    assert target_compounds.json()["data"]["total"] == 0
    assert (
        await api_client.get(
            f"/api/v1/compounds/{compound_id}", headers=_headers(OTHER)
        )
    ).status_code == 404

    # 源引用软删除：同样不能再创建授权。
    restored_again = await api_client.patch(
        f"/api/v1/projects/{source.id}/compound-refs/{ref.ref_id}",
        json={"visibility": "PROJECT"},
        headers=_headers(OWNER),
    )
    assert restored_again.status_code == 200
    deleted = await api_client.delete(
        f"/api/v1/projects/{source.id}/compound-refs/{ref.ref_id}",
        headers=_headers(OWNER),
    )
    assert deleted.status_code == 200
    rejected_after_delete = await _create_grant(
        api_client, source.id, target_project_id=target.id, resource_id=compound_id
    )
    assert rejected_after_delete.status_code == 422


@pytest.mark.asyncio
async def test_grant_rejects_non_compound_resource_type(
    api_client, projects
) -> None:
    """当前阶段只开放 COMPOUND 授权，其他已知类型明确 422。"""
    source, target = projects["source"], projects["target"]
    compound_id = (await _create_compound(api_client, source.id)).json()["data"]["id"]
    response = await _create_grant(
        api_client,
        source.id,
        target_project_id=target.id,
        resource_id=compound_id,
        resource_type="TARGET",
    )
    assert response.status_code == 422
    assert "COMPOUND" in response.json()["message"]


@pytest.mark.asyncio
async def test_candidate_cannot_bypass_foreign_private_ref(
    api_client, db_session, projects
) -> None:
    """候选物引用不得绕过别人登记的 PRIVATE 引用（列表与详情同一口径）。"""
    source = projects["source"]
    candidate = await api_client.post(
        f"/api/v1/projects/{source.id}/candidates",
        json={"candidate_type": "SMALL_MOLECULE", "smiles": "CCN", "source": "MANUAL"},
        headers=_headers(OWNER),
    )
    assert candidate.status_code == 200
    compound_id = candidate.json()["data"]["compound_id"]
    ref = await _load_ref(db_session, source.id, compound_id)
    assert ref is not None

    private = await api_client.patch(
        f"/api/v1/projects/{source.id}/compound-refs/{ref.ref_id}",
        json={"visibility": "PRIVATE"},
        headers=_headers(OWNER),
    )
    assert private.status_code == 200

    viewer_list = await api_client.get(
        f"/api/v1/projects/{source.id}/compounds", headers=_headers(VIEWER)
    )
    assert viewer_list.json()["data"]["total"] == 0
    assert (
        await api_client.get(
            f"/api/v1/compounds/{compound_id}", headers=_headers(VIEWER)
        )
    ).status_code == 404

    # 引用所有者本人与平台管理员不受影响。
    owner_list = await api_client.get(
        f"/api/v1/projects/{source.id}/compounds", headers=_headers(OWNER)
    )
    assert owner_list.json()["data"]["total"] == 1
    assert (
        await api_client.get(
            f"/api/v1/compounds/{compound_id}", headers=_headers(OWNER)
        )
    ).status_code == 200
    assert (
        await api_client.get(
            f"/api/v1/compounds/{compound_id}", headers=_headers(ADMIN)
        )
    ).status_code == 200


@pytest.mark.asyncio
async def test_ref_revival_resets_previous_private_metadata(
    api_client, db_session, users, projects
) -> None:
    """复活软删除引用时不得把上一轮的私有标签 / 备注转交给新登记人。"""
    source = projects["source"]
    await _add_member(db_session, source.id, str(users[OTHER].id), "editor")

    compound_id = (
        await _create_compound(api_client, source.id, user=OTHER, smiles="CCCl")
    ).json()["data"]["id"]
    ref = await _load_ref(db_session, source.id, compound_id)
    assert ref is not None
    assert ref.owner_user_id == str(users[OTHER].id)

    patched = await api_client.patch(
        f"/api/v1/projects/{source.id}/compound-refs/{ref.ref_id}",
        json={
            "visibility": "PRIVATE",
            "tags": "secret",
            "note": "上一任所有者的私有备注",
        },
        headers=_headers(OTHER),
    )
    assert patched.status_code == 200
    deleted = await api_client.delete(
        f"/api/v1/projects/{source.id}/compound-refs/{ref.ref_id}",
        headers=_headers(OTHER),
    )
    assert deleted.status_code == 200

    recreated = await _create_compound(
        api_client, source.id, user=OWNER, smiles="CCCl"
    )
    assert recreated.status_code == 200
    revived = await _load_ref(db_session, source.id, compound_id)
    assert revived is not None
    assert revived.ref_id == ref.ref_id
    assert revived.deleted_at is None
    assert revived.owner_user_id == str(users[OWNER].id)
    assert revived.visibility == "PROJECT"
    assert revived.tags is None
    assert revived.note is None


@pytest.mark.asyncio
async def test_project_owner_cannot_read_foreign_private_ref(
    api_client, db_session, users, projects
) -> None:
    """项目 owner 也不能通过 PATCH / DELETE 的响应读到别人私有的标签与备注。"""
    source = projects["source"]
    await _add_member(db_session, source.id, str(users[OTHER].id), "editor")

    compound_id = (
        await _create_compound(api_client, source.id, user=OTHER, smiles="CCCl")
    ).json()["data"]["id"]
    ref = await _load_ref(db_session, source.id, compound_id)
    assert ref is not None
    patched = await api_client.patch(
        f"/api/v1/projects/{source.id}/compound-refs/{ref.ref_id}",
        json={"visibility": "PRIVATE", "tags": "secret", "note": "私有备注"},
        headers=_headers(OTHER),
    )
    assert patched.status_code == 200

    owner_patch = await api_client.patch(
        f"/api/v1/projects/{source.id}/compound-refs/{ref.ref_id}",
        json={"tags": "hijack"},
        headers=_headers(OWNER),
    )
    assert owner_patch.status_code == 404
    owner_delete = await api_client.delete(
        f"/api/v1/projects/{source.id}/compound-refs/{ref.ref_id}",
        headers=_headers(OWNER),
    )
    assert owner_delete.status_code == 404

    stored = await _load_ref(db_session, source.id, compound_id)
    assert stored is not None
    assert stored.deleted_at is None
    assert stored.tags == "secret"
    assert stored.note == "私有备注"
    owner_refs = await api_client.get(
        f"/api/v1/projects/{source.id}/compound-refs", headers=_headers(OWNER)
    )
    assert owner_refs.json()["data"]["total"] == 0

    # 平台管理员仍可管理任意引用。
    admin_patch = await api_client.patch(
        f"/api/v1/projects/{source.id}/compound-refs/{ref.ref_id}",
        json={"tags": "admin-reviewed"},
        headers=_headers(ADMIN),
    )
    assert admin_patch.status_code == 200
    assert admin_patch.json()["data"]["tags"] == "admin-reviewed"


@pytest.mark.asyncio
async def test_compound_detail_readable_via_ref_or_grant_only(
    api_client, db_session, users, projects
) -> None:
    """详情 / 版本读取与可见性同口径：引用或授权命中即可读，撤销后 404。"""
    source, target = projects["source"], projects["target"]
    compound, created = await domain_compounds.upsert_compound(
        db_session, smiles="CCN", name="ref-only", user=users[OWNER]
    )
    assert created is True
    await grants_service.upsert_compound_project_ref(
        db_session,
        project_id=source.id,
        compound_id=compound.id,
        owner_user_id=str(users[OWNER].id),
        source_type="MANUAL",
    )
    await db_session.commit()

    # 没有任何 candidates 行，仅靠项目空间引用即可读。
    assert (
        await api_client.get(
            f"/api/v1/compounds/{compound.id}", headers=_headers(VIEWER)
        )
    ).status_code == 200
    assert (
        await api_client.get(
            f"/api/v1/compounds/{compound.id}/versions", headers=_headers(VIEWER)
        )
    ).status_code == 200

    # 目标项目成员仅靠跨项目授权即可读；撤销后立即 404。
    created_grant = await _create_grant(
        api_client, source.id, target_project_id=target.id, resource_id=compound.id
    )
    assert created_grant.status_code == 200
    grant_id = created_grant.json()["data"]["grant_id"]
    assert (
        await api_client.get(
            f"/api/v1/compounds/{compound.id}", headers=_headers(OTHER)
        )
    ).status_code == 200
    revoked = await api_client.post(
        f"/api/v1/projects/{source.id}/data-grants/{grant_id}:revoke",
        headers=_headers(OWNER),
    )
    assert revoked.status_code == 200
    assert (
        await api_client.get(
            f"/api/v1/compounds/{compound.id}", headers=_headers(OTHER)
        )
    ).status_code == 404


@pytest.mark.asyncio
@pytest.mark.parametrize("hide_mode", ["private", "deleted"])
async def test_source_exposure_not_satisfied_by_unrelated_public_compound(
    api_client, db_session, projects, hide_mode
) -> None:
    """源项目里另有一个公开分子，不能把已私有 / 删除的被授权分子留在目标列表。

    回归：源暴露子查询漏了外层 ``compounds`` 的相关，SQLAlchemy 会把 ``compounds``
    加进子查询 FROM，变成「源项目任意一个公开引用 → 所有被授权分子仍然可见」。
    """
    source, target = projects["source"], projects["target"]
    granted_id = (await _create_compound(api_client, source.id, smiles="CCO")).json()[
        "data"
    ]["id"]
    public_id = (
        await _create_compound(api_client, source.id, smiles="c1ccccc1")
    ).json()["data"]["id"]
    assert granted_id != public_id
    created = await _create_grant(
        api_client, source.id, target_project_id=target.id, resource_id=granted_id
    )
    assert created.status_code == 200

    ref = await _load_ref(db_session, source.id, granted_id)
    assert ref is not None
    if hide_mode == "private":
        hidden = await api_client.patch(
            f"/api/v1/projects/{source.id}/compound-refs/{ref.ref_id}",
            json={"visibility": "PRIVATE"},
            headers=_headers(OWNER),
        )
    else:
        hidden = await api_client.delete(
            f"/api/v1/projects/{source.id}/compound-refs/{ref.ref_id}",
            headers=_headers(OWNER),
        )
    assert hidden.status_code == 200

    listing = await api_client.get(
        f"/api/v1/projects/{target.id}/compounds", headers=_headers(OTHER)
    )
    assert listing.status_code == 200
    data = listing.json()["data"]
    assert data["total"] == 0
    assert data["items"] == []
    assert (
        await grants_service.has_active_grant(
            db_session,
            target_project_id=target.id,
            resource_type="COMPOUND",
            resource_id=granted_id,
        )
    ) is False


@pytest.mark.asyncio
async def test_legacy_candidate_not_denied_by_other_projects_private_ref(
    api_client, db_session, users, projects
) -> None:
    """另一个项目里的私有引用，不能否决本项目的候选物可见性（历史无引用数据）。

    回归：候选物分支里嵌的 ``foreign_private_ref`` 少声明了外层 ``ProjectMember``，
    子查询会把整张 ``project_members`` 加进 FROM，任意项目的私有引用都变成全局否决。
    """
    source, target = projects["source"], projects["target"]
    target_compound = (
        await _create_compound(api_client, target.id, user=OTHER, smiles="CCN")
    ).json()["data"]["id"]
    target_ref = await _load_ref(db_session, target.id, target_compound)
    assert target_ref is not None
    private = await api_client.patch(
        f"/api/v1/projects/{target.id}/compound-refs/{target_ref.ref_id}",
        json={"visibility": "PRIVATE"},
        headers=_headers(OTHER),
    )
    assert private.status_code == 200

    candidate = await api_client.post(
        f"/api/v1/projects/{source.id}/candidates",
        json={"candidate_type": "SMALL_MOLECULE", "smiles": "CCN", "source": "MANUAL"},
        headers=_headers(OWNER),
    )
    assert candidate.status_code == 200
    assert candidate.json()["data"]["compound_id"] == target_compound

    # 删掉自动登记的项目引用，模拟「只有 candidates 引用」的历史数据口径。
    source_ref = await _load_ref(db_session, source.id, target_compound)
    assert source_ref is not None
    await db_session.execute(
        sa_delete(CompoundProjectRef).where(
            CompoundProjectRef.ref_id == source_ref.ref_id
        )
    )
    await db_session.commit()
    assert await _load_ref(db_session, source.id, target_compound) is None

    # VIEWER 仅凭源项目候选物即可读：另一个项目的私有引用不影响本项目。
    detail = await api_client.get(
        f"/api/v1/compounds/{target_compound}", headers=_headers(VIEWER)
    )
    assert detail.status_code == 200
    # 该私有引用对目标项目之外的 VIEWER 仍然不可见。
    assert (
        await api_client.get(
            f"/api/v1/compounds/{target_compound}", headers=_headers(OUTSIDER)
        )
    ).status_code == 404


@pytest.mark.asyncio
async def test_candidate_endpoints_hide_foreign_private_compound(
    api_client, db_session, projects
) -> None:
    """候选物列表 / 详情 / 对比不得借 candidates 分支返回别人的 PRIVATE 分子。"""
    source = projects["source"]
    created = await api_client.post(
        f"/api/v1/projects/{source.id}/candidates",
        json={"candidate_type": "SMALL_MOLECULE", "smiles": "CCN", "source": "MANUAL"},
        headers=_headers(OWNER),
    )
    assert created.status_code == 200
    payload = created.json()["data"]
    candidate_id, compound_id = payload["id"], payload["compound_id"]
    ref = await _load_ref(db_session, source.id, compound_id)
    assert ref is not None
    private = await api_client.patch(
        f"/api/v1/projects/{source.id}/compound-refs/{ref.ref_id}",
        json={"visibility": "PRIVATE"},
        headers=_headers(OWNER),
    )
    assert private.status_code == 200

    listing = await api_client.get(
        f"/api/v1/projects/{source.id}/candidates", headers=_headers(VIEWER)
    )
    assert listing.status_code == 200
    items = listing.json()["data"]["items"]
    assert len(items) == 1
    assert items[0]["id"] == candidate_id
    assert items[0]["compound"] is None

    detail = await api_client.get(
        f"/api/v1/candidates/{candidate_id}", headers=_headers(VIEWER)
    )
    assert detail.status_code == 200
    assert detail.json()["data"]["compound"] is None

    compare = await api_client.post(
        "/api/v1/candidates:compare",
        params={"project_id": source.id},
        json={"candidateIds": [candidate_id]},
        headers=_headers(VIEWER),
    )
    assert compare.status_code == 200
    row = compare.json()["data"]["items"][0]
    assert row["compound"] is None
    assert row["logP"] is None
    assert row["mol_weight"] is None

    # 引用所有者与管理员不受影响。
    owner_detail = await api_client.get(
        f"/api/v1/candidates/{candidate_id}", headers=_headers(OWNER)
    )
    assert owner_detail.status_code == 200
    assert owner_detail.json()["data"]["compound"]["id"] == compound_id
    admin_detail = await api_client.get(
        f"/api/v1/candidates/{candidate_id}", headers=_headers(ADMIN)
    )
    assert admin_detail.status_code == 200
    assert admin_detail.json()["data"]["compound"]["id"] == compound_id

    # 相似性检索同样不能借候选物引用返回被私有化的分子。
    fingerprint = await api_client.post(
        f"/api/v1/candidates/{candidate_id}/fingerprint", headers=_headers(OWNER)
    )
    assert fingerprint.status_code == 200
    viewer_search = await api_client.post(
        "/api/v1/compounds:search",
        params={"limit": 20},
        json={"smiles": "CCN"},
        headers=_headers(VIEWER),
    )
    assert viewer_search.status_code == 200
    assert viewer_search.json()["data"]["items"] == []
    owner_search = await api_client.post(
        "/api/v1/compounds:search",
        params={"limit": 20},
        json={"smiles": "CCN"},
        headers=_headers(OWNER),
    )
    assert owner_search.status_code == 200
    assert owner_search.json()["data"]["items"][0]["compound"]["id"] == compound_id


# ---------------------------------------------------------------------------
# Project deletion cleanup
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_project_delete_removes_grants_and_compound_refs(
    api_client, db_session, projects
) -> None:
    source, target = projects["source"], projects["target"]
    compound_id = (await _create_compound(api_client, source.id)).json()["data"]["id"]
    created = await _create_grant(
        api_client, source.id, target_project_id=target.id, resource_id=compound_id
    )
    assert created.status_code == 200

    # 反向授权（target -> source）直接落库，验证「源 / 目标任一方向」都清理。
    db_session.add(
        ProjectDataGrant(
            grant_id="pdg_reverse",
            source_project_id=target.id,
            target_project_id=source.id,
            resource_type="COMPOUND",
            resource_id=compound_id,
            permission_type="READ",
            status="ACTIVE",
            granted_by=str(projects["target"].created_by),
            granted_at=utcnow(),
        )
    )
    await db_session.commit()

    deleted = await api_client.delete(
        f"/api/v1/projects/{source.id}", headers=_headers(OWNER)
    )
    assert deleted.status_code == 200

    grant_count = await db_session.scalar(
        select(func.count()).select_from(ProjectDataGrant)
    )
    ref_count = await db_session.scalar(
        select(func.count()).select_from(CompoundProjectRef)
    )
    assert int(grant_count or 0) == 0
    assert int(ref_count or 0) == 0
    assert await db_session.get(Project, target.id) is not None


# ---------------------------------------------------------------------------
# DM8 async session adapter round trip
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_dm8_async_session_adapter_grant_round_trip(tmp_path: Path) -> None:
    db_path = tmp_path / "dm8_grants.db"
    sync_engine = create_engine(
        f"sqlite:///{db_path.as_posix()}",
        connect_args={"check_same_thread": True},
        poolclass=NullPool,
    )
    Base.metadata.create_all(
        sync_engine,
        tables=[
            Organization.__table__,
            User.__table__,
            Project.__table__,
            ProjectMember.__table__,
            Compound.__table__,
            Candidate.__table__,
            CompoundProjectRef.__table__,
            ProjectDataGrant.__table__,
        ],
    )
    adapter = Dm8AsyncEngineAdapter(sync_engine)
    session_factory = async_sessionmaker(
        adapter,
        class_=Dm8AsyncSessionAdapter,
        expire_on_commit=False,
        autoflush=False,
    )
    owner = SimpleNamespace(id=OWNER, role=UserRole.USER.value)
    other = SimpleNamespace(id=OTHER, role=UserRole.USER.value)
    try:
        async with session_factory() as session:
            session.add_all(
                [
                    User(
                        id=OWNER,
                        email="owner@example.com",
                        username="owner",
                        role=UserRole.USER.value,
                        status=UserStatus.ACTIVE.value,
                    ),
                    User(
                        id=OTHER,
                        email="other@example.com",
                        username="other",
                        role=UserRole.USER.value,
                        status=UserStatus.ACTIVE.value,
                    ),
                ]
            )
            organization = Organization(name="DM8 Grant Lab", slug="dm8-grant")
            session.add(organization)
            await session.flush()
            source = Project(
                organization_id=organization.id,
                created_by=OWNER,
                name="DM8 source",
                status="active",
            )
            target = Project(
                organization_id=organization.id,
                created_by=OTHER,
                name="DM8 target",
                status="active",
            )
            session.add_all([source, target])
            await session.flush()
            session.add_all(
                [
                    ProjectMember(
                        project_id=source.id, user_id=OWNER, role="owner"
                    ),
                    ProjectMember(
                        project_id=target.id, user_id=OTHER, role="owner"
                    ),
                ]
            )
            compound = Compound(
                created_by=OWNER,
                name="ethanol",
                inchikey="LFQSCWFLJHTTHZ-UHFFFAOYSA-N",
                canonical_smiles="CCO",
                props={},
            )
            session.add(compound)
            await session.commit()

            ref, ref_created = await grants_service.upsert_compound_project_ref(
                session,
                project_id=source.id,
                compound_id=compound.id,
                owner_user_id=OWNER,
                source_type="IMPORT",
            )
            assert ref_created is True
            assert ref.ref_id.startswith("cpr_")

            grant, grant_created = await grants_service.create_data_grant(
                session,
                project_id=source.id,
                data=ProjectDataGrantCreate(
                    target_project_id=target.id,
                    resource_type="COMPOUND",
                    resource_id=compound.id,
                ),
                user=owner,
            )
            await session.commit()
            assert grant_created is True
            assert grant.grant_id.startswith("pdg_")
            assert (
                await grants_service.has_active_grant(
                    session,
                    target_project_id=target.id,
                    resource_type="COMPOUND",
                    resource_id=compound.id,
                )
            ) is True

            records, total = await grants_service.list_data_grants(
                session, project_id=target.id, user=other, direction="incoming"
            )
            assert total == 1
            assert records[0].grant_id == grant.grant_id

            await grants_service.revoke_data_grant(
                session,
                project_id=source.id,
                grant_id=grant.grant_id,
                user=owner,
            )
            await session.commit()
            assert (
                await grants_service.has_active_grant(
                    session,
                    target_project_id=target.id,
                    resource_type="COMPOUND",
                    resource_id=compound.id,
                )
            ) is False

            updated = await grants_service.update_compound_ref(
                session,
                project_id=source.id,
                ref_id=ref.ref_id,
                data=CompoundProjectRefUpdate(
                    visibility="PRIVATE", tags="dm8"
                ),
                user=owner,
            )
            await session.commit()
            assert updated.visibility == "PRIVATE"
            assert updated.tags == "dm8"

            await grants_service.soft_delete_compound_ref(
                session, project_id=source.id, ref_id=ref.ref_id, user=owner
            )
            await session.commit()
            with pytest.raises(NotFoundException):
                await grants_service.load_compound_ref(
                    session, project_id=source.id, ref_id=ref.ref_id
                )
    finally:
        await adapter.dispose()


# ---------------------------------------------------------------------------
# Alembic migration
# ---------------------------------------------------------------------------


def _run_alembic(args: list[str], *, env: dict[str, str]):
    return subprocess.run(
        [sys.executable, "-m", "alembic", "-c", "../../alembic.ini", *args],
        cwd=BACKEND_ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=ALEMBIC_TIMEOUT_SECONDS,
    )


def test_project_data_grant_migration_upgrade_downgrade(tmp_path: Path) -> None:
    db_path = tmp_path / "project_data_grants_migration.db"
    env = os.environ.copy()
    env["DATABASE_URL"] = f"sqlite+aiosqlite:///{db_path.as_posix()}"

    upgrade = _run_alembic(["upgrade", "head"], env=env)
    assert upgrade.returncode == 0, upgrade.stderr or upgrade.stdout

    with sqlite3.connect(db_path) as conn:
        tables = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )
        }
        version = conn.execute("SELECT version_num FROM alembic_version").fetchone()
        indexes = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='index'"
            )
        }
    assert "project_data_grant" in tables
    assert "compound_project_ref" in tables
    assert version == ("20261210_01",)
    assert "ix_project_data_grant_source_created" in indexes
    assert "ix_project_data_grant_target_created" in indexes
    assert "ix_project_data_grant_target_resource" in indexes
    assert "ix_compound_project_ref_project_created" in indexes
    assert "ix_compound_project_ref_compound" in indexes

    downgrade = _run_alembic(["downgrade", "20261207_02"], env=env)
    assert downgrade.returncode == 0, downgrade.stderr or downgrade.stdout
    with sqlite3.connect(db_path) as conn:
        tables_after = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )
        }
        version_after = conn.execute(
            "SELECT version_num FROM alembic_version"
        ).fetchone()
    assert "project_data_grant" not in tables_after
    assert "compound_project_ref" not in tables_after
    assert version_after == ("20261207_02",)

    upgrade_again = _run_alembic(["upgrade", "head"], env=env)
    assert upgrade_again.returncode == 0, upgrade_again.stderr or upgrade_again.stdout
    with sqlite3.connect(db_path) as conn:
        version_final = conn.execute(
            "SELECT version_num FROM alembic_version"
        ).fetchone()
    assert version_final == ("20261210_01",)


def test_project_data_grant_migration_offline_sql(tmp_path: Path) -> None:
    """``alembic upgrade/downgrade ... --sql`` 不得因 ``inspect`` 抛异常。"""
    env = os.environ.copy()
    env["DATABASE_URL"] = (
        f"sqlite+aiosqlite:///{(tmp_path / 'offline_grants.db').as_posix()}"
    )

    offline = _run_alembic(
        ["upgrade", "20261207_02:20261207_03", "--sql"], env=env
    )
    assert offline.returncode == 0, offline.stderr or offline.stdout
    sql = offline.stdout
    assert "CREATE TABLE project_data_grant" in sql
    assert "CREATE TABLE compound_project_ref" in sql
    assert "ix_project_data_grant_source_created" in sql
    assert "ix_project_data_grant_target_resource" in sql
    assert "uq_compound_project_ref_project_compound" in sql

    downgrade = _run_alembic(
        ["downgrade", "20261207_03:20261207_02", "--sql"], env=env
    )
    assert downgrade.returncode == 0, downgrade.stderr or downgrade.stdout
    downgrade_sql = downgrade.stdout
    assert "DROP TABLE compound_project_ref" in downgrade_sql
    assert "DROP TABLE project_data_grant" in downgrade_sql
