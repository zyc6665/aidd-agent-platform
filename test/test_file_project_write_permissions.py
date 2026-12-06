"""项目文件写权限测试（Q-02）。

回归背景：``POST /files/upload`` 与 ``DELETE /files/{id}`` 之前只校验「是不是项目
成员」，导致 viewer 也能上传/删除项目文件。本文件锁定统一 RBAC 写口径：
``editor``/``owner``/``admin`` 可写，``viewer`` 只读。
"""

from __future__ import annotations

import hashlib
from pathlib import Path

import httpx
import pytest
import pytest_asyncio
from fastapi import Header, HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from app.auth.dependencies import get_current_user
from app.config import settings
from app.database.base import Base
from app.database.session import get_db
from app.main import app
from app.models.files import File as FileModel, FileSourceType
from app.models.projects import Organization, Project, ProjectMember
from app.models.users import User, UserRole, UserStatus


CONTENT = b"HEADER    TEST RECEPTOR\nEND\n"


@pytest_asyncio.fixture
async def db_session() -> AsyncSession:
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
async def users(db_session: AsyncSession) -> dict[str, User]:
    records = {
        name: User(
            email=f"{name}-write@example.test",
            password_hash="hashed",
            display_name=name,
            role=(
                UserRole.ADMIN.value if name == "admin" else UserRole.USER.value
            ),
            status=UserStatus.ACTIVE.value,
        )
        for name in ("owner", "editor", "viewer", "outsider", "admin")
    }
    db_session.add_all(records.values())
    await db_session.commit()
    return records


@pytest_asyncio.fixture
async def project(db_session: AsyncSession, users: dict[str, User]) -> Project:
    organization = Organization(name="Write Lab", slug="write-lab")
    db_session.add(organization)
    await db_session.flush()
    project = Project(
        name="Write Project",
        organization_id=organization.id,
        created_by=users["owner"].id,
    )
    db_session.add(project)
    await db_session.flush()
    db_session.add_all(
        [
            ProjectMember(
                project_id=project.id, user_id=users["owner"].id, role="owner"
            ),
            ProjectMember(
                project_id=project.id, user_id=users["editor"].id, role="editor"
            ),
            ProjectMember(
                project_id=project.id, user_id=users["viewer"].id, role="viewer"
            ),
        ]
    )
    await db_session.commit()
    return project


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

    async def override_get_current_user(
        authorization: str | None = Header(default=None),
    ) -> User:
        token = (authorization or "").removeprefix("Bearer ")
        if token in users:
            return users[token]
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


async def _upload(
    client: httpx.AsyncClient, user: str, project_id: str
) -> httpx.Response:
    return await client.post(
        "/api/v1/files/upload",
        headers={"Authorization": f"Bearer {user}"},
        data={"project_id": project_id},
        files={"file": ("receptor.pdb", CONTENT, "chemical/x-pdb")},
    )


async def _seed_project_file(
    db: AsyncSession,
    tmp_path: Path,
    project: Project,
    owner: User,
    *,
    name: str,
) -> tuple[FileModel, Path]:
    blob = tmp_path / f"{name}.blob"
    blob.write_bytes(b"payload-" + name.encode())
    record = FileModel(
        owner_id=owner.id,
        project_id=project.id,
        filename=f"{name}.pdb",
        content_type="chemical/x-pdb",
        size_bytes=blob.stat().st_size,
        sha256=hashlib.sha256(name.encode()).hexdigest(),
        source_type=FileSourceType.UPLOAD.value,
        storage_backend="local",
        storage_path=str(blob),
    )
    db.add(record)
    await db.commit()
    await db.refresh(record)
    return record, blob


@pytest.mark.asyncio
async def test_viewer_cannot_upload_to_project(
    api_client: httpx.AsyncClient,
    db_session: AsyncSession,
    project: Project,
) -> None:
    response = await _upload(api_client, "viewer", project.id)

    assert response.status_code == 403
    assert (await db_session.scalars(select(FileModel))).all() == []


@pytest.mark.asyncio
async def test_editor_owner_admin_can_still_upload_to_project(
    api_client: httpx.AsyncClient,
    db_session: AsyncSession,
    project: Project,
) -> None:
    for user in ("editor", "owner", "admin"):
        response = await _upload(api_client, user, project.id)
        assert response.status_code == 200, (user, response.text)

    records = (await db_session.scalars(select(FileModel))).all()
    assert records, "写角色上传必须落库"
    assert all(record.project_id == project.id for record in records)


@pytest.mark.asyncio
async def test_viewer_cannot_delete_project_file(
    api_client: httpx.AsyncClient,
    db_session: AsyncSession,
    project: Project,
    users: dict[str, User],
    tmp_path: Path,
) -> None:
    record, blob = await _seed_project_file(
        db_session, tmp_path, project, users["owner"], name="viewer-delete"
    )

    response = await api_client.delete(
        f"/api/v1/files/{record.id}",
        headers={"Authorization": "Bearer viewer"},
    )

    assert response.status_code == 403
    assert blob.exists()
    refreshed = await db_session.get(FileModel, record.id)
    assert refreshed is not None and refreshed.deleted_at is None


@pytest.mark.asyncio
async def test_editor_owner_admin_can_still_delete_project_files(
    api_client: httpx.AsyncClient,
    db_session: AsyncSession,
    project: Project,
    users: dict[str, User],
    tmp_path: Path,
) -> None:
    editor_file, editor_blob = await _seed_project_file(
        db_session, tmp_path, project, users["owner"], name="editor-delete"
    )
    owner_file, owner_blob = await _seed_project_file(
        db_session, tmp_path, project, users["editor"], name="owner-delete"
    )
    admin_file, admin_blob = await _seed_project_file(
        db_session, tmp_path, project, users["owner"], name="admin-delete"
    )

    for user, record in (
        ("editor", editor_file),
        ("owner", owner_file),
        ("admin", admin_file),
    ):
        response = await api_client.delete(
            f"/api/v1/files/{record.id}",
            headers={"Authorization": f"Bearer {user}"},
        )
        assert response.status_code == 200, (user, response.text)

    assert not editor_blob.exists()
    assert not owner_blob.exists()
    assert not admin_blob.exists()


@pytest.mark.asyncio
async def test_chunked_upload_session_uses_the_same_write_permission(
    api_client: httpx.AsyncClient,
    project: Project,
    storage_root: Path,
) -> None:
    """分片上传与普通上传必须共用 ``require_project_write``，viewer 同样被拒。"""
    storage_root.mkdir(parents=True, exist_ok=True)

    async def create(user: str, key: str) -> httpx.Response:
        return await api_client.post(
            "/api/v1/uploads",
            headers={
                "Authorization": f"Bearer {user}",
                "X-Idempotency-Key": key,
            },
            json={
                "projectId": project.id,
                "filename": "compound_lib.sdf",
                "size": 40,
                "contentType": "chemical/x-mdl-sdfile",
            },
        )

    viewer = await create("viewer", "write-viewer")
    assert viewer.status_code == 403

    outsider = await create("outsider", "write-outsider")
    assert outsider.status_code == 404

    editor = await create("editor", "write-editor")
    assert editor.status_code == 200, editor.text
