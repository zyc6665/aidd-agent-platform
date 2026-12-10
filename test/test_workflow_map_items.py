"""Workflow map item resolution tests."""

from __future__ import annotations

import sys
from datetime import timedelta
from pathlib import Path

import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

PROJECT_ROOT = Path(__file__).resolve().parents[1]
BACKEND_ROOT = PROJECT_ROOT / "apps" / "api"
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from app.common.exceptions import ValidationException  # noqa: E402
from app.database.base import Base  # noqa: E402
from app.models.workflows import WorkflowRun  # noqa: E402
from app.models.files import File as FileModel  # noqa: E402
from app.common.time import utcnow  # noqa: E402
from app.services.workflow_map_items import resolve_map_items  # noqa: E402


@pytest_asyncio.fixture
async def db_session() -> AsyncSession:
    engine = create_async_engine(
        "sqlite+aiosqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    session_factory = async_sessionmaker(
        engine,
        class_=AsyncSession,
        expire_on_commit=False,
        autoflush=False,
    )

    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    async with session_factory() as session:
        yield session

    await engine.dispose()


@pytest.mark.asyncio
async def test_resolve_map_items_reads_workflow_input_list(db_session: AsyncSession) -> None:
    run = WorkflowRun(input_files={"items": ["a", "b", "c"]})

    result = await resolve_map_items(
        db_session,
        over="workflow_input:items",
        run=run,
        node_states={},
    )

    assert result == ["a", "b", "c"]


@pytest.mark.asyncio
async def test_resolve_map_items_rejects_unknown_reference(db_session: AsyncSession) -> None:
    with pytest.raises(ValidationException, match="Unsupported map over"):
        await resolve_map_items(
            db_session,
            over="unknown:items",
            run=WorkflowRun(input_files={}),
            node_states={},
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("lifecycle_change", ["expired", "deleted", "corrupted"])
async def test_resolve_map_items_does_not_read_unusable_source_file(
    db_session: AsyncSession,
    tmp_path: Path,
    lifecycle_change: str,
) -> None:
    source_path = tmp_path / "items.json"
    source_path.write_text('["should not be read"]', encoding="utf-8")
    file_record = FileModel(
        filename="items.json",
        content_type="application/json",
        size_bytes=20,
        sha256="a" * 64,
        storage_path=str(source_path),
    )
    if lifecycle_change == "expired":
        file_record.expires_at = utcnow() - timedelta(seconds=1)
    elif lifecycle_change == "deleted":
        file_record.deleted_at = utcnow()
    else:
        file_record.is_corrupted = True
    db_session.add(file_record)
    await db_session.flush()

    source_output = {"file_id": file_record.id, "value": "fallback"}
    result = await resolve_map_items(
        db_session,
        over="node:source:table",
        run=WorkflowRun(input_files={}),
        node_states={"source": {"semantic_outputs": {"table": source_output}}},
    )

    assert result == [source_output]


@pytest.mark.asyncio
async def test_resolve_map_items_reads_minio_json_file(
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    file_record = FileModel(
        filename="items.json",
        content_type="application/json",
        size_bytes=19,
        sha256="a" * 64,
        storage_backend="minio",
        storage_path="inputs/files/file-1/items.json",
    )
    db_session.add(file_record)
    await db_session.flush()

    class FakeStorage:
        async def download(self, path: str) -> bytes:
            assert path == file_record.storage_path
            return b'["molecule-a", "molecule-b"]'

    monkeypatch.setattr(
        "app.files.content.get_storage_backend",
        lambda backend: FakeStorage(),
    )
    source_output = {"file_id": file_record.id}
    result = await resolve_map_items(
        db_session,
        over="node:source:table",
        run=WorkflowRun(input_files={}),
        node_states={"source": {"semantic_outputs": {"table": source_output}}},
    )

    assert result == ["molecule-a", "molecule-b"]
