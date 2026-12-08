"""PATCH /api/v1/artifacts/{artifact_id} tests."""

from __future__ import annotations

import pytest
import pytest_asyncio
from fastapi import Header, HTTPException
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool
import httpx

from app.auth.dependencies import get_current_user
from app.database.base import Base
from app.database.session import get_db
from app.main import app
from app.models.artifacts import Artifact, ArtifactVersion
from app.models.projects import Organization, Project, ProjectMember
from app.models.users import User, UserRole, UserStatus


@pytest_asyncio.fixture
async def rename_db() -> AsyncSession:
    engine = create_async_engine(
        "sqlite+aiosqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    factory = async_sessionmaker(engine, expire_on_commit=False, autoflush=False)
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    async with factory() as session:
        yield session
    await engine.dispose()


@pytest_asyncio.fixture
async def rename_context(rename_db: AsyncSession) -> dict[str, object]:
    owner = User(
        email="rename-owner@example.com",
        password_hash="hashed",
        display_name="owner",
        role=UserRole.USER.value,
        status=UserStatus.ACTIVE.value,
    )
    viewer = User(
        email="rename-viewer@example.com",
        password_hash="hashed",
        display_name="viewer",
        role=UserRole.USER.value,
        status=UserStatus.ACTIVE.value,
    )
    outsider = User(
        email="rename-outsider@example.com",
        password_hash="hashed",
        display_name="outsider",
        role=UserRole.USER.value,
        status=UserStatus.ACTIVE.value,
    )
    organization = Organization(name="Rename Lab", slug="rename-lab")
    rename_db.add_all([owner, viewer, outsider, organization])
    await rename_db.flush()

    project = Project(
        organization_id=organization.id,
        created_by=owner.id,
        name="Rename study",
        status="active",
    )
    rename_db.add(project)
    await rename_db.flush()
    rename_db.add_all(
        [
            ProjectMember(project_id=project.id, user_id=owner.id, role="owner"),
            ProjectMember(project_id=project.id, user_id=viewer.id, role="viewer"),
        ]
    )

    artifact = Artifact(
        project_id=project.id,
        created_by=owner.id,
        artifact_type="protein_structure",
        semantic_type="protein_structure",
        name="Original name",
        description="Original description",
    )
    rename_db.add(artifact)
    await rename_db.flush()
    version = ArtifactVersion(
        artifact_id=artifact.id,
        created_by=owner.id,
        version=1,
        filename="protein.pdb",
        content_type="chemical/x-pdb",
        size_bytes=21,
        sha256="a" * 64,
        storage_key="standard/protein.pdb",
        status="available",
    )
    rename_db.add(version)
    await rename_db.flush()
    artifact.latest_version_id = version.id
    await rename_db.commit()

    return {
        "owner": owner,
        "viewer": viewer,
        "outsider": outsider,
        "project": project,
        "artifact": artifact,
        "version": version,
    }


@pytest_asyncio.fixture
async def rename_client(
    rename_db: AsyncSession,
    rename_context: dict[str, object],
):
    async def override_get_db():
        yield rename_db

    async def override_get_current_user(
        authorization: str | None = Header(default=None),
    ) -> User:
        token = (authorization or "").removeprefix("Bearer ")
        user = rename_context.get(token)
        if isinstance(user, User):
            return user
        raise HTTPException(status_code=401, detail="未提供认证凭证")

    app.dependency_overrides[get_db] = override_get_db
    app.dependency_overrides[get_current_user] = override_get_current_user
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        yield client
    app.dependency_overrides.clear()


def _headers(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


@pytest.mark.asyncio
async def test_patch_artifact_renames_and_trims_name(
    rename_client,
    rename_db: AsyncSession,
    rename_context: dict[str, object],
):
    client = rename_client
    artifact = rename_context["artifact"]
    version = rename_context["version"]

    response = await client.patch(
        f"/api/v1/artifacts/{artifact.id}",
        headers=_headers("owner"),
        json={"name": "  Renamed structure  "},
    )

    assert response.status_code == 200
    data = response.json()["data"]
    assert data["name"] == "Renamed structure"
    assert data["description"] == "Original description"
    assert data["id"] == artifact.id
    assert data["latest_version"]["id"] == version.id
    assert data["latest_version"]["sha256"] == "a" * 64
    assert len(data["versions"]) == 1
    assert data["updated_at"] >= data["created_at"]

    await rename_db.refresh(artifact)
    assert artifact.name == "Renamed structure"
    assert artifact.description == "Original description"
    assert await rename_db.scalar(
        select(func.count()).select_from(ArtifactVersion)
    ) == 1


@pytest.mark.asyncio
async def test_patch_artifact_updates_and_clears_description(
    rename_client,
    rename_db: AsyncSession,
    rename_context: dict[str, object],
):
    client = rename_client
    artifact = rename_context["artifact"]

    updated = await client.patch(
        f"/api/v1/artifacts/{artifact.id}",
        headers=_headers("owner"),
        json={"description": "  Updated description  "},
    )
    assert updated.status_code == 200
    assert updated.json()["data"]["description"] == "Updated description"
    assert updated.json()["data"]["name"] == "Original name"

    cleared = await client.patch(
        f"/api/v1/artifacts/{artifact.id}",
        headers=_headers("owner"),
        json={"description": "   "},
    )
    assert cleared.status_code == 200
    assert cleared.json()["data"]["description"] is None

    await rename_db.refresh(artifact)
    assert artifact.description is None


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["", "   ", "\t\n"])
async def test_patch_artifact_rejects_blank_name(
    rename_client,
    rename_db: AsyncSession,
    rename_context: dict[str, object],
    name: str,
):
    client = rename_client
    artifact = rename_context["artifact"]

    response = await client.patch(
        f"/api/v1/artifacts/{artifact.id}",
        headers=_headers("owner"),
        json={"name": name},
    )

    assert response.status_code == 422
    assert "名称" in response.json()["message"]
    await rename_db.refresh(artifact)
    assert artifact.name == "Original name"


@pytest.mark.asyncio
async def test_patch_artifact_rejects_name_longer_than_255(
    rename_client,
    rename_db: AsyncSession,
    rename_context: dict[str, object],
):
    client = rename_client
    artifact = rename_context["artifact"]

    response = await client.patch(
        f"/api/v1/artifacts/{artifact.id}",
        headers=_headers("owner"),
        json={"name": "  " + "x" * 256 + "  "},
    )

    assert response.status_code == 422
    assert "255" in response.json()["message"]
    await rename_db.refresh(artifact)
    assert artifact.name == "Original name"


@pytest.mark.asyncio
async def test_patch_artifact_rejects_empty_payload(
    rename_client,
    rename_db: AsyncSession,
    rename_context: dict[str, object],
):
    client = rename_client
    artifact = rename_context["artifact"]

    response = await client.patch(
        f"/api/v1/artifacts/{artifact.id}",
        headers=_headers("owner"),
        json={},
    )

    assert response.status_code == 422
    assert "name" in response.json()["message"]
    await rename_db.refresh(artifact)
    assert artifact.name == "Original name"
    assert artifact.description == "Original description"


@pytest.mark.asyncio
async def test_patch_artifact_requires_write_role(
    rename_client,
    rename_context: dict[str, object],
):
    client = rename_client
    artifact = rename_context["artifact"]

    read_only = await client.patch(
        f"/api/v1/artifacts/{artifact.id}",
        headers=_headers("viewer"),
        json={"name": "Viewer rename"},
    )
    assert read_only.status_code == 403

    # Non-members stay hidden behind the project-access 404, matching the
    # existing require_project_role contract used by artifact upload.
    non_member = await client.patch(
        f"/api/v1/artifacts/{artifact.id}",
        headers=_headers("outsider"),
        json={"name": "Outsider rename"},
    )
    assert non_member.status_code == 404


@pytest.mark.asyncio
async def test_patch_artifact_returns_404_for_unknown_artifact(
    rename_client,
):
    response = await rename_client.patch(
        "/api/v1/artifacts/does-not-exist",
        headers=_headers("owner"),
        json={"name": "Ghost"},
    )

    assert response.status_code == 404
    assert response.json()["detail"] == "Artifact 不存在"
