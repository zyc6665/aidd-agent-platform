"""Project authorization and deduplication for multipart file uploads."""

from __future__ import annotations

import hashlib
from pathlib import Path
from uuid import uuid4

import httpx
import pytest
import pytest_asyncio
from fastapi import Header, HTTPException
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from app.auth.dependencies import get_current_user
from app.config import settings
from app.database.base import Base
from app.database.session import get_db
from app.main import app
from app.models.files import File as FileModel
from app.models.projects import Organization, Project, ProjectMember
from app.models.users import User, UserRole, UserStatus


CONTENT = b"HEADER    TEST RECEPTOR\nEND\n"
SHA256 = hashlib.sha256(CONTENT).hexdigest()


@pytest_asyncio.fixture
async def db_session():
    engine = create_async_engine(
        "sqlite+aiosqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    session_factory = async_sessionmaker(engine, expire_on_commit=False, autoflush=False)
    try:
        async with engine.begin() as conn:
            await conn.execute(text("PRAGMA foreign_keys=ON"))
            await conn.run_sync(Base.metadata.create_all)
        async with session_factory() as session:
            yield session
    finally:
        await engine.dispose()


@pytest_asyncio.fixture
async def users(db_session: AsyncSession) -> dict[str, User]:
    users = {
        name: User(
            email=f"{name}@example.test",
            password_hash="hashed-password",
            display_name=name,
            role=UserRole.ADMIN.value if name == "admin" else UserRole.USER.value,
            status=UserStatus.ACTIVE.value,
        )
        for name in ("owner", "member", "outsider", "admin")
    }
    db_session.add_all(users.values())
    await db_session.commit()
    return users


@pytest_asyncio.fixture
async def projects(db_session: AsyncSession, users: dict[str, User]) -> tuple[Project, Project]:
    organization = Organization(name="Test organization", slug="upload-scope")
    db_session.add(organization)
    await db_session.flush()
    first, second = (
        Project(name=name, organization_id=organization.id, created_by=users["owner"].id)
        for name in ("First project", "Second project")
    )
    db_session.add_all([first, second])
    await db_session.flush()
    db_session.add_all([
        ProjectMember(project_id=first.id, user_id=users["owner"].id, role="owner"),
        ProjectMember(project_id=first.id, user_id=users["member"].id, role="editor"),
        ProjectMember(project_id=second.id, user_id=users["owner"].id, role="owner"),
    ])
    await db_session.commit()
    return first, second


@pytest.fixture
def storage_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path / "storage"
    monkeypatch.setattr(settings, "STORAGE_BACKEND", "local")
    monkeypatch.setattr("app.files.storage_path.STORAGE_PATH", root)
    monkeypatch.setattr("app.files.upload_staging.STORAGE_PATH", root)
    return root


@pytest_asyncio.fixture
async def api_client(db_session: AsyncSession, users: dict[str, User], storage_root: Path):
    async def override_get_db():
        yield db_session

    async def override_get_current_user(authorization: str | None = Header(default=None)) -> User:
        token = (authorization or "").removeprefix("Bearer ")
        if token in users:
            return users[token]
        raise HTTPException(status_code=401, detail="未提供认证凭证")

    app.dependency_overrides[get_db] = override_get_db
    app.dependency_overrides[get_current_user] = override_get_current_user
    try:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            yield client
    finally:
        app.dependency_overrides.clear()


async def _upload(
    client: httpx.AsyncClient, user: str, project_id: str | None = None
) -> httpx.Response:
    return await client.post(
        "/api/v1/files/upload",
        headers={"Authorization": f"Bearer {user}"},
        data={"project_id": project_id} if project_id is not None else None,
        files={"file": ("receptor.pdb", CONTENT, "chemical/x-pdb")},
    )


def _file_id(response: httpx.Response) -> str:
    assert response.status_code == 200, response.text
    assert response.json()["data"]["sha256"] == SHA256
    return response.json()["data"]["id"]


async def _assert_stored_files(
    db_session: AsyncSession, storage_root: Path, expected_scopes: dict[str, str | None]
) -> dict[str, FileModel]:
    records = {record.id: record for record in (await db_session.scalars(select(FileModel))).all()}
    assert {file_id: record.project_id for file_id, record in records.items()} == expected_scopes
    paths = {Path(record.storage_path) for record in records.values()}
    assert len(paths) == len(expected_scopes)
    assert {path for path in storage_root.rglob("*") if path.is_file()} == paths
    assert all(path.read_bytes() == CONTENT for path in paths)
    return records


@pytest.mark.asyncio
async def test_non_member_cannot_upload_to_project(api_client, db_session, projects, storage_root):
    project, _ = projects
    response = await _upload(api_client, "outsider", project.id)

    assert response.status_code == 403
    assert not storage_root.exists()
    await _assert_stored_files(db_session, storage_root, {})


@pytest.mark.asyncio
async def test_project_member_upload_persists_project(api_client, db_session, projects, storage_root):
    project, _ = projects
    file_id = _file_id(await _upload(api_client, "member", project.id))

    await _assert_stored_files(db_session, storage_root, {file_id: project.id})


@pytest.mark.asyncio
async def test_personal_upload_deduplicates_only_for_same_owner(
    api_client, db_session, projects, storage_root, users
):
    project, _ = projects
    project_file_id = _file_id(await _upload(api_client, "owner", project.id))
    owner_file_id = _file_id(await _upload(api_client, "owner"))
    assert _file_id(await _upload(api_client, "owner")) == owner_file_id
    member_file_id = _file_id(await _upload(api_client, "member"))

    assert len({project_file_id, owner_file_id, member_file_id}) == 3
    records = await _assert_stored_files(db_session, storage_root, {
        project_file_id: project.id, owner_file_id: None, member_file_id: None,
    })
    assert records[owner_file_id].owner_id == users["owner"].id
    assert records[member_file_id].owner_id == users["member"].id


@pytest.mark.asyncio
async def test_same_owner_and_hash_keep_distinct_files_across_projects(
    api_client, db_session, projects, storage_root
):
    first, second = projects
    first_file_id = _file_id(await _upload(api_client, "owner", first.id))
    second_file_id = _file_id(await _upload(api_client, "owner", second.id))

    assert first_file_id != second_file_id
    await _assert_stored_files(db_session, storage_root, {
        first_file_id: first.id, second_file_id: second.id,
    })


@pytest.mark.asyncio
async def test_project_members_reuse_the_same_file(api_client, db_session, projects, storage_root):
    project, _ = projects
    file_id = _file_id(await _upload(api_client, "owner", project.id))

    assert _file_id(await _upload(api_client, "owner", project.id)) == file_id
    assert _file_id(await _upload(api_client, "member", project.id)) == file_id
    await _assert_stored_files(db_session, storage_root, {file_id: project.id})


@pytest.mark.asyncio
async def test_non_admin_cannot_distinguish_missing_project(
    api_client, db_session, projects, storage_root
):
    project, _ = projects
    forbidden = await _upload(api_client, "outsider", project.id)
    missing = await _upload(api_client, "outsider", str(uuid4()))

    assert forbidden.status_code == missing.status_code == 403
    assert forbidden.json()["detail"] == missing.json()["detail"]
    assert not storage_root.exists()
    await _assert_stored_files(db_session, storage_root, {})


@pytest.mark.asyncio
async def test_admin_upload_to_missing_project_returns_404(api_client, db_session, storage_root):
    response = await _upload(api_client, "admin", str(uuid4()))

    assert response.status_code == 404
    assert not storage_root.exists()
    await _assert_stored_files(db_session, storage_root, {})
