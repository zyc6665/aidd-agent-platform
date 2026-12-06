"""化合物导入的 SAVEPOINT 隔离测试（Q-03）。

回归背景：``ensure_fingerprint`` 在唯一键冲突时直接 ``await db.rollback()``，
把外层请求已经写好的分子、版本行一起回滚掉，表现为整批导入丢失。修复后用
``begin_nested()`` 把指纹写入圈进 SAVEPOINT，导入循环也按行隔离失败。
"""

from __future__ import annotations

import uuid

import httpx
import pytest
import pytest_asyncio
from fastapi import Header, HTTPException
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

import app.models  # noqa: F401 - 注册全部表
from app.auth.dependencies import get_current_user
from app.common.exceptions import ConflictException
from app.database.base import Base
from app.database.session import get_db
from app.files.writer import store_file_bytes
from app.main import app
from app.models.compounds import (
    CandidateSet,
    Compound,
    MoleculeFingerprint,
)
from app.models.files import FileSourceType
from app.models.projects import Organization, Project, ProjectMember
from app.models.users import User, UserRole, UserStatus
from app.models.versions import ENTITY_TYPE_COMPOUND, DataVersion
from app.services import domain_compounds
from app.services.domain_compounds import ensure_fingerprint, import_compounds


@pytest_asyncio.fixture
async def db() -> AsyncSession:
    engine = create_async_engine(
        "sqlite+aiosqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    session_factory = async_sessionmaker(
        engine, expire_on_commit=False, autoflush=False
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    async with session_factory() as session:
        yield session
    await engine.dispose()


@pytest_asyncio.fixture
async def user(db: AsyncSession) -> User:
    record = User(
        email="savepoint@example.test",
        password_hash="hashed",
        display_name="savepoint",
        role=UserRole.USER.value,
        status=UserStatus.ACTIVE.value,
    )
    db.add(record)
    await db.commit()
    return record


@pytest_asyncio.fixture
async def project(db: AsyncSession, user: User) -> Project:
    organization = Organization(name="Savepoint Lab", slug="savepoint-lab")
    db.add(organization)
    await db.flush()
    record = Project(
        name="Savepoint Project",
        organization_id=organization.id,
        created_by=user.id,
    )
    db.add(record)
    await db.flush()
    db.add(
        ProjectMember(project_id=record.id, user_id=user.id, role="owner")
    )
    await db.commit()
    return record


@pytest_asyncio.fixture
async def api_client(db: AsyncSession, user: User):
    async def override_get_db():
        yield db

    async def override_get_current_user(
        authorization: str | None = Header(default=None),
    ) -> User:
        if authorization == "Bearer owner-token":
            return user
        raise HTTPException(status_code=401, detail="未提供认证凭证")

    app.dependency_overrides[get_db] = override_get_db
    app.dependency_overrides[get_current_user] = override_get_current_user
    try:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://testserver"
        ) as client:
            yield client
    finally:
        app.dependency_overrides.clear()


async def _http_import(
    client: httpx.AsyncClient,
    db: AsyncSession,
    *,
    project: Project,
    user: User,
    content: bytes,
    filename: str = "molecules.csv",
    **overrides,
) -> dict:
    record = await store_file_bytes(
        db,
        content=content,
        filename=filename,
        content_type="text/csv",
        source_type=FileSourceType.USER_INPUT,
        owner_id=str(user.id),
        project_id=str(project.id),
    )
    await db.commit()
    payload = {"file_id": record.id}
    payload.update(overrides)
    response = await client.post(
        f"/api/v1/projects/{project.id}/compounds:import",
        headers={"Authorization": "Bearer owner-token"},
        json=payload,
    )
    assert response.status_code == 200, response.text
    return response.json()["data"]


CSV = "smiles,name\nCCO,ethanol\nCCC,propane\nCCN,ethylamine\n"


@pytest.mark.asyncio
async def test_import_failure_on_nth_row_keeps_previous_rows_and_reports_count(
    db: AsyncSession,
    user: User,
    project: Project,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """第 2 行写库失败：第 1/3 行照常入库，返回结构化失败数而不是整批报错。"""
    original = domain_compounds.upsert_compound
    calls = {"n": 0}

    async def flaky(*args, **kwargs):
        result = await original(*args, **kwargs)
        calls["n"] += 1
        if calls["n"] == 2:
            raise IntegrityError("INSERT compounds", {}, Exception("duplicate key"))
        return result

    monkeypatch.setattr(domain_compounds, "upsert_compound", flaky)

    outcome = await import_compounds(
        db,
        project=project,
        user=user,
        content=CSV.encode(),
        filename="molecules.csv",
    )
    await db.commit()

    assert outcome.total == 3
    assert outcome.success == 2
    assert outcome.failed == 1
    assert outcome.created_compounds == 2
    assert len(outcome.errors) == 1
    assert outcome.errors[0]["row"] == 2
    assert "数据库写入冲突" in outcome.errors[0]["message"]

    # 第 2 行的 SAVEPOINT 已回滚，只剩第 1/3 行。
    count = await db.scalar(select(func.count()).select_from(Compound))
    assert count == 2

    # 版本行/指纹也没有给失败行留下孤儿。
    fingerprints = await db.scalar(
        select(func.count()).select_from(MoleculeFingerprint)
    )
    assert fingerprints == 2


@pytest.mark.asyncio
async def test_fingerprint_conflict_does_not_rollback_outer_transaction(
    db: AsyncSession,
    user: User,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """指纹 flush 冲突只回滚 SAVEPOINT，同一事务里已写的分子必须保留。"""
    first = Compound(
        created_by=str(user.id),
        name="first",
        inchikey="FIRST",
        canonical_smiles="CCO",
        props={},
    )
    db.add(first)
    await db.flush()

    original_flush = db.flush
    state = {"raised": False}

    async def flaky_flush(*args, **kwargs):
        if not state["raised"]:
            state["raised"] = True
            raise IntegrityError("INSERT fingerprints", {}, Exception("duplicate key"))
        return await original_flush(*args, **kwargs)

    monkeypatch.setattr(db, "flush", flaky_flush)

    with pytest.raises(ConflictException):
        await ensure_fingerprint(db, first)

    # 外层事务仍然可用：再写一条并 commit，第一条不能丢。
    second = Compound(
        created_by=str(user.id),
        name="second",
        inchikey="SECOND",
        canonical_smiles="CCC",
        props={},
    )
    db.add(second)
    await db.commit()

    inchikeys = set((await db.scalars(select(Compound.inchikey))).all())
    assert inchikeys == {"FIRST", "SECOND"}
    assert (
        await db.scalar(select(func.count()).select_from(MoleculeFingerprint))
    ) == 0


@pytest.mark.asyncio
async def test_candidate_set_conflict_does_not_rollback_outer_transaction(
    db: AsyncSession,
    user: User,
    project: Project,
) -> None:
    """乐观锁冲突只刷新当前集合对象，不能把外层已写的分子回滚掉。"""
    candidate_set = CandidateSet(
        project_id=project.id,
        created_by=str(user.id),
        name="original",
        version=1,
    )
    db.add(candidate_set)
    await db.flush()
    set_id = candidate_set.id

    marker = Compound(
        created_by=str(user.id),
        name="marker",
        inchikey="MARKER",
        canonical_smiles="CCO",
        props={},
    )
    db.add(marker)
    await db.flush()

    with pytest.raises(ConflictException):
        await domain_compounds.update_candidate_set(
            db,
            candidate_set=candidate_set,
            expected_version=99,
            name="should-not-apply",
        )

    await db.commit()

    assert await db.get(Compound, marker.id) is not None
    refreshed = await db.get(CandidateSet, set_id)
    assert refreshed.name == "original"
    assert refreshed.version == 1


# ---------------------------------------------------------------------------
# HTTP 级用例：验收标准要求「接口返回结构化的失败计数」，因此在真实数据库
# flush 上触发两个唯一键冲突，而不是 mock flush。
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_http_import_inchikey_conflict_reports_structured_failure(
    api_client: httpx.AsyncClient,
    db: AsyncSession,
    user: User,
    project: Project,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """第 2 行在 compounds.inchikey 上撞真实唯一约束。"""
    propane_key = domain_compounds.describe_smiles("CCC").inchikey
    existing = Compound(
        created_by=str(user.id),
        name="seed-propane",
        inchikey=propane_key,
        canonical_smiles="CCC",
        props={},
    )
    db.add(existing)
    await db.commit()

    original_find = domain_compounds.find_compound_by_inchikey

    async def racy_find(session: AsyncSession, inchikey: str):
        # 模拟并发窗口：查询时还不存在，flush 时已被别的请求写入。
        if inchikey == propane_key:
            return None
        return await original_find(session, inchikey)

    monkeypatch.setattr(domain_compounds, "find_compound_by_inchikey", racy_find)

    data = await _http_import(
        api_client, db, project=project, user=user, content=CSV.encode()
    )

    assert data["summary"] == {
        "total": 3,
        "success": 2,
        "failed": 1,
        "duplicate": 0,
        "created_compounds": 2,
    }
    assert data["errors"] == [{"row": 2, "message": "数据库写入冲突"}]

    # 既有分子原样保留；第 1/3 行及其指纹、版本行都在。
    await db.refresh(existing)
    assert existing.name == "seed-propane"
    inchikeys = set((await db.scalars(select(Compound.inchikey))).all())
    assert inchikeys == {
        propane_key,
        domain_compounds.describe_smiles("CCO").inchikey,
        domain_compounds.describe_smiles("CCN").inchikey,
    }
    assert await db.scalar(select(func.count()).select_from(Compound)) == 3
    assert (
        await db.scalar(
            select(func.count())
            .select_from(MoleculeFingerprint)
            .where(MoleculeFingerprint.compound_id.in_(select(Compound.id)))
        )
        == 2
    )
    assert (
        await db.scalar(
            select(func.count())
            .select_from(DataVersion)
            .where(DataVersion.entity_type == ENTITY_TYPE_COMPOUND)
        )
        == 2
    )


@pytest.mark.asyncio
async def test_http_import_fingerprint_conflict_reports_structured_failure(
    api_client: httpx.AsyncClient,
    db: AsyncSession,
    user: User,
    project: Project,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """第 2 行在 molecule_fingerprints.compound_id 上撞真实主键约束。"""
    fixed_id = str(uuid.uuid4())
    # 并发对手已经写入了该 compound_id 的指纹（内容为空，无法直接复用）。
    db.add(
        MoleculeFingerprint(
            compound_id=fixed_id,
            fp_ecfp4=None,
            fp_maccs=None,
            rdkit_version="test",
        )
    )
    await db.commit()

    generated = [str(uuid.uuid4()), fixed_id, str(uuid.uuid4())]
    counter = {"n": 0}

    def next_compound_id() -> str:
        index = counter["n"]
        counter["n"] += 1
        return generated[index] if index < len(generated) else str(uuid.uuid4())

    original_init = Compound.__init__

    def init_with_fixed_id(self, *args, **kwargs) -> None:
        original_init(self, *args, **kwargs)
        self.id = next_compound_id()

    monkeypatch.setattr(Compound, "__init__", init_with_fixed_id)

    original_get = AsyncSession.get
    hidden = {"done": False}

    async def racy_get(self, entity, ident, **kwargs):
        # 模拟并发窗口：首次查询指纹时对手还没提交，之后才看得到。
        if entity is MoleculeFingerprint and ident == fixed_id and not hidden["done"]:
            hidden["done"] = True
            return None
        return await original_get(self, entity, ident, **kwargs)

    monkeypatch.setattr(AsyncSession, "get", racy_get)

    data = await _http_import(
        api_client, db, project=project, user=user, content=CSV.encode()
    )

    assert data["summary"] == {
        "total": 3,
        "success": 2,
        "failed": 1,
        "duplicate": 0,
        "created_compounds": 2,
    }
    assert data["errors"][0]["row"] == 2
    assert "指纹" in data["errors"][0]["message"]

    # 第 2 行的 SAVEPOINT 已回滚；第 1/3 行及其指纹、版本行都在。
    assert await db.scalar(select(func.count()).select_from(Compound)) == 2
    assert (
        await db.scalar(
            select(func.count())
            .select_from(MoleculeFingerprint)
            .where(MoleculeFingerprint.compound_id.in_(select(Compound.id)))
        )
        == 2
    )
    assert (
        await db.scalar(
            select(func.count())
            .select_from(DataVersion)
            .where(DataVersion.entity_type == ENTITY_TYPE_COMPOUND)
        )
        == 2
    )
