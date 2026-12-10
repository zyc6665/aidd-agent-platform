"""专利 / 既有分子排除清单测试（MOL-02-7 / G2）。

覆盖：

* 清单 CRUD、分页筛选、软删除与条目分页/删除；
* 乐观锁 ``version`` 冲突返回 409，PATCH 对 NOT NULL 字段显式 ``null`` 返回 422；
* 批量导入 SMILES / ``compound_id``，非法 SMILES 按行号汇总为 422；
* Tanimoto 相似度过滤：精确命中（``>=`` 边界）、MACCS 指纹、条目级阈值覆盖；
* 项目 RBAC 隔离（viewer 只读、outsider 404、admin 例外）；
* 项目删除时显式清理 ``exclusion_item`` / ``exclusion_list``；
* 达梦 8 异步会话适配器（``Dm8AsyncSessionAdapter``）上的完整往返；
* Alembic 迁移 ``upgrade head`` -> ``downgrade 20261207_01`` -> ``upgrade head``
  以及离线 ``--sql``。
"""

from __future__ import annotations

import os
import sqlite3
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
import pytest_asyncio
from fastapi import Header, HTTPException
from sqlalchemy import create_engine, func, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool, StaticPool

PROJECT_ROOT = Path(__file__).resolve().parents[1]
BACKEND_ROOT = PROJECT_ROOT / "apps" / "api"
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from app.auth.dependencies import get_current_user  # noqa: E402
from app.common.exceptions import NotFoundException  # noqa: E402
from app.database.base import Base  # noqa: E402
from app.database.dm8_async import (  # noqa: E402
    Dm8AsyncEngineAdapter,
    Dm8AsyncSessionAdapter,
)
from app.database.session import get_db  # noqa: E402
from app.main import app  # noqa: E402
from app.models.compounds import Candidate, Compound  # noqa: E402
from app.models.exclusions import ExclusionItem, ExclusionList  # noqa: E402
from app.models.projects import Organization, Project, ProjectMember  # noqa: E402
from app.models.users import User, UserRole, UserStatus  # noqa: E402
from app.schemas.exclusions import (  # noqa: E402
    ExclusionItemCreate,
    ExclusionListCreate,
    ExclusionListUpdate,
)
from app.services import exclusions as exclusions_service  # noqa: E402

OWNER = "owner"
VIEWER = "viewer"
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
        await session.execute(text("PRAGMA foreign_keys=ON"))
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
        OUTSIDER: await _create_user(db_session, "outsider@example.com"),
        ADMIN: await _create_user(
            db_session, "admin@example.com", role=UserRole.ADMIN.value
        ),
    }


@pytest_asyncio.fixture
async def project(db_session: AsyncSession, users: dict[str, User]) -> Project:
    organization = Organization(name="Design Lab", slug="design-lab")
    db_session.add(organization)
    await db_session.flush()
    project = Project(
        organization_id=organization.id,
        created_by=users[OWNER].id,
        name="Patent exclusion program",
        status="active",
    )
    db_session.add(project)
    await db_session.flush()
    db_session.add(
        ProjectMember(project_id=project.id, user_id=users[OWNER].id, role="owner")
    )
    db_session.add(
        ProjectMember(project_id=project.id, user_id=users[VIEWER].id, role="viewer")
    )
    await db_session.commit()
    await db_session.refresh(project)
    return project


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


async def _create_list(client, project_id: str, user: str = OWNER, **overrides):
    payload = {
        "list_name": "专利排除清单",
        "description": "覆盖专利与既有分子",
        "source_type": "PATENT",
        "similarity_threshold": 0.7,
        "fingerprint_type": "ECFP4",
        "items": [{"smiles": "CCO"}],
    }
    payload.update(overrides)
    return await client.post(
        f"/api/v1/projects/{project_id}/exclusion-lists",
        json=payload,
        headers=_headers(user),
    )


# ---------------------------------------------------------------------------
# CRUD / filters / soft delete
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_exclusion_list_crud_and_filters(api_client, project) -> None:
    created = await _create_list(
        api_client,
        project.id,
        items=[{"smiles": "CCO"}, {"smiles": "c1ccccc1"}],
    )
    assert created.status_code == 200
    record = created.json()["data"]
    assert record["exclusion_list_id"].startswith("exl_")
    assert record["project_id"] == project.id
    assert record["source_type"] == "PATENT"
    assert record["fingerprint_type"] == "ECFP4"
    assert record["status"] == "ACTIVE"
    assert record["similarity_threshold"] == 0.7
    assert record["item_count"] == 2
    assert record["version"] == 1
    assert record["deleted_at"] is None
    assert record["created_at"].endswith("Z")
    list_id = record["exclusion_list_id"]

    detail = await api_client.get(
        f"/api/v1/exclusion-lists/{list_id}", headers=_headers(VIEWER)
    )
    assert detail.status_code == 200
    assert detail.json()["data"]["item_count"] == 2

    listed = await api_client.get(
        f"/api/v1/projects/{project.id}/exclusion-lists",
        headers=_headers(VIEWER),
    )
    assert listed.status_code == 200
    assert listed.json()["data"]["total"] == 1

    filtered = await api_client.get(
        f"/api/v1/projects/{project.id}/exclusion-lists",
        params={"keyword": "专利", "status": "ACTIVE", "source_type": "PATENT"},
        headers=_headers(OWNER),
    )
    assert filtered.status_code == 200
    assert filtered.json()["data"]["total"] == 1

    missed = await api_client.get(
        f"/api/v1/projects/{project.id}/exclusion-lists",
        params={"keyword": "不存在"},
        headers=_headers(OWNER),
    )
    assert missed.status_code == 200
    assert missed.json()["data"]["total"] == 0

    items = await api_client.get(
        f"/api/v1/exclusion-lists/{list_id}/items",
        params={"page": 1, "page_size": 10},
        headers=_headers(VIEWER),
    )
    assert items.status_code == 200
    assert items.json()["data"]["total"] == 2
    entry = items.json()["data"]["items"][0]
    assert entry["exclusion_item_id"].startswith("exi_")
    assert len(entry["inchikey"]) == 27
    assert entry["structure_text"]

    updated = await api_client.patch(
        f"/api/v1/exclusion-lists/{list_id}",
        json={
            "version": 1,
            "list_name": "专利排除清单 v2",
            "similarity_threshold": 0.85,
            "description": None,
        },
        headers=_headers(OWNER),
    )
    assert updated.status_code == 200
    assert updated.json()["data"]["version"] == 2
    assert updated.json()["data"]["list_name"] == "专利排除清单 v2"
    assert updated.json()["data"]["similarity_threshold"] == 0.85
    assert updated.json()["data"]["description"] is None

    deleted = await api_client.delete(
        f"/api/v1/exclusion-lists/{list_id}", headers=_headers(OWNER)
    )
    assert deleted.status_code == 200
    assert deleted.json()["data"]["version"] == 3

    gone = await api_client.get(
        f"/api/v1/exclusion-lists/{list_id}", headers=_headers(OWNER)
    )
    assert gone.status_code == 404

    listed_after = await api_client.get(
        f"/api/v1/projects/{project.id}/exclusion-lists",
        headers=_headers(OWNER),
    )
    assert listed_after.json()["data"]["total"] == 0

    items_gone = await api_client.get(
        f"/api/v1/exclusion-lists/{list_id}/items", headers=_headers(OWNER)
    )
    assert items_gone.status_code == 404


@pytest.mark.asyncio
async def test_update_optimistic_lock_conflict(api_client, project) -> None:
    created = await _create_list(api_client, project.id, items=[])
    list_id = created.json()["data"]["exclusion_list_id"]

    first = await api_client.patch(
        f"/api/v1/exclusion-lists/{list_id}",
        json={"version": 1, "status": "INACTIVE"},
        headers=_headers(OWNER),
    )
    assert first.status_code == 200
    assert first.json()["data"]["version"] == 2

    stale = await api_client.patch(
        f"/api/v1/exclusion-lists/{list_id}",
        json={"version": 1, "status": "ACTIVE"},
        headers=_headers(OWNER),
    )
    assert stale.status_code == 409


@pytest.mark.asyncio
async def test_patch_rejects_explicit_null_for_non_nullable_fields(
    api_client, project
) -> None:
    created = await _create_list(api_client, project.id, items=[])
    list_id = created.json()["data"]["exclusion_list_id"]

    for payload in (
        {"version": 1, "list_name": None},
        {"version": 1, "similarity_threshold": None},
        {"version": 1, "fingerprint_type": None},
        {"version": 1, "status": None},
        {"version": 1},
    ):
        response = await api_client.patch(
            f"/api/v1/exclusion-lists/{list_id}",
            json=payload,
            headers=_headers(OWNER),
        )
        assert response.status_code == 422, payload


# ---------------------------------------------------------------------------
# Items: batch import, invalid SMILES, compound reference, delete
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_batch_add_items_invalid_smiles_and_compound_reference(
    api_client, db_session, project, users
) -> None:
    created = await _create_list(api_client, project.id, items=[])
    list_id = created.json()["data"]["exclusion_list_id"]

    invalid = await api_client.post(
        f"/api/v1/exclusion-lists/{list_id}/items",
        json={"items": [{"smiles": "CCO"}, {"smiles": "C1CC("}]},
        headers=_headers(OWNER),
    )
    assert invalid.status_code == 422
    errors = invalid.json()["detail"]["errors"]
    assert [error["index"] for error in errors] == [1]
    assert errors[0]["smiles"] == "C1CC("

    after_invalid = await api_client.get(
        f"/api/v1/exclusion-lists/{list_id}/items", headers=_headers(OWNER)
    )
    assert after_invalid.json()["data"]["total"] == 0

    compound = Compound(
        inchikey="LFQSCWFLJHTTHZ-UHFFFAOYSA-N",
        canonical_smiles="CCO",
        name="ethanol",
        created_by=users[OWNER].id,
        props={},
    )
    db_session.add(compound)
    await db_session.flush()
    db_session.add(
        Candidate(
            project_id=project.id,
            created_by=users[OWNER].id,
            candidate_type="SMALL_MOLECULE",
            compound_id=compound.id,
            source="DESIGN",
        )
    )
    await db_session.commit()

    added = await api_client.post(
        f"/api/v1/exclusion-lists/{list_id}/items",
        json={
            "items": [
                {"smiles": "CCN", "similarity_threshold": 0.9, "note": "同类骨架"},
                {"compound_id": compound.id},
                {"structure_text": "not-a-smiles"},
            ]
        },
        headers=_headers(OWNER),
    )
    assert added.status_code == 200
    payload = added.json()["data"]
    assert payload["added_count"] == 3
    assert payload["exclusion_list_id"] == list_id
    by_source = {item["structure_text"]: item for item in payload["items"]}
    assert by_source["CCN"]["similarity_threshold"] == 0.9
    assert by_source["CCN"]["note"] == "同类骨架"
    compound_item = next(
        item for item in payload["items"] if item["compound_id"] == compound.id
    )
    assert compound_item["structure_text"] == "CCO"
    assert compound_item["inchikey"] == "LFQSCWFLJHTTHZ-UHFFFAOYSA-N"
    raw_item = next(
        item for item in payload["items"] if item["structure_text"] == "not-a-smiles"
    )
    assert raw_item["inchikey"] is None

    unknown_compound = await api_client.post(
        f"/api/v1/exclusion-lists/{list_id}/items",
        json={"items": [{"compound_id": "cmp_missing"}]},
        headers=_headers(OWNER),
    )
    assert unknown_compound.status_code == 404

    detail = await api_client.get(
        f"/api/v1/exclusion-lists/{list_id}", headers=_headers(OWNER)
    )
    assert detail.json()["data"]["item_count"] == 3

    removed = await api_client.delete(
        f"/api/v1/exclusion-lists/{list_id}/items/{by_source['CCN']['exclusion_item_id']}",
        headers=_headers(OWNER),
    )
    assert removed.status_code == 200
    assert removed.json()["data"]["exclusion_item_id"] == by_source["CCN"]["exclusion_item_id"]

    missing = await api_client.delete(
        f"/api/v1/exclusion-lists/{list_id}/items/{by_source['CCN']['exclusion_item_id']}",
        headers=_headers(OWNER),
    )
    assert missing.status_code == 404

    items_after = await api_client.get(
        f"/api/v1/exclusion-lists/{list_id}/items", headers=_headers(OWNER)
    )
    assert items_after.json()["data"]["total"] == 2


@pytest.mark.asyncio
async def test_compound_reference_requires_project_visibility(
    api_client, db_session, project, users
) -> None:
    """``compound_id`` 必须是本项目候选物引用到的化合物；管理员旁路。"""
    visible = Compound(
        inchikey="LFQSCWFLJHTTHZ-UHFFFAOYSA-N",
        canonical_smiles="CCO",
        name="ethanol",
        created_by=users[OWNER].id,
        props={},
    )
    foreign = Compound(
        inchikey="VNWKTOKETHGBQD-UHFFFAOYSA-N",
        canonical_smiles="C",
        name="methane",
        created_by=users[OWNER].id,
        props={},
    )
    db_session.add_all([visible, foreign])
    await db_session.flush()
    db_session.add(
        Candidate(
            project_id=project.id,
            created_by=users[OWNER].id,
            candidate_type="SMALL_MOLECULE",
            compound_id=visible.id,
            source="DESIGN",
        )
    )
    await db_session.commit()

    created = await _create_list(api_client, project.id, items=[])
    list_id = created.json()["data"]["exclusion_list_id"]

    foreign_only = await api_client.post(
        f"/api/v1/exclusion-lists/{list_id}/items",
        json={"items": [{"compound_id": foreign.id}]},
        headers=_headers(OWNER),
    )
    assert foreign_only.status_code == 404

    # 「全局不存在」与「存在但不在本项目」必须给出完全相同的 404 文案，
    # 否则调用方可以据此探测其他项目的化合物 ID。
    missing_compound = await api_client.post(
        f"/api/v1/exclusion-lists/{list_id}/items",
        json={"items": [{"compound_id": "cmp_missing"}]},
        headers=_headers(OWNER),
    )
    assert missing_compound.status_code == 404
    assert (
        missing_compound.json()["message"]
        == foreign_only.json()["message"]
        == "化合物不存在"
    )

    # 同时提供 smiles 也不能绕过 compound_id 的项目可见性校验。
    foreign_with_smiles = await api_client.post(
        f"/api/v1/exclusion-lists/{list_id}/items",
        json={"items": [{"compound_id": foreign.id, "smiles": "CCO"}]},
        headers=_headers(OWNER),
    )
    assert foreign_with_smiles.status_code == 404

    visible_item = await api_client.post(
        f"/api/v1/exclusion-lists/{list_id}/items",
        json={"items": [{"compound_id": visible.id}]},
        headers=_headers(OWNER),
    )
    assert visible_item.status_code == 200
    assert visible_item.json()["data"]["items"][0]["inchikey"] == visible.inchikey

    admin_item = await api_client.post(
        f"/api/v1/exclusion-lists/{list_id}/items",
        json={"items": [{"compound_id": foreign.id}]},
        headers=_headers(ADMIN),
    )
    assert admin_item.status_code == 200
    assert admin_item.json()["data"]["items"][0]["structure_text"] == "C"


# ---------------------------------------------------------------------------
# Similarity filter
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_filter_exact_match_and_threshold_boundary(api_client, project) -> None:
    created = await _create_list(
        api_client,
        project.id,
        similarity_threshold=1.0,
        items=[{"smiles": "CCO"}],
    )
    list_id = created.json()["data"]["exclusion_list_id"]

    exact = await api_client.post(
        f"/api/v1/exclusion-lists/{list_id}:filter",
        json={"smiles_list": ["CCO", "CCN"]},
        headers=_headers(VIEWER),
    )
    assert exact.status_code == 200
    data = exact.json()["data"]
    assert data["summary"] == {"total": 2, "passed": 1, "excluded": 1}
    assert [item["canonical_smiles"] for item in data["excluded"]] == ["CCO"]
    assert data["excluded"][0]["similarity"] == 1.0
    assert data["excluded"][0]["threshold"] == 1.0
    assert data["excluded"][0]["matched_item_id"].startswith("exi_")
    assert data["excluded"][0]["matched_inchikey"]
    assert [item["canonical_smiles"] for item in data["passed"]] == ["CCN"]

    invalid = await api_client.post(
        f"/api/v1/exclusion-lists/{list_id}:filter",
        json={"smiles_list": ["CCO", "C1CC("]},
        headers=_headers(VIEWER),
    )
    assert invalid.status_code == 422
    assert invalid.json()["detail"]["errors"][0]["index"] == 1

    unknown = await api_client.post(
        "/api/v1/exclusion-lists/exl_missing:filter",
        json={"smiles_list": ["CCO"]},
        headers=_headers(VIEWER),
    )
    assert unknown.status_code == 404


@pytest.mark.asyncio
async def test_filter_per_item_threshold_override(api_client, project) -> None:
    created = await _create_list(
        api_client,
        project.id,
        similarity_threshold=0.7,
        items=[{"smiles": "CCN", "similarity_threshold": 0.3}],
    )
    list_id = created.json()["data"]["exclusion_list_id"]

    response = await api_client.post(
        f"/api/v1/exclusion-lists/{list_id}:filter",
        json={"smiles_list": ["CCN", "CCCC", "c1ccccc1"]},
        headers=_headers(VIEWER),
    )
    assert response.status_code == 200
    data = response.json()["data"]
    # CCN 精确命中；CCCC 与 CCN 的 ECFP4 相似度 0.375：默认阈值 0.7 本应放行，
    # 条目级阈值 0.3 使其被剔除；苯与 CCN 相似度 0，任何阈值都放行。
    assert data["summary"] == {"total": 3, "passed": 1, "excluded": 2}
    excluded = {item["canonical_smiles"]: item for item in data["excluded"]}
    assert excluded["CCN"]["similarity"] == 1.0
    assert excluded["CCCC"]["similarity"] == 0.375
    assert excluded["CCCC"]["threshold"] == 0.3
    assert data["passed"][0]["canonical_smiles"] == "c1ccccc1"


@pytest.mark.asyncio
async def test_filter_uses_maccs_fingerprint(api_client, project) -> None:
    created = await _create_list(
        api_client,
        project.id,
        fingerprint_type="MACCS",
        similarity_threshold=0.35,
        items=[{"smiles": "CCO"}],
    )
    list_id = created.json()["data"]["exclusion_list_id"]

    response = await api_client.post(
        f"/api/v1/exclusion-lists/{list_id}:filter",
        json={"smiles_list": ["CCN"]},
        headers=_headers(VIEWER),
    )
    assert response.status_code == 200
    excluded = response.json()["data"]["excluded"]
    assert len(excluded) == 1
    assert excluded[0]["similarity"] == 0.357143
    assert excluded[0]["threshold"] == 0.35


@pytest.mark.asyncio
async def test_filter_parses_molblock_reference(api_client, project) -> None:
    """非 SMILES 的 SDF/MolBlock 参考条目要能兜底计算指纹。"""
    from rdkit import Chem

    from app.chemistry.molecule_properties import describe_smiles

    block = Chem.MolToMolBlock(Chem.MolFromSmiles("CCO"))
    created = await _create_list(
        api_client,
        project.id,
        similarity_threshold=1.0,
        items=[{"structure_text": block}],
    )
    list_id = created.json()["data"]["exclusion_list_id"]

    response = await api_client.post(
        f"/api/v1/exclusion-lists/{list_id}:filter",
        json={"smiles_list": ["CCO"]},
        headers=_headers(VIEWER),
    )
    assert response.status_code == 200
    data = response.json()["data"]
    assert data["summary"] == {"total": 1, "passed": 0, "excluded": 1}
    assert data["excluded"][0]["similarity"] == 1.0
    # MolBlock 条目入库时没有 InChIKey；过滤时会从已解析分子现算。
    assert data["excluded"][0]["matched_inchikey"] == describe_smiles("CCO").inchikey
    assert data["unusable_reference_count"] == 0
    assert data["warnings"] == []


@pytest.mark.parametrize(
    "force_v3000", [False, True], ids=["v2000", "v3000"]
)
@pytest.mark.parametrize("newline", ["\n", "\r\n"], ids=["lf", "crlf"])
@pytest.mark.asyncio
async def test_filter_molblock_title_containing_version_marker(
    api_client, project, force_v3000: bool, newline: str
) -> None:
    """标题行含 V2000/V3000 字样不能被误认成 counts 行。"""
    from rdkit import Chem

    marker = "V3000" if force_v3000 else "V2000"
    lines = Chem.MolToMolBlock(
        Chem.MolFromSmiles("CCO"), forceV3000=force_v3000
    ).splitlines()
    lines[0] = f"structure imported from {marker} archive"
    block = newline.join(lines) + newline

    created = await _create_list(
        api_client,
        project.id,
        similarity_threshold=1.0,
        items=[{"structure_text": block}],
    )
    list_id = created.json()["data"]["exclusion_list_id"]

    response = await api_client.post(
        f"/api/v1/exclusion-lists/{list_id}:filter",
        json={"smiles_list": ["CCO"]},
        headers=_headers(VIEWER),
    )
    assert response.status_code == 200
    data = response.json()["data"]
    assert data["summary"] == {"total": 1, "passed": 0, "excluded": 1}
    assert data["excluded"][0]["similarity"] == 1.0
    assert data["unusable_reference_count"] == 0
    assert data["warnings"] == []


@pytest.mark.asyncio
async def test_filter_molblock_title_itself_looks_like_counts_line(
    api_client, project
) -> None:
    """标题行本身长得像 counts 行时，头部完整就不能再「修复」。

    回归：旧实现取「第一个 counts 行」，标题行 ``1 0 0 V2000`` 会让它误判成
    缺头 MolBlock，再前置三行空行后整个记录错位。
    """
    from rdkit import Chem

    lines = Chem.MolToMolBlock(Chem.MolFromSmiles("CCO")).splitlines()
    lines[0] = "1 0 0 V2000"
    block = "\n".join(lines) + "\n"

    created = await _create_list(
        api_client,
        project.id,
        similarity_threshold=1.0,
        items=[{"structure_text": block}],
    )
    list_id = created.json()["data"]["exclusion_list_id"]

    response = await api_client.post(
        f"/api/v1/exclusion-lists/{list_id}:filter",
        json={"smiles_list": ["CCO"]},
        headers=_headers(VIEWER),
    )
    assert response.status_code == 200
    data = response.json()["data"]
    assert data["summary"] == {"total": 1, "passed": 0, "excluded": 1}
    assert data["excluded"][0]["similarity"] == 1.0
    assert data["unusable_reference_count"] == 0


@pytest.mark.asyncio
async def test_filter_explicit_hydrogen_molblock_matches_smiles(
    api_client, project
) -> None:
    """带显式氢的 MolBlock 与同结构 SMILES 必须得到一致指纹。"""
    from rdkit import Chem

    smiles_molecule = Chem.MolFromSmiles("CCO")
    block = Chem.MolToMolBlock(Chem.AddHs(smiles_molecule))
    # 确认 MolBlock 里确实带显式氢（9 个原子 vs 重原子骨架 3 个）。
    assert (
        Chem.MolFromMolBlock(block, sanitize=True, removeHs=False).GetNumAtoms()
        > smiles_molecule.GetNumAtoms()
    )

    created = await _create_list(
        api_client,
        project.id,
        similarity_threshold=1.0,
        items=[{"structure_text": block}],
    )
    list_id = created.json()["data"]["exclusion_list_id"]

    response = await api_client.post(
        f"/api/v1/exclusion-lists/{list_id}:filter",
        json={"smiles_list": ["CCO"]},
        headers=_headers(VIEWER),
    )
    assert response.status_code == 200
    data = response.json()["data"]
    assert data["summary"] == {"total": 1, "passed": 0, "excluded": 1}
    assert data["excluded"][0]["similarity"] == 1.0
    assert data["unusable_reference_count"] == 0
    assert data["warnings"] == []


@pytest.mark.asyncio
async def test_filter_derives_missing_inchikey_for_all_zero_maccs(
    api_client, db_session, project
) -> None:
    """全零 MACCS 条目没有落库 InChIKey 时，过滤阶段现算并精确命中。"""
    from rdkit import Chem

    from app.chemistry.molecule_properties import describe_smiles

    # H2 的 MACCS 指纹为全零；Tanimoto 因此恒为 0，只能靠 InChIKey 精确匹配。
    block = Chem.MolToMolBlock(Chem.MolFromSmiles("[H][H]"))
    created = await _create_list(
        api_client,
        project.id,
        fingerprint_type="MACCS",
        similarity_threshold=1.0,
        items=[{"structure_text": block}],
    )
    list_id = created.json()["data"]["exclusion_list_id"]
    item = await db_session.scalar(
        select(ExclusionItem).where(ExclusionItem.exclusion_list_id == list_id)
    )
    assert item is not None and item.inchikey is None

    response = await api_client.post(
        f"/api/v1/exclusion-lists/{list_id}:filter",
        json={"smiles_list": ["[H][H]"]},
        headers=_headers(VIEWER),
    )
    assert response.status_code == 200
    data = response.json()["data"]
    assert data["summary"] == {"total": 1, "passed": 0, "excluded": 1}
    assert data["excluded"][0]["similarity"] == 1.0
    assert data["excluded"][0]["matched_inchikey"] == describe_smiles("[H][H]").inchikey
    assert data["unusable_reference_count"] == 0
    assert data["warnings"] == []


@pytest.mark.asyncio
async def test_filter_rejects_multi_record_sdf_reference(api_client, project) -> None:
    """多记录 SDF 不能静默只取第一条；条目应计入不可用参考并告警。"""
    from rdkit import Chem

    first = Chem.MolToMolBlock(Chem.MolFromSmiles("CCO"))
    second = Chem.MolToMolBlock(Chem.MolFromSmiles("CCN"))
    created = await _create_list(
        api_client,
        project.id,
        similarity_threshold=0.0,
        items=[{"structure_text": f"{first}$$$$\n{second}$$$$\n"}],
    )
    list_id = created.json()["data"]["exclusion_list_id"]

    response = await api_client.post(
        f"/api/v1/exclusion-lists/{list_id}:filter",
        json={"smiles_list": ["CCO"]},
        headers=_headers(VIEWER),
    )
    assert response.status_code == 200
    data = response.json()["data"]
    assert data["summary"] == {"total": 1, "passed": 1, "excluded": 0}
    assert data["unusable_reference_count"] == 1
    assert len(data["warnings"]) == 1
    assert "无法解析" in data["warnings"][0]["reason"]


@pytest.mark.asyncio
async def test_filter_molblock_with_smiles_shaped_title_uses_body(
    api_client, db_session, project
) -> None:
    """MolBlock 标题行是合法 SMILES 时，必须解析结构体而不是标题。"""
    from rdkit import Chem

    from app.chemistry.molecule_properties import describe_smiles

    lines = Chem.MolToMolBlock(Chem.MolFromSmiles("c1ccccc1")).splitlines()
    lines[0] = "CCO"
    block = "\n".join(lines) + "\n"

    created = await _create_list(
        api_client,
        project.id,
        similarity_threshold=1.0,
        items=[{"structure_text": block}],
    )
    list_id = created.json()["data"]["exclusion_list_id"]
    item = await db_session.scalar(
        select(ExclusionItem).where(ExclusionItem.exclusion_list_id == list_id)
    )
    assert item is not None
    # 导入时不能把标题行 CCO 当成整个结构；原文与空 InChIKey 都保留。
    assert item.structure_text.startswith("CCO\n")
    assert item.inchikey is None

    response = await api_client.post(
        f"/api/v1/exclusion-lists/{list_id}:filter",
        json={"smiles_list": ["CCO", "c1ccccc1"]},
        headers=_headers(VIEWER),
    )
    assert response.status_code == 200
    data = response.json()["data"]
    assert data["summary"] == {"total": 2, "passed": 1, "excluded": 1}
    assert data["passed"][0]["canonical_smiles"] == "CCO"
    assert data["excluded"][0]["canonical_smiles"] == "c1ccccc1"
    assert data["excluded"][0]["similarity"] == 1.0
    assert data["excluded"][0]["matched_inchikey"] == describe_smiles(
        "c1ccccc1"
    ).inchikey
    assert data["unusable_reference_count"] == 0
    assert data["warnings"] == []


@pytest.mark.asyncio
async def test_filter_multi_record_sdf_with_smiles_shaped_titles_is_rejected(
    api_client, db_session, project
) -> None:
    """多记录 SDF 的标题行是合法 SMILES 时，仍必须拒绝而不是只取标题。"""
    from rdkit import Chem

    def titled_block(smiles: str) -> str:
        lines = Chem.MolToMolBlock(Chem.MolFromSmiles(smiles)).splitlines()
        lines[0] = smiles
        return "\n".join(lines) + "\n"

    multi = f"{titled_block('CCO')}$$$$\n{titled_block('CCN')}$$$$\n"
    created = await _create_list(
        api_client,
        project.id,
        similarity_threshold=0.0,
        items=[{"structure_text": multi}],
    )
    list_id = created.json()["data"]["exclusion_list_id"]
    item = await db_session.scalar(
        select(ExclusionItem).where(ExclusionItem.exclusion_list_id == list_id)
    )
    assert item is not None
    assert "$$$$" in item.structure_text
    assert item.inchikey is None

    response = await api_client.post(
        f"/api/v1/exclusion-lists/{list_id}:filter",
        json={"smiles_list": ["CCO", "CCN"]},
        headers=_headers(VIEWER),
    )
    assert response.status_code == 200
    data = response.json()["data"]
    assert data["summary"] == {"total": 2, "passed": 2, "excluded": 0}
    assert data["unusable_reference_count"] == 1
    assert len(data["warnings"]) == 1
    assert "无法解析" in data["warnings"][0]["reason"]


@pytest.mark.asyncio
async def test_filter_single_sdf_allows_inline_dollar_marker_in_property(
    api_client, project
) -> None:
    """单条 SDF 的属性值里出现 ``$$$$`` 子串时，不应被误判为多记录。"""
    from rdkit import Chem

    block = Chem.MolToMolBlock(Chem.MolFromSmiles("CCO"))
    sdf = f"{block}> <NOTE>\ncontains $$$$ inline\n\n$$$$\n"

    created = await _create_list(
        api_client,
        project.id,
        similarity_threshold=1.0,
        items=[{"structure_text": sdf}],
    )
    list_id = created.json()["data"]["exclusion_list_id"]

    response = await api_client.post(
        f"/api/v1/exclusion-lists/{list_id}:filter",
        json={"smiles_list": ["CCO"]},
        headers=_headers(VIEWER),
    )
    assert response.status_code == 200
    data = response.json()["data"]
    assert data["summary"] == {"total": 1, "passed": 0, "excluded": 1}
    assert data["excluded"][0]["similarity"] == 1.0
    assert data["unusable_reference_count"] == 0
    assert data["warnings"] == []


@pytest.mark.asyncio
async def test_filter_exact_inchikey_wins_and_reports_unusable_reference(
    api_client, db_session, project
) -> None:
    """InChIKey 精确匹配先于指纹；无指纹的条目显式计入 warnings。"""
    from app.chemistry.molecule_properties import describe_smiles

    # 条目来自无法解析的原始文本，但保留可信 InChIKey（例如离线登记）。
    created = await _create_list(
        api_client,
        project.id,
        similarity_threshold=1.0,
        items=[{"structure_text": "not-a-smiles"}],
    )
    list_id = created.json()["data"]["exclusion_list_id"]
    item = await db_session.scalar(
        select(ExclusionItem).where(ExclusionItem.exclusion_list_id == list_id)
    )
    item.inchikey = describe_smiles("CCO").inchikey
    await db_session.commit()

    response = await api_client.post(
        f"/api/v1/exclusion-lists/{list_id}:filter",
        json={"smiles_list": ["CCO", "CCN"]},
        headers=_headers(VIEWER),
    )
    assert response.status_code == 200
    data = response.json()["data"]
    assert data["summary"] == {"total": 2, "passed": 1, "excluded": 1}
    assert data["excluded"][0]["canonical_smiles"] == "CCO"
    assert data["excluded"][0]["similarity"] == 1.0
    assert data["unusable_reference_count"] == 1
    assert data["warnings"][0]["exclusion_item_id"] == item.exclusion_item_id
    assert "无法解析" in data["warnings"][0]["reason"]


@pytest.mark.asyncio
async def test_filter_compares_unrounded_similarity(
    api_client, project, monkeypatch
) -> None:
    """阈值比较必须用未舍入值：0.6999996 不得因舍入到 0.7 被排除。"""
    created = await _create_list(
        api_client,
        project.id,
        similarity_threshold=0.7,
        items=[{"smiles": "CCN"}],
    )
    list_id = created.json()["data"]["exclusion_list_id"]

    monkeypatch.setattr(
        exclusions_service,
        "tanimoto_raw_from_bytes",
        lambda left, right: 0.6999996,
    )

    response = await api_client.post(
        f"/api/v1/exclusion-lists/{list_id}:filter",
        json={"smiles_list": ["CCO"]},
        headers=_headers(VIEWER),
    )
    assert response.status_code == 200
    data = response.json()["data"]
    assert data["summary"] == {"total": 1, "passed": 1, "excluded": 0}


@pytest.mark.asyncio
async def test_filter_parse_cache_hits_and_keeps_semantics(api_client, project) -> None:
    """解析缓存：重复 SMILES / 重复过滤命中缓存，结果与首次完全一致；
    非法 SMILES 抛出的异常不进缓存。"""
    exclusions_service.clear_parse_caches()
    created = await _create_list(
        api_client,
        project.id,
        similarity_threshold=1.0,
        items=[{"smiles": "CCO"}],
    )
    list_id = created.json()["data"]["exclusion_list_id"]
    payload = {"smiles_list": ["CCO", "CCN", "CCO"]}

    first = await api_client.post(
        f"/api/v1/exclusion-lists/{list_id}:filter",
        json=payload,
        headers=_headers(VIEWER),
    )
    assert first.status_code == 200, first.text
    cand_info = exclusions_service._parse_candidate_smiles.cache_info()
    ref_info = exclusions_service._parse_reference_structure.cache_info()
    # 第二个 "CCO" 在同一请求内就命中缓存
    assert (cand_info.misses, cand_info.hits) == (2, 1)
    assert ref_info.misses == 1

    second = await api_client.post(
        f"/api/v1/exclusion-lists/{list_id}:filter",
        json=payload,
        headers=_headers(VIEWER),
    )
    assert second.status_code == 200, second.text
    assert second.json()["data"] == first.json()["data"]
    cand_after = exclusions_service._parse_candidate_smiles.cache_info()
    ref_after = exclusions_service._parse_reference_structure.cache_info()
    assert cand_after.misses == cand_info.misses
    assert cand_after.hits == cand_info.hits + 3
    assert ref_after.misses == ref_info.misses
    assert ref_after.hits == ref_info.hits + 1

    # 非法 SMILES：每次都重算并报同样的错，缓存容量不变
    size_before = exclusions_service._parse_candidate_smiles.cache_info().currsize
    bad_responses = []
    for _ in range(2):
        bad = await api_client.post(
            f"/api/v1/exclusion-lists/{list_id}:filter",
            json={"smiles_list": ["C1CC("]},
            headers=_headers(VIEWER),
        )
        assert bad.status_code == 422
        bad_responses.append(bad.json()["detail"]["errors"])
    assert bad_responses[0] == bad_responses[1]
    assert (
        exclusions_service._parse_candidate_smiles.cache_info().currsize == size_before
    )


def test_parse_cache_matches_uncached_computation() -> None:
    """缓存函数与未缓存的原始计算逐字段一致，且返回值不可变。"""
    exclusions_service.clear_parse_caches()
    raw = "OCC"
    canonical, inchikey, fps = exclusions_service._parse_candidate_smiles(raw)
    descriptor = exclusions_service.describe_smiles(raw)
    assert canonical == descriptor.canonical_smiles
    assert inchikey == descriptor.inchikey
    expected_fps = exclusions_service._fingerprints_of(descriptor.canonical_smiles)
    assert fps is not None and tuple(fps) == tuple(expected_fps)
    assert isinstance(fps, tuple)
    assert all(isinstance(part, bytes) for part in fps)
    # 第二次调用命中缓存，返回同一个不可变对象
    assert exclusions_service._parse_candidate_smiles(raw) is not None
    assert exclusions_service._parse_candidate_smiles.cache_info().hits == 1

    ref_fps, ref_inchikey = exclusions_service._parse_reference_structure("CCO")
    assert isinstance(ref_fps, tuple)
    assert ref_inchikey == exclusions_service.describe_smiles("CCO").inchikey
    # 无法解析的结构与未缓存时的判定一致：不可用
    assert exclusions_service._parse_reference_structure("C1CC(") == (None, "")

    exclusions_service.clear_parse_caches()
    assert exclusions_service._parse_candidate_smiles.cache_info().currsize == 0
    assert exclusions_service._parse_reference_structure.cache_info().currsize == 0


def test_parse_cache_bypasses_oversized_reference_structure() -> None:
    """超长结构文本（大型 MolBlock / SDF）照常解析但不进缓存，内存有界。"""
    from rdkit import Chem

    exclusions_service.clear_parse_caches()
    limit = exclusions_service.PARSE_CACHE_MAX_INPUT_LENGTH
    molblock = Chem.MolToMolBlock(Chem.MolFromSmiles("CCO"))
    long_sdf = f"{molblock}> <NOTE>\n{'x' * (limit + 100)}\n\n$$$$\n"
    assert len(long_sdf) > limit

    fps, inchikey = exclusions_service._reference_descriptor(long_sdf)
    assert fps is not None
    assert inchikey == exclusions_service.describe_smiles("CCO").inchikey
    assert (fps, inchikey) == exclusions_service._compute_reference_structure(long_sdf)
    info = exclusions_service._parse_reference_structure.cache_info()
    assert (info.currsize, info.hits, info.misses) == (0, 0, 0)

    # 短输入仍走缓存
    exclusions_service._reference_descriptor("CCO")
    assert exclusions_service._parse_reference_structure.cache_info().currsize == 1
    exclusions_service.clear_parse_caches()


@pytest.mark.asyncio
async def test_filter_oversized_inputs_bypass_cache_with_same_result(
    api_client, project, monkeypatch
) -> None:
    """超过长度上限的输入绕过缓存，过滤结果与走缓存时逐字段一致。"""
    exclusions_service.clear_parse_caches()
    created = await _create_list(
        api_client,
        project.id,
        similarity_threshold=1.0,
        items=[{"smiles": "CCO"}],
    )
    list_id = created.json()["data"]["exclusion_list_id"]
    payload = {"smiles_list": ["CCO", "CCN"]}

    cached = await api_client.post(
        f"/api/v1/exclusion-lists/{list_id}:filter",
        json=payload,
        headers=_headers(VIEWER),
    )
    assert cached.status_code == 200, cached.text

    exclusions_service.clear_parse_caches()
    # 把上限压到 2：所有候选 SMILES 与参考条目都算「超长」
    monkeypatch.setattr(exclusions_service, "PARSE_CACHE_MAX_INPUT_LENGTH", 2)
    bypassed = await api_client.post(
        f"/api/v1/exclusion-lists/{list_id}:filter",
        json=payload,
        headers=_headers(VIEWER),
    )
    assert bypassed.status_code == 200, bypassed.text
    assert bypassed.json()["data"] == cached.json()["data"]
    for cached_fn in (
        exclusions_service._parse_candidate_smiles,
        exclusions_service._parse_reference_structure,
    ):
        info = cached_fn.cache_info()
        assert (info.currsize, info.hits, info.misses) == (0, 0, 0)


@pytest.mark.asyncio
async def test_soft_deleted_list_rejects_item_mutation(api_client, project) -> None:
    created = await _create_list(
        api_client, project.id, items=[{"smiles": "CCO"}]
    )
    list_id = created.json()["data"]["exclusion_list_id"]
    items = await api_client.get(
        f"/api/v1/exclusion-lists/{list_id}/items", headers=_headers(OWNER)
    )
    item_id = items.json()["data"]["items"][0]["exclusion_item_id"]

    deleted = await api_client.delete(
        f"/api/v1/exclusion-lists/{list_id}", headers=_headers(OWNER)
    )
    assert deleted.status_code == 200

    add_after_delete = await api_client.post(
        f"/api/v1/exclusion-lists/{list_id}/items",
        json={"items": [{"smiles": "CCN"}]},
        headers=_headers(OWNER),
    )
    assert add_after_delete.status_code == 404
    delete_after_delete = await api_client.delete(
        f"/api/v1/exclusion-lists/{list_id}/items/{item_id}",
        headers=_headers(OWNER),
    )
    assert delete_after_delete.status_code == 404


# ---------------------------------------------------------------------------
# Project RBAC isolation
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_exclusion_list_project_rbac_isolation(
    api_client, project, users
) -> None:
    created = await _create_list(api_client, project.id, items=[])
    list_id = created.json()["data"]["exclusion_list_id"]

    # viewer 只读：详情 / 列表 / 过滤可以，写操作 403。
    assert (
        await api_client.get(
            f"/api/v1/exclusion-lists/{list_id}", headers=_headers(VIEWER)
        )
    ).status_code == 200
    assert (
        await api_client.post(
            f"/api/v1/exclusion-lists/{list_id}:filter",
            json={"smiles_list": ["CCO"]},
            headers=_headers(VIEWER),
        )
    ).status_code == 200
    assert (await _create_list(api_client, project.id, user=VIEWER)).status_code == 403
    assert (
        await api_client.patch(
            f"/api/v1/exclusion-lists/{list_id}",
            json={"version": 1, "status": "INACTIVE"},
            headers=_headers(VIEWER),
        )
    ).status_code == 403
    assert (
        await api_client.post(
            f"/api/v1/exclusion-lists/{list_id}/items",
            json={"items": [{"smiles": "CCN"}]},
            headers=_headers(VIEWER),
        )
    ).status_code == 403
    assert (
        await api_client.delete(
            f"/api/v1/exclusion-lists/{list_id}", headers=_headers(VIEWER)
        )
    ).status_code == 403

    # outsider 既非成员也非管理员：读与写统一 404，避免探测。
    assert (
        await api_client.get(
            f"/api/v1/exclusion-lists/{list_id}", headers=_headers(OUTSIDER)
        )
    ).status_code == 404
    assert (
        await api_client.get(
            f"/api/v1/projects/{project.id}/exclusion-lists",
            headers=_headers(OUTSIDER),
        )
    ).status_code == 404
    assert (
        await _create_list(api_client, project.id, user=OUTSIDER)
    ).status_code == 404
    assert (
        await api_client.patch(
            f"/api/v1/exclusion-lists/{list_id}",
            json={"version": 1, "status": "INACTIVE"},
            headers=_headers(OUTSIDER),
        )
    ).status_code == 404

    # admin 例外：可读可写（不要求项目成员身份）。
    assert (
        await api_client.get(
            f"/api/v1/exclusion-lists/{list_id}", headers=_headers(ADMIN)
        )
    ).status_code == 200
    admin_update = await api_client.patch(
        f"/api/v1/exclusion-lists/{list_id}",
        json={"version": 1, "status": "INACTIVE"},
        headers=_headers(ADMIN),
    )
    assert admin_update.status_code == 200


# ---------------------------------------------------------------------------
# Project deletion cleanup
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_project_delete_removes_exclusion_lists(
    api_client, db_session, project
) -> None:
    created = await _create_list(
        api_client, project.id, items=[{"smiles": "CCO"}, {"smiles": "CCN"}]
    )
    assert created.status_code == 200

    deleted = await api_client.delete(
        f"/api/v1/projects/{project.id}", headers=_headers(OWNER)
    )
    assert deleted.status_code == 200

    list_count = await db_session.scalar(
        select(func.count()).select_from(ExclusionList)
    )
    item_count = await db_session.scalar(
        select(func.count()).select_from(ExclusionItem)
    )
    assert int(list_count or 0) == 0
    assert int(item_count or 0) == 0


# ---------------------------------------------------------------------------
# DM8 async session adapter round trip
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_dm8_async_session_adapter_exclusion_round_trip(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "dm8_exclusions.db"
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
            ExclusionList.__table__,
            ExclusionItem.__table__,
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
    try:
        async with session_factory() as session:
            organization = Organization(name="DM8 Design Lab", slug="dm8-design")
            session.add(organization)
            await session.flush()
            project = Project(
                organization_id=organization.id,
                created_by=OWNER,
                name="DM8 exclusion program",
                status="active",
            )
            session.add(project)
            await session.flush()
            session.add(
                ProjectMember(project_id=project.id, user_id=OWNER, role="owner")
            )
            await session.commit()

            record = await exclusions_service.create_exclusion_list(
                session,
                project_id=project.id,
                data=ExclusionListCreate(
                    list_name="达梦排除清单",
                    items=[
                        ExclusionItemCreate(smiles="CCO"),
                        ExclusionItemCreate(smiles="CCN", similarity_threshold=0.3),
                    ],
                ),
                user=owner,
            )
            assert record.exclusion_list_id.startswith("exl_")

            loaded, item_count = await exclusions_service.get_exclusion_list(
                session, exclusion_list_id=record.exclusion_list_id, user=owner
            )
            assert item_count == 2

            added = await exclusions_service.add_exclusion_items(
                session,
                exclusion_list_id=record.exclusion_list_id,
                items=[ExclusionItemCreate(smiles="c1ccccc1")],
                user=owner,
            )
            assert len(added) == 1

            filtered = await exclusions_service.filter_smiles_by_exclusion_list(
                session,
                smiles_list=["CCO", "CC(C)C"],
                exclusion_list_ids=[record.exclusion_list_id],
                user=owner,
            )
            assert filtered["summary"] == {"total": 2, "passed": 1, "excluded": 1}
            assert filtered["excluded"][0]["canonical_smiles"] == "CCO"
            assert filtered["excluded"][0]["similarity"] == 1.0

            updated = await exclusions_service.update_exclusion_list(
                session,
                exclusion_list_id=record.exclusion_list_id,
                data=ExclusionListUpdate(version=1, status="INACTIVE"),
                user=owner,
            )
            assert updated.version == 2
            assert updated.status == "INACTIVE"

            await exclusions_service.soft_delete_exclusion_list(
                session,
                exclusion_list_id=record.exclusion_list_id,
                user=owner,
            )
            with pytest.raises(NotFoundException):
                await exclusions_service.load_exclusion_list(
                    session, record.exclusion_list_id, user=owner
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


def test_exclusion_migration_upgrade_downgrade(tmp_path: Path) -> None:
    db_path = tmp_path / "exclusions_migration.db"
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

    assert {"exclusion_list", "exclusion_item"}.issubset(tables)
    assert version is not None and version[0] == "20261210_01"
    assert {
        "ix_exclusion_list_project_created",
        "ix_exclusion_item_list_created",
        "ix_exclusion_item_inchikey",
    }.issubset(indexes)

    downgrade = _run_alembic(["downgrade", "20261207_01"], env=env)
    assert downgrade.returncode == 0, downgrade.stderr or downgrade.stdout

    with sqlite3.connect(db_path) as conn:
        tables_after_downgrade = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )
        }
        version_after_downgrade = conn.execute(
            "SELECT version_num FROM alembic_version"
        ).fetchone()
    assert "exclusion_list" not in tables_after_downgrade
    assert "exclusion_item" not in tables_after_downgrade
    assert (
        version_after_downgrade is not None
        and version_after_downgrade[0] == "20261207_01"
    )

    upgrade_again = _run_alembic(["upgrade", "head"], env=env)
    assert upgrade_again.returncode == 0, upgrade_again.stderr or upgrade_again.stdout

    with sqlite3.connect(db_path) as conn:
        version_again = conn.execute(
            "SELECT version_num FROM alembic_version"
        ).fetchone()
    assert version_again is not None and version_again[0] == "20261210_01"


def test_exclusion_migration_offline_sql(tmp_path: Path) -> None:
    """``alembic upgrade ... --sql`` 不得因 ``inspect`` 抛 NoInspectionAvailable。"""
    env = os.environ.copy()
    env["DATABASE_URL"] = (
        f"sqlite+aiosqlite:///{(tmp_path / 'offline.db').as_posix()}"
    )

    offline = _run_alembic(
        ["upgrade", "20261207_01:20261207_02", "--sql"], env=env
    )
    assert offline.returncode == 0, offline.stderr or offline.stdout
    script = offline.stdout.upper()
    assert "CREATE TABLE EXCLUSION_LIST" in script
    assert "CREATE TABLE EXCLUSION_ITEM" in script
    assert "IX_EXCLUSION_LIST_PROJECT_CREATED" in script
    assert "IX_EXCLUSION_ITEM_LIST_CREATED" in script
    assert "IX_EXCLUSION_ITEM_INCHIKEY" in script

    downgrade = _run_alembic(
        ["downgrade", "20261207_02:20261207_01", "--sql"], env=env
    )
    assert downgrade.returncode == 0, downgrade.stderr or downgrade.stdout
    downgrade_script = downgrade.stdout.upper()
    assert "DROP TABLE EXCLUSION_ITEM" in downgrade_script
    assert "DROP TABLE EXCLUSION_LIST" in downgrade_script
