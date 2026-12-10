"""活性数据与导入批次（PR-2E / DATA-02-3 / DATA-03-4）。

覆盖契约：

1. **导入**：全成功 / 部分成功（逐行 ``import_error``）/ CSV 文本；
   NaN、Inf、越界数值与跨项目引用都变成行级错误，而不是整批 422；
2. **查询**：分页 + 化合物 / 候选物 / 靶点 / 指标编码 / 测定名过滤；
3. **可见性**：同项目里别人 ``PRIVATE`` 引用遮住的分子，其活性记录不出现；
4. **删除**：活性记录软删除；删项目清三张表；删靶点 / 数据集只置空外键；
5. **方言与迁移**：达梦 8 异步会话适配器往返；Alembic 升级 / 回滚 / 离线
   ``--sql``，单头 ``20261210_01``。
"""

from __future__ import annotations

import os
import sqlite3
import subprocess
import sys
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
import pytest_asyncio
from fastapi import Header, HTTPException
from pydantic import ValidationError
from sqlalchemy import create_engine, func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool, StaticPool

PROJECT_ROOT = Path(__file__).resolve().parents[1]
BACKEND_ROOT = PROJECT_ROOT / "apps" / "api"
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

import app.models  # noqa: E402,F401  确保所有模型注册进 Base.metadata
from app.auth.dependencies import get_current_user  # noqa: E402
from app.common.time import utcnow  # noqa: E402
from app.database.base import Base  # noqa: E402
from app.database.dm8_async import (  # noqa: E402
    Dm8AsyncEngineAdapter,
    Dm8AsyncSessionAdapter,
)
from app.database.session import get_db  # noqa: E402
from app.main import app  # noqa: E402
from app.models.activities import (  # noqa: E402
    ActivityRecord,
    ImportBatch,
    ImportError,
)
from app.models.compounds import Candidate, Compound  # noqa: E402
from app.models.files import File  # noqa: E402
from app.models.project_data_grants import CompoundProjectRef  # noqa: E402
from app.models.projects import Organization, Project, ProjectMember  # noqa: E402
from app.models.targets import Target  # noqa: E402
from app.models.uploads import Dataset  # noqa: E402
from app.models.users import User, UserRole, UserStatus  # noqa: E402
from app.schemas.activities import ActivityImportRequest  # noqa: E402
from app.services import activities as activities_service  # noqa: E402
from app.services import datasets as datasets_service  # noqa: E402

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
        # 与生产库同一口径：外键必须真正生效，否则「删父行留下孤儿」的缺陷测不出来。
        from sqlalchemy import text

        await session.execute(text("PRAGMA foreign_keys=ON"))
        yield session
    await engine.dispose()


async def _create_user(
    db: AsyncSession, email: str, *, role: str = UserRole.USER.value
) -> User:
    user = User(
        email=email,
        username=email.split("@")[0],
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


async def _create_project(
    db: AsyncSession,
    owner: User,
    *,
    name: str,
    slug: str,
    members: tuple[User, ...] = (),
) -> Project:
    organization = Organization(name=f"{name} org", slug=f"{slug}-org")
    db.add(organization)
    await db.flush()
    project = Project(
        organization_id=organization.id, created_by=owner.id, name=name, status="active"
    )
    db.add(project)
    await db.flush()
    db.add(ProjectMember(project_id=project.id, user_id=owner.id, role="owner"))
    for member in members:
        db.add(ProjectMember(project_id=project.id, user_id=member.id, role="viewer"))
    await db.commit()
    await db.refresh(project)
    return project


@pytest_asyncio.fixture
async def project(db_session: AsyncSession, users: dict[str, User]) -> Project:
    return await _create_project(
        db_session,
        users[OWNER],
        name="EGFR",
        slug="egfr",
        members=(users[VIEWER],),
    )


@pytest_asyncio.fixture
async def other_project(db_session: AsyncSession, users: dict[str, User]) -> Project:
    return await _create_project(db_session, users[OWNER], name="KRAS", slug="kras")


async def _create_compound(
    db: AsyncSession,
    *,
    owner: User,
    name: str,
    smiles: str,
    inchikey: str,
) -> Compound:
    compound = Compound(
        created_by=owner.id,
        name=name,
        inchikey=inchikey,
        canonical_smiles=smiles,
        props={},
    )
    db.add(compound)
    await db.commit()
    await db.refresh(compound)
    return compound


async def _bind_compound(
    db: AsyncSession,
    *,
    project: Project,
    compound: Compound,
    owner: User,
    visibility: str = "PROJECT",
) -> CompoundProjectRef:
    ref = CompoundProjectRef(
        project_id=project.id,
        compound_id=compound.id,
        owner_user_id=owner.id,
        visibility=visibility,
    )
    db.add(ref)
    await db.commit()
    await db.refresh(ref)
    return ref


async def _create_candidate(
    db: AsyncSession,
    *,
    owner: User,
    project: Project,
    compound: Compound,
    name: str,
) -> Candidate:
    candidate = Candidate(
        project_id=project.id,
        created_by=owner.id,
        candidate_type="SMALL_MOLECULE",
        compound_id=compound.id,
        name=name,
    )
    db.add(candidate)
    await db.commit()
    await db.refresh(candidate)
    return candidate


@pytest_asyncio.fixture
async def references(db_session: AsyncSession, users: dict[str, User], project: Project):
    """两套「化合物 + 项目引用 + 候选物」：一套可见，一套他人 PRIVATE。"""
    visible_compound = await _create_compound(
        db_session,
        owner=users[OWNER],
        name="ethanol",
        smiles="CCO",
        inchikey="LFQSCWFLJHTTHZ-UHFFFAOYSA-N",
    )
    await _bind_compound(
        db_session, project=project, compound=visible_compound, owner=users[OWNER]
    )
    visible_candidate = await _create_candidate(
        db_session,
        owner=users[OWNER],
        project=project,
        compound=visible_compound,
        name="ethanol-candidate",
    )

    private_compound = await _create_compound(
        db_session,
        owner=users[OTHER],
        name="benzene",
        smiles="c1ccccc1",
        inchikey="UHOVQNZJYSORNB-UHFFFAOYSA-N",
    )
    await _bind_compound(
        db_session,
        project=project,
        compound=private_compound,
        owner=users[OTHER],
        visibility="PRIVATE",
    )
    private_candidate = await _create_candidate(
        db_session,
        owner=users[OWNER],
        project=project,
        compound=private_compound,
        name="benzene-candidate",
    )
    return {
        "compound": visible_compound,
        "candidate": visible_candidate,
        "private_compound": private_compound,
        "private_candidate": private_candidate,
    }


@pytest_asyncio.fixture
async def target(db_session: AsyncSession, users: dict[str, User], project: Project) -> Target:
    target = Target(
        project_id=project.id, created_by=users[OWNER].id, name="EGFR kinase"
    )
    db_session.add(target)
    await db_session.commit()
    await db_session.refresh(target)
    return target


@pytest_asyncio.fixture
async def other_target(
    db_session: AsyncSession, users: dict[str, User], other_project: Project
) -> Target:
    target = Target(
        project_id=other_project.id, created_by=users[OWNER].id, name="KRAS G12C"
    )
    db_session.add(target)
    await db_session.commit()
    await db_session.refresh(target)
    return target


@pytest_asyncio.fixture
async def dataset(db_session: AsyncSession, users: dict[str, User], project: Project) -> Dataset:
    dataset = Dataset(
        project_id=project.id,
        created_by=users[OWNER].id,
        name="activity-2026",
        dataset_type="ACTIVITY",
        file_urn="file:test-activity",
        row_count=0,
        summary={},
    )
    db_session.add(dataset)
    await db_session.commit()
    await db_session.refresh(dataset)
    return dataset


@pytest_asyncio.fixture
async def api_client(db_session: AsyncSession, users: dict[str, User]):
    async def override_get_db():
        yield db_session

    async def override_get_current_user(
        authorization: str | None = Header(default=None),
    ) -> User:
        token = (authorization or "").removeprefix("Bearer ")
        if token in users:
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


def _row(
    *,
    metric_code: str = "IC50",
    metric_value: float | str = 12.5,
    assay_name: str = "EGFR inhibition",
    **overrides,
) -> dict:
    payload = {
        "assay_name": assay_name,
        "metric_code": metric_code,
        "metric_value": metric_value,
    }
    payload.update(overrides)
    return payload


async def _import(
    client: httpx.AsyncClient,
    project_id: str,
    *,
    rows: list[dict] | None = None,
    csv_text: str | None = None,
    user: str = OWNER,
    **extra,
) -> httpx.Response:
    payload: dict = dict(extra)
    if rows is not None:
        payload["rows"] = rows
    if csv_text is not None:
        payload["csv_text"] = csv_text
    return await client.post(
        f"/api/v1/projects/{project_id}/activities:import",
        headers=_headers(user),
        json=payload,
    )


async def _count(db: AsyncSession, model) -> int:
    return int(await db.scalar(select(func.count()).select_from(model)) or 0)


# ---------------------------------------------------------------------------
# 导入：全成功 / 部分成功 / CSV
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_import_activities_full_success(
    api_client: httpx.AsyncClient,
    db_session: AsyncSession,
    project: Project,
    references: dict,
    target: Target,
    dataset: Dataset,
) -> None:
    response = await _import(
        api_client,
        project.id,
        dataset_id=dataset.id,
        rows=[
            _row(
                metric_code="ic50",
                metric_value=12.5,
                compound_id=references["compound"].id,
                candidate_id=references["candidate"].id,
                target_id=target.id,
                unit="nM",
                relation_type="<=",
                result_status="valid",
            ),
            _row(
                metric_code="EC50",
                metric_value=3.0,
                assay_name="Cell viability",
                source_type="manual",
            ),
        ],
    )
    assert response.status_code == 200, response.text
    data = response.json()["data"]

    batch = data["batch"]
    assert batch["status"] == "SUCCEEDED"
    assert batch["business_type"] == "ACTIVITY"
    assert batch["total_rows"] == 2
    assert batch["success_rows"] == 2
    assert batch["failed_rows"] == 0
    assert batch["dataset_id"] == dataset.id
    assert batch["operator_name"] == "owner"
    assert data["inserted_count"] == 2
    assert data["errors"] == []
    assert await _count(db_session, ImportBatch) == 1
    assert await _count(db_session, ActivityRecord) == 2
    assert await _count(db_session, ImportError) == 0

    listed = await api_client.get(
        f"/api/v1/projects/{project.id}/activities", headers=_headers(VIEWER)
    )
    assert listed.status_code == 200, listed.text
    payload = listed.json()["data"]
    assert payload["total"] == 2
    first = next(item for item in payload["items"] if item["metric_code"] == "IC50")
    assert first["metric_value"] == 12.5
    assert first["relation_type"] == "<="
    assert first["result_status"] == "VALID"
    assert first["source_type"] == "IMPORT"
    assert first["dataset_id"] == dataset.id
    assert first["import_batch_id"] == batch["import_batch_id"]

    batches = await api_client.get(
        f"/api/v1/projects/{project.id}/import-batches", headers=_headers(OWNER)
    )
    assert batches.status_code == 200, batches.text
    assert batches.json()["data"]["total"] == 1

    detail = await api_client.get(
        f"/api/v1/projects/{project.id}/import-batches/{batch['import_batch_id']}",
        headers=_headers(OWNER),
    )
    assert detail.status_code == 200, detail.text
    assert detail.json()["data"]["error_count"] == 0

    errors = await api_client.get(
        f"/api/v1/projects/{project.id}/import-batches/{batch['import_batch_id']}/errors",
        headers=_headers(OWNER),
    )
    assert errors.status_code == 200, errors.text
    assert errors.json()["data"]["total"] == 0


@pytest.mark.asyncio
async def test_import_partial_success_with_row_errors(
    api_client: httpx.AsyncClient,
    db_session: AsyncSession,
    project: Project,
    references: dict,
    other_target: Target,
) -> None:
    response = await _import(
        api_client,
        project.id,
        rows=[
            _row(metric_code="IC50", metric_value=10.0),
            _row(metric_code="EC50", metric_value=1e12),  # 超出 Numeric(18, 6)
            {"assay_name": "   ", "metric_code": "KI", "metric_value": 1.0},
            _row(metric_value="not-a-number"),
            _row(metric_value=2.0, candidate_id=references["private_candidate"].id),
            _row(metric_value=2.0, target_id=other_target.id),
            _row(metric_value=2.0, compound_id="cmp_does_not_exist"),
            _row(metric_value=2.0, compound_id=""),
            _row(metric_value="NaN"),
        ],
    )
    assert response.status_code == 200, response.text
    data = response.json()["data"]
    batch = data["batch"]
    assert batch["status"] == "PARTIAL_SUCCESS"
    assert batch["total_rows"] == 9
    assert batch["success_rows"] == 2
    assert batch["failed_rows"] == 7
    assert len(data["errors"]) == 7
    codes = {error["error_code"] for error in data["errors"]}
    assert codes == {"INVALID_FIELD", "INVALID_REFERENCE"}
    # 错误行号对应输入顺序（结构化行 1 起）。
    assert [error["row_no"] for error in data["errors"]] == [2, 3, 4, 5, 6, 7, 9]
    assert batch["error_summary"].startswith("共 7 行失败")

    rows = (
        await db_session.execute(
            select(ActivityRecord).where(ActivityRecord.project_id == project.id)
        )
    ).scalars().all()
    assert len(rows) == 2
    # 空串可选 ID 归一成 None，不会触发「不存在」引用错误。
    assert all(row.candidate_id is None and row.target_id is None for row in rows)

    errors = await api_client.get(
        f"/api/v1/projects/{project.id}/import-batches/{batch['import_batch_id']}/errors",
        headers=_headers(OWNER),
    )
    assert errors.status_code == 200, errors.text
    assert errors.json()["data"]["total"] == 7


@pytest.mark.asyncio
async def test_import_csv_rows_and_header_validation(
    api_client: httpx.AsyncClient,
    db_session: AsyncSession,
    project: Project,
) -> None:
    csv_text = (
        "assay_name,metric_code,metric_value,unit,relation_type\n"
        "EGFR inhibition,ic50,8.5,nM,<\n"
        "Cell viability,EC50,oops,uM,=\n"
        "Cytotoxicity,CC50,120,uM,\n"
    )
    response = await _import(
        api_client, project.id, csv_text=csv_text, source_type="api"
    )
    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert data["batch"]["status"] == "PARTIAL_SUCCESS"
    assert data["batch"]["total_rows"] == 3
    assert data["batch"]["success_rows"] == 2
    assert data["batch"]["failed_rows"] == 1
    assert data["errors"][0]["row_no"] == 3  # 表头占第 1 行
    assert data["errors"][0]["column_name"] == "metric_value"

    listed = (
        await db_session.execute(select(ActivityRecord).order_by(ActivityRecord.metric_code))
    ).scalars().all()
    assert [record.metric_code for record in listed] == ["CC50", "IC50"]

    missing_header = await _import(
        api_client, project.id, csv_text="foo,bar\n1,2\n"
    )
    assert missing_header.status_code == 422, missing_header.text

    both = await api_client.post(
        f"/api/v1/projects/{project.id}/activities:import",
        headers=_headers(OWNER),
        json={"rows": [_row()], "csv_text": "assay_name,metric_code,metric_value\n"},
    )
    assert both.status_code == 422, both.text

    neither = await api_client.post(
        f"/api/v1/projects/{project.id}/activities:import",
        headers=_headers(OWNER),
        json={},
    )
    assert neither.status_code == 422, neither.text


@pytest.mark.asyncio
async def test_import_rejects_non_project_dataset(
    api_client: httpx.AsyncClient,
    project: Project,
    other_project: Project,
    users: dict[str, User],
    db_session: AsyncSession,
) -> None:
    foreign_dataset = Dataset(
        project_id=other_project.id,
        created_by=users[OWNER].id,
        name="foreign",
        dataset_type="ACTIVITY",
        file_urn="file:foreign",
        row_count=0,
        summary={},
    )
    db_session.add(foreign_dataset)
    await db_session.commit()
    await db_session.refresh(foreign_dataset)

    response = await _import(
        api_client, project.id, rows=[_row()], dataset_id=foreign_dataset.id
    )
    assert response.status_code == 422, response.text
    assert await _count(db_session, ImportBatch) == 0


@pytest.mark.asyncio
async def test_import_requires_write_role(
    api_client: httpx.AsyncClient,
    project: Project,
    users: dict[str, User],
) -> None:
    viewer = await _import(api_client, project.id, rows=[_row()], user=VIEWER)
    assert viewer.status_code == 403, viewer.text

    outsider = await _import(api_client, project.id, rows=[_row()], user=OUTSIDER)
    assert outsider.status_code == 404, outsider.text


# ---------------------------------------------------------------------------
# 查询 / 过滤 / PRIVATE 守卫
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_list_filters_and_private_visibility(
    api_client: httpx.AsyncClient,
    db_session: AsyncSession,
    project: Project,
    references: dict,
    target: Target,
) -> None:
    response = await _import(
        api_client,
        project.id,
        rows=[
            _row(
                metric_code="IC50",
                metric_value=1.0,
                assay_name="EGFR inhibition",
                compound_id=references["compound"].id,
                candidate_id=references["candidate"].id,
                target_id=target.id,
            ),
            _row(metric_code="EC50", metric_value=2.0, assay_name="Cell viability"),
        ],
    )
    assert response.status_code == 200, response.text

    # 他人 PRIVATE 引用遮住的分子：活性行仍在库里，但普通成员查不到。
    hidden_activity = ActivityRecord(
        project_id=project.id,
        compound_id=references["private_compound"].id,
        assay_name="Hidden assay",
        metric_code="KI",
        metric_value=3.0,
        source_type="IMPORT",
        created_by=str(1),
        created_at=utcnow(),
    )
    db_session.add(hidden_activity)
    await db_session.commit()

    viewer = await api_client.get(
        f"/api/v1/projects/{project.id}/activities", headers=_headers(VIEWER)
    )
    assert viewer.status_code == 200, viewer.text
    assert viewer.json()["data"]["total"] == 2

    admin = await api_client.get(
        f"/api/v1/projects/{project.id}/activities", headers=_headers(ADMIN)
    )
    assert admin.status_code == 200, admin.text
    assert admin.json()["data"]["total"] == 3

    by_candidate = await api_client.get(
        f"/api/v1/projects/{project.id}/activities",
        headers=_headers(VIEWER),
        params={"candidate_id": references["candidate"].id},
    )
    assert by_candidate.json()["data"]["total"] == 1

    by_metric = await api_client.get(
        f"/api/v1/projects/{project.id}/activities",
        headers=_headers(VIEWER),
        params={"metric_code": "ec50"},
    )
    assert by_metric.json()["data"]["total"] == 1

    by_assay = await api_client.get(
        f"/api/v1/projects/{project.id}/activities",
        headers=_headers(VIEWER),
        params={"assay_name": "EGFR inhibition"},
    )
    assert by_assay.json()["data"]["total"] == 1

    by_target = await api_client.get(
        f"/api/v1/projects/{project.id}/activities",
        headers=_headers(VIEWER),
        params={"target_id": target.id},
    )
    assert by_target.json()["data"]["total"] == 1


@pytest.mark.asyncio
async def test_batch_list_filters(
    api_client: httpx.AsyncClient,
    project: Project,
    db_session: AsyncSession,
    users: dict[str, User],
) -> None:
    for index, status in enumerate(("SUCCEEDED", "FAILED")):
        batch = ImportBatch(
            project_id=project.id,
            batch_no=f"B-{index}",
            business_type="ACTIVITY",
            source_type="API",
            total_rows=1,
            success_rows=1 if status == "SUCCEEDED" else 0,
            failed_rows=0 if status == "SUCCEEDED" else 1,
            status=status,
            operator_id=users[OWNER].id,
            created_at=utcnow(),
        )
        db_session.add(batch)
    await db_session.commit()

    ok = await api_client.get(
        f"/api/v1/projects/{project.id}/import-batches",
        headers=_headers(OWNER),
        params={"status": "succeeded", "business_type": "activity"},
    )
    assert ok.status_code == 200, ok.text
    assert ok.json()["data"]["total"] == 1
    assert ok.json()["data"]["items"][0]["batch_no"] == "B-0"

    invalid = await api_client.get(
        f"/api/v1/projects/{project.id}/import-batches",
        headers=_headers(OWNER),
        params={"status": "BROKEN"},
    )
    assert invalid.status_code == 422, invalid.text

    foreign = await api_client.get(
        f"/api/v1/projects/{project.id}/import-batches/nope", headers=_headers(OWNER)
    )
    assert foreign.status_code == 404, foreign.text


# ---------------------------------------------------------------------------
# 软删除 / 级联清理
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_soft_delete_activity(
    api_client: httpx.AsyncClient,
    db_session: AsyncSession,
    project: Project,
) -> None:
    imported = await _import(api_client, project.id, rows=[_row(metric_code="IC50")])
    assert imported.status_code == 200, imported.text

    listed = await api_client.get(
        f"/api/v1/projects/{project.id}/activities", headers=_headers(OWNER)
    )
    activity_id = listed.json()["data"]["items"][0]["activity_id"]

    deleted = await api_client.delete(
        f"/api/v1/projects/{project.id}/activities/{activity_id}",
        headers=_headers(OWNER),
    )
    assert deleted.status_code == 200, deleted.text
    assert deleted.json()["data"]["deleted_at"] is not None

    after = await api_client.get(
        f"/api/v1/projects/{project.id}/activities", headers=_headers(OWNER)
    )
    assert after.json()["data"]["total"] == 0

    again = await api_client.delete(
        f"/api/v1/projects/{project.id}/activities/{activity_id}",
        headers=_headers(OWNER),
    )
    assert again.status_code == 404, again.text

    # 软删除：行还在，只是带 deleted_at。
    record = await db_session.get(ActivityRecord, activity_id)
    assert record is not None and record.deleted_at is not None


@pytest.mark.asyncio
async def test_delete_project_cleans_activity_and_import_rows(
    api_client: httpx.AsyncClient,
    db_session: AsyncSession,
    project: Project,
) -> None:
    imported = await _import(
        api_client,
        project.id,
        rows=[_row(metric_code="IC50"), _row(metric_value=1e12)],
    )
    assert imported.status_code == 200, imported.text
    assert await _count(db_session, ImportBatch) == 1
    assert await _count(db_session, ActivityRecord) == 1
    assert await _count(db_session, ImportError) == 1

    deleted = await api_client.delete(
        f"/api/v1/projects/{project.id}", headers=_headers(OWNER)
    )
    assert deleted.status_code == 200, deleted.text

    assert await _count(db_session, ImportBatch) == 0
    assert await _count(db_session, ActivityRecord) == 0
    assert await _count(db_session, ImportError) == 0


@pytest.mark.asyncio
async def test_delete_target_nullifies_activity_target(
    api_client: httpx.AsyncClient,
    db_session: AsyncSession,
    project: Project,
    target: Target,
) -> None:
    imported = await _import(
        api_client, project.id, rows=[_row(metric_value=4.0, target_id=target.id)]
    )
    assert imported.status_code == 200, imported.text

    deleted = await api_client.delete(
        f"/api/v1/targets/{target.id}", headers=_headers(OWNER)
    )
    assert deleted.status_code == 200, deleted.text

    records = (
        await db_session.execute(
            select(ActivityRecord).where(ActivityRecord.project_id == project.id)
        )
    ).scalars().all()
    assert len(records) == 1
    assert records[0].target_id is None
    assert records[0].metric_value is not None


@pytest.mark.asyncio
async def test_delete_dataset_nullifies_activity_and_batch(
    api_client: httpx.AsyncClient,
    db_session: AsyncSession,
    project: Project,
    dataset: Dataset,
) -> None:
    imported = await _import(
        api_client, project.id, rows=[_row(metric_value=4.0)], dataset_id=dataset.id
    )
    assert imported.status_code == 200, imported.text
    batch_id = imported.json()["data"]["batch"]["import_batch_id"]

    await datasets_service.delete_dataset(db_session, dataset=dataset)

    batch = await db_session.get(ImportBatch, batch_id)
    await db_session.refresh(batch)
    assert batch.dataset_id is None
    records = (
        await db_session.execute(
            select(ActivityRecord).where(ActivityRecord.import_batch_id == batch_id)
        )
    ).scalars().all()
    assert len(records) == 1
    await db_session.refresh(records[0])
    assert records[0].dataset_id is None
    assert await db_session.get(Dataset, dataset.id) is None


# ---------------------------------------------------------------------------
# 导入边界：file_id 归属、数值精度、多余单元格、非字符串枚举
# ---------------------------------------------------------------------------


def _file(*, project_id: str | None, owner_id: str, filename: str) -> File:
    return File(
        project_id=project_id,
        owner_id=owner_id,
        filename=filename,
        content_type="text/csv",
        size_bytes=1,
        sha256="a" * 64,
        storage_backend="local",
        storage_path=f"does-not-exist/{filename}",
    )


@pytest.mark.asyncio
async def test_import_file_must_exist_and_belong_to_project(
    api_client: httpx.AsyncClient,
    db_session: AsyncSession,
    project: Project,
    other_project: Project,
    users: dict[str, User],
) -> None:
    foreign_file = _file(
        project_id=other_project.id, owner_id=users[OWNER].id, filename="foreign.csv"
    )
    project_file = _file(
        project_id=project.id, owner_id=users[OWNER].id, filename="batch.csv"
    )
    db_session.add_all([foreign_file, project_file])
    await db_session.commit()
    await db_session.refresh(foreign_file)
    await db_session.refresh(project_file)

    foreign = await _import(
        api_client, project.id, rows=[_row()], file_id=foreign_file.id
    )
    assert foreign.status_code == 404, foreign.text

    missing = await _import(api_client, project.id, rows=[_row()], file_id="file_nope")
    assert missing.status_code == 404, missing.text
    assert await _count(db_session, ImportBatch) == 0

    ok = await _import(api_client, project.id, rows=[_row()], file_id=project_file.id)
    assert ok.status_code == 200, ok.text
    assert ok.json()["data"]["batch"]["file_id"] == project_file.id


@pytest.mark.asyncio
async def test_metric_value_decimal_bounds(
    api_client: httpx.AsyncClient,
    db_session: AsyncSession,
    project: Project,
) -> None:
    response = await _import(
        api_client,
        project.id,
        rows=[
            _row(metric_value="999999999999.999999"),
            _row(metric_value="1000000000000"),
            _row(metric_value="-1000000000000.000001"),
            _row(metric_value="NaN"),
            _row(metric_value="Infinity"),
            _row(metric_value="not-a-number"),
            # 极端指数：``abs(Decimal(...))`` 会因超出 decimal context Emax
            # 抛 Overflow；必须变成逐行 INVALID_FIELD，而不是整批 500。
            _row(metric_value="1e9999999999"),
        ],
    )
    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert data["batch"]["status"] == "PARTIAL_SUCCESS"
    assert data["batch"]["success_rows"] == 1
    assert data["batch"]["failed_rows"] == 6
    assert [error["row_no"] for error in data["errors"]] == [2, 3, 4, 5, 6, 7]
    assert {error["error_code"] for error in data["errors"]} == {"INVALID_FIELD"}


def test_metric_value_serialization_keeps_boundary_precision() -> None:
    """``999999999999.999999`` 不能经 float 舍入成 ``1e12`` 输出。"""
    boundary = ActivityRecord(
        project_id="project-1",
        assay_name="Boundary assay",
        metric_code="IC50",
        metric_value=Decimal("999999999999.999999"),
        source_type="IMPORT",
    )
    payload = activities_service.serialize_activity(boundary)
    assert payload["metric_value"] == "999999999999.999999"

    normal = ActivityRecord(
        project_id="project-1",
        assay_name="Normal assay",
        metric_code="IC50",
        metric_value=Decimal("12.5"),
        source_type="IMPORT",
    )
    normal_payload = activities_service.serialize_activity(normal)
    assert normal_payload["metric_value"] == 12.5
    assert isinstance(normal_payload["metric_value"], float)


@pytest.mark.asyncio
async def test_non_string_enum_values_are_row_errors(
    api_client: httpx.AsyncClient,
    project: Project,
) -> None:
    response = await _import(
        api_client,
        project.id,
        rows=[
            _row(result_status=5),
            _row(source_type=5),
            _row(metric_code="ß" * 32),
            _row(metric_value="1.5"),
        ],
    )
    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert data["batch"]["status"] == "PARTIAL_SUCCESS"
    assert data["batch"]["success_rows"] == 1
    assert [error["row_no"] for error in data["errors"]] == [1, 2, 3]
    assert {error["error_code"] for error in data["errors"]} == {"INVALID_FIELD"}

    bad_batch = await _import(api_client, project.id, rows=[_row()], business_type=5)
    assert bad_batch.status_code == 422, bad_batch.text
    bad_source = await _import(api_client, project.id, rows=[_row()], source_type=5)
    assert bad_source.status_code == 422, bad_source.text


@pytest.mark.asyncio
async def test_csv_extra_cells_become_row_errors(
    api_client: httpx.AsyncClient,
    project: Project,
) -> None:
    csv_text = (
        "assay_name,metric_code,metric_value\n"
        "EGFR inhibition,IC50,5.0,EXTRA\n"
        "Cell viability,EC50,2.0\n"
    )
    response = await _import(api_client, project.id, csv_text=csv_text)
    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert data["batch"]["status"] == "PARTIAL_SUCCESS"
    assert data["batch"]["success_rows"] == 1
    assert data["batch"]["failed_rows"] == 1
    error = data["errors"][0]
    assert error["row_no"] == 2
    assert error["error_code"] == "EXTRA_COLUMNS"
    assert "多余单元格" in error["error_message"]


@pytest.mark.asyncio
async def test_csv_row_no_is_physical_start_line_with_multiline_fields(
    api_client: httpx.AsyncClient,
    project: Project,
) -> None:
    """``ImportError.row_no`` 是记录起始物理行，含多行字段与空行也不漂移。"""
    csv_text = (
        "assay_name,metric_code,metric_value\n"  # 第 1 行：表头
        "First assay,IC50,5.0\n"  # 第 2 行
        "\n"  # 第 3 行：空行
        '"Assay with\nembedded newline",EC50,oops\n'  # 第 4~5 行
        "Last assay,CC50,7.0\n"  # 第 6 行
    )
    response = await _import(api_client, project.id, csv_text=csv_text)
    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert data["batch"]["status"] == "PARTIAL_SUCCESS"
    assert data["batch"]["total_rows"] == 3
    assert data["batch"]["success_rows"] == 2
    assert data["batch"]["failed_rows"] == 1
    assert data["errors"][0]["row_no"] == 4, (
        "多行字段记录的错误应指向其起始物理行（第 4 行），"
        "不能按 reader 返回的记录序号（第 3 条记录）计数"
    )


def test_prediction_metric_schema_decimal_and_upper_length() -> None:
    from app.schemas.prediction_results import (
        METRIC_VALUE_MAX,
        PredictionMetricCreate,
    )

    metric = PredictionMetricCreate(
        metric_group="ADMET", metric_code="ic50", metric_value="999999999999.999999"
    )
    assert metric.metric_code == "IC50"
    assert metric.metric_value == METRIC_VALUE_MAX

    for value in (
        "1000000000000",
        "-1000000000000",
        "NaN",
        "Infinity",
        "oops",
        # 极端指数必须得到干净的 ValidationError，而不是 decimal.Overflow。
        "1e9999999999",
    ):
        with pytest.raises(ValidationError):
            PredictionMetricCreate(
                metric_group="ADMET", metric_code="IC50", metric_value=value
            )

    # 64 个 ß 大写后变成 128 个字符，必须在 .upper() 之后拦截。
    with pytest.raises(ValidationError):
        PredictionMetricCreate(
            metric_group="ADMET", metric_code="ß" * 64, metric_value=1.0
        )

    with pytest.raises(ValidationError):
        PredictionMetricCreate(
            metric_group="ADMET", metric_code=123, metric_value=1.0
        )


# ---------------------------------------------------------------------------
# 删除：文件引用、PRIVATE 守卫、错误快照脱敏
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_delete_project_with_import_batch_file_reference(
    api_client: httpx.AsyncClient,
    db_session: AsyncSession,
    project: Project,
    users: dict[str, User],
) -> None:
    batch_file = _file(
        project_id=project.id, owner_id=users[OWNER].id, filename="project-batch.csv"
    )
    db_session.add(batch_file)
    await db_session.commit()
    await db_session.refresh(batch_file)

    imported = await _import(
        api_client, project.id, rows=[_row()], file_id=batch_file.id
    )
    assert imported.status_code == 200, imported.text
    assert imported.json()["data"]["batch"]["file_id"] == batch_file.id
    assert await _count(db_session, ImportBatch) == 1

    deleted = await api_client.delete(
        f"/api/v1/projects/{project.id}", headers=_headers(OWNER)
    )
    assert deleted.status_code == 200, deleted.text

    assert await _count(db_session, ImportBatch) == 0
    assert await _count(db_session, ActivityRecord) == 0
    assert await _count(db_session, ImportError) == 0
    assert await db_session.get(File, batch_file.id) is None


@pytest.mark.asyncio
async def test_activity_delete_respects_private_visibility(
    api_client: httpx.AsyncClient,
    db_session: AsyncSession,
    project: Project,
    references: dict,
    users: dict[str, User],
) -> None:
    hidden_by_compound = ActivityRecord(
        project_id=project.id,
        compound_id=references["private_compound"].id,
        assay_name="private compound assay",
        metric_code="KI",
        metric_value=1.0,
        source_type="IMPORT",
        created_by=users[OTHER].id,
        created_at=utcnow(),
    )
    hidden_by_candidate = ActivityRecord(
        project_id=project.id,
        candidate_id=references["private_candidate"].id,
        assay_name="private candidate assay",
        metric_code="KI",
        metric_value=2.0,
        source_type="IMPORT",
        created_by=users[OTHER].id,
        created_at=utcnow(),
    )
    db_session.add_all([hidden_by_compound, hidden_by_candidate])
    await db_session.commit()
    await db_session.refresh(hidden_by_compound)
    await db_session.refresh(hidden_by_candidate)

    # 项目 owner 有写权限，但别的成员 PRIVATE 引用遮住的活性行必须像不存在。
    for activity_id in (hidden_by_compound.activity_id, hidden_by_candidate.activity_id):
        response = await api_client.delete(
            f"/api/v1/projects/{project.id}/activities/{activity_id}",
            headers=_headers(OWNER),
        )
        assert response.status_code == 404, response.text

    await db_session.refresh(hidden_by_compound)
    await db_session.refresh(hidden_by_candidate)
    assert hidden_by_compound.deleted_at is None
    assert hidden_by_candidate.deleted_at is None

    # 管理员不受 PRIVATE 引用遮挡，可以删除。
    for activity_id in (hidden_by_compound.activity_id, hidden_by_candidate.activity_id):
        response = await api_client.delete(
            f"/api/v1/projects/{project.id}/activities/{activity_id}",
            headers=_headers(ADMIN),
        )
        assert response.status_code == 200, response.text


@pytest.mark.asyncio
async def test_import_error_raw_data_redacted(
    api_client: httpx.AsyncClient,
    project: Project,
) -> None:
    imported = await _import(
        api_client,
        project.id,
        rows=[_row(metric_value="bad-value"), _row(metric_value="1.0")],
    )
    assert imported.status_code == 200, imported.text
    batch_id = imported.json()["data"]["batch"]["import_batch_id"]
    errors_url = f"/api/v1/projects/{project.id}/import-batches/{batch_id}/errors"

    viewer = await api_client.get(errors_url, headers=_headers(VIEWER))
    assert viewer.status_code == 200, viewer.text
    viewer_items = viewer.json()["data"]["items"]
    assert len(viewer_items) == 1
    assert viewer_items[0]["raw_data"] is None

    # identity map 不能把上一位请求的脱敏值带给操作者本人。
    owner = await api_client.get(errors_url, headers=_headers(OWNER))
    assert owner.status_code == 200, owner.text
    owner_items = owner.json()["data"]["items"]
    assert owner_items[0]["raw_data"] is not None

    admin = await api_client.get(errors_url, headers=_headers(ADMIN))
    assert admin.status_code == 200, admin.text
    assert admin.json()["data"]["items"][0]["raw_data"] is not None


# ---------------------------------------------------------------------------
# DM8 async session adapter round trip
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_dm8_async_session_adapter_activity_round_trip(tmp_path: Path) -> None:
    db_path = tmp_path / "dm8_activities.db"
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
            File.__table__,
            Dataset.__table__,
            Compound.__table__,
            CompoundProjectRef.__table__,
            Candidate.__table__,
            Target.__table__,
            ImportBatch.__table__,
            ActivityRecord.__table__,
            ImportError.__table__,
        ],
    )
    adapter = Dm8AsyncEngineAdapter(sync_engine)
    session_factory = async_sessionmaker(
        adapter,
        class_=Dm8AsyncSessionAdapter,
        expire_on_commit=False,
        autoflush=False,
    )
    owner = SimpleNamespace(
        id=OWNER, role=UserRole.USER.value, username="owner", display_name="owner"
    )
    try:
        async with session_factory() as session:
            session.add(
                User(
                    id=OWNER,
                    email="owner@example.com",
                    username="owner",
                    role=UserRole.USER.value,
                    status=UserStatus.ACTIVE.value,
                )
            )
            organization = Organization(name="DM8 Activity Lab", slug="dm8-activity")
            session.add(organization)
            await session.flush()
            project = Project(
                organization_id=organization.id,
                created_by=OWNER,
                name="DM8 activity",
                status="active",
            )
            session.add(project)
            await session.flush()
            session.add(
                ProjectMember(project_id=project.id, user_id=OWNER, role="owner")
            )
            compound = Compound(
                created_by=OWNER,
                name="ethanol",
                inchikey="LFQSCWFLJHTTHZ-UHFFFAOYSA-N",
                canonical_smiles="CCO",
                props={},
            )
            session.add(compound)
            await session.flush()
            session.add(
                CompoundProjectRef(
                    project_id=project.id,
                    compound_id=compound.id,
                    owner_user_id=OWNER,
                    visibility="PROJECT",
                )
            )
            await session.commit()

            batch, errors = await activities_service.import_activities(
                session,
                project_id=project.id,
                data=ActivityImportRequest(
                    rows=[
                        {
                            "assay_name": "DM8 assay",
                            "metric_code": "ic50",
                            "metric_value": 6.5,
                            "compound_id": compound.id,
                            "unit": "nM",
                        }
                    ]
                ),
                user=owner,
            )
            assert batch.status == "SUCCEEDED"
            assert errors == []

            records, total = await activities_service.list_activities(
                session, project_id=project.id, user=owner
            )
            assert total == 1
            assert records[0].metric_code == "IC50"
            assert records[0].compound_id == compound.id
            assert float(records[0].metric_value) == 6.5

            batches, batch_total = await activities_service.list_import_batches(
                session, project_id=project.id, user=owner
            )
            assert batch_total == 1
            assert batches[0].import_batch_id == batch.import_batch_id

            with pytest.raises(HTTPException) as exc_info:
                await activities_service.list_activities(
                    session, project_id="missing", user=owner
                )
            assert exc_info.value.status_code == 404
    finally:
        sync_engine.dispose()


# ---------------------------------------------------------------------------
# Alembic：升级 / 回滚 / 离线 --sql
# ---------------------------------------------------------------------------


def _run_alembic(*args: str, env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "alembic", "-c", "alembic.ini", *args],
        cwd=PROJECT_ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=ALEMBIC_TIMEOUT_SECONDS,
    )


def test_alembic_activity_tables_upgrade_downgrade_and_sql(tmp_path: Path) -> None:
    db_path = tmp_path / "activities_migration.db"
    env = os.environ.copy()
    env["DATABASE_URL"] = f"sqlite+aiosqlite:///{db_path.as_posix()}"

    upgrade = _run_alembic("upgrade", "head", env=env)
    assert upgrade.returncode == 0, upgrade.stderr or upgrade.stdout

    with sqlite3.connect(db_path) as conn:
        tables = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )
        }
        version = conn.execute("SELECT version_num FROM alembic_version").fetchone()
        activity_indexes = {
            row[1] for row in conn.execute("PRAGMA index_list('activity_record')")
        }
        batch_indexes = {
            row[1] for row in conn.execute("PRAGMA index_list('import_batch')")
        }
        error_indexes = {
            row[1] for row in conn.execute("PRAGMA index_list('import_error')")
        }

    assert {"activity_record", "import_batch", "import_error"}.issubset(tables)
    assert version == ("20261210_01",)
    assert {
        "ix_activity_record_project_created",
        "ix_activity_record_candidate_metric",
        "ix_activity_record_target_id",
        "ix_activity_record_dataset_id",
    }.issubset(activity_indexes)
    assert {
        "ix_import_batch_project_created",
        "ix_import_batch_project_business_status",
    }.issubset(batch_indexes)
    assert "ix_import_error_batch_row" in error_indexes

    downgrade = _run_alembic("downgrade", "20261207_04", env=env)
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
    assert not {"activity_record", "import_batch", "import_error"} & tables_after
    assert version_after == ("20261207_04",)

    upgrade_again = _run_alembic("upgrade", "head", env=env)
    assert upgrade_again.returncode == 0, upgrade_again.stderr or upgrade_again.stdout
    with sqlite3.connect(db_path) as conn:
        version_final = conn.execute(
            "SELECT version_num FROM alembic_version"
        ).fetchone()
    assert version_final == ("20261210_01",)

    offline = _run_alembic("upgrade", "20261207_04:20261207_05", "--sql", env=env)
    assert offline.returncode == 0, offline.stderr or offline.stdout
    generated = offline.stdout
    assert "CREATE TABLE import_batch" in generated
    assert "CREATE TABLE activity_record" in generated
    assert "CREATE TABLE import_error" in generated
    assert "ix_activity_record_project_created" in generated
    assert "ix_import_error_batch_row" in generated

    offline_downgrade = _run_alembic(
        "downgrade", "20261207_05:20261207_04", "--sql", env=env
    )
    assert offline_downgrade.returncode == 0, (
        offline_downgrade.stderr or offline_downgrade.stdout
    )
    assert "DROP TABLE import_error" in offline_downgrade.stdout
    assert "DROP TABLE activity_record" in offline_downgrade.stdout
    assert "DROP TABLE import_batch" in offline_downgrade.stdout
