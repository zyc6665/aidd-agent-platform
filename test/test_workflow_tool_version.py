"""Workflow tool version resolution tests."""

from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool


PROJECT_ROOT = Path(__file__).resolve().parents[1]
BACKEND_ROOT = PROJECT_ROOT / "apps" / "api"
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

import app.models  # noqa: E402,F401  (register every table on Base.metadata)
from app.common.exceptions import ValidationException  # noqa: E402
from app.database.base import Base  # noqa: E402
from app.models.tools import Tool, ToolProviderType, ToolStatus, ToolVersion  # noqa: E402
from app.models.users import User  # noqa: E402
from app.services.workflow_tool_version import load_resolved_tool_version  # noqa: E402


class _FakeResult:
    def __init__(self, version):
        self._version = version

    def scalar_one_or_none(self):
        return self._version


class _FakeDb:
    def __init__(self, version):
        self._version = version
        self.calls = 0

    async def execute(self, statement):
        self.calls += 1
        return _FakeResult(self._version)


@pytest.mark.asyncio
async def test_load_resolved_tool_version_returns_live_version_without_query():
    current = SimpleNamespace(id="version-2", version="2.0.0")
    tool = SimpleNamespace(
        current_version_id="version-2",
        current_version=current,
    )

    resolved = await load_resolved_tool_version(
        None, tool=tool, resolved_version_id="version-2"
    )

    assert resolved is current


@pytest.mark.asyncio
async def test_load_resolved_tool_version_loads_pinned_snapshot():
    current = SimpleNamespace(id="version-2", version="2.0.0")
    pinned = SimpleNamespace(id="version-1", version="1.0.0")
    tool = SimpleNamespace(
        current_version_id="version-2",
        current_version=current,
    )
    db = _FakeDb(pinned)

    resolved = await load_resolved_tool_version(
        db, tool=tool, resolved_version_id="version-1"
    )

    assert resolved is pinned
    assert db.calls == 1


@pytest.mark.asyncio
async def test_load_resolved_tool_version_does_not_trust_stale_relationship():
    # ``current_version_id`` says version-2 but the eagerly loaded relationship
    # still points at version-1.  Handing the stale object back would validate
    # and schedule under the wrong contract.
    stale = SimpleNamespace(id="version-1", tool_id="tool-1", version="1.0.0")
    tool = SimpleNamespace(
        id="tool-1",
        current_version_id="version-2",
        current_version=stale,
    )
    pinned = SimpleNamespace(id="version-2", tool_id="tool-1", version="2.0.0")
    db = _FakeDb(pinned)

    resolved = await load_resolved_tool_version(
        db, tool=tool, resolved_version_id="version-2"
    )

    assert resolved is pinned
    assert db.calls == 1


@pytest.mark.asyncio
async def test_load_resolved_tool_version_rejects_missing_pinned_snapshot():
    tool = SimpleNamespace(
        current_version_id="version-2",
        current_version=SimpleNamespace(id="version-2", version="2.0.0"),
    )

    with pytest.raises(ValidationException, match="不存在"):
        await load_resolved_tool_version(
            _FakeDb(None), tool=tool, resolved_version_id="version-deleted"
        )


@pytest_asyncio.fixture
async def db_session() -> AsyncSession:
    engine = create_async_engine(
        "sqlite+aiosqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    session_factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    async with session_factory() as session:
        yield session
    await engine.dispose()


async def _create_tool_with_version(
    db: AsyncSession,
    owner: User,
    *,
    slug: str,
) -> tuple[Tool, ToolVersion]:
    tool = Tool(
        owner_id=owner.id,
        name=slug,
        slug=slug,
        status=ToolStatus.PUBLISHED.value,
        is_public=True,
        provider_type=ToolProviderType.USER.value,
    )
    db.add(tool)
    await db.flush()
    version = ToolVersion(
        tool_id=tool.id,
        version="1.0.0",
        config={"type": "ssh_job"},
        is_active=True,
        deprecated=False,
    )
    db.add(version)
    await db.flush()
    tool.current_version_id = version.id
    tool.current_version = version
    await db.flush()
    return tool, version


@pytest.mark.asyncio
async def test_load_resolved_tool_version_rejects_another_tools_snapshot(
    db_session: AsyncSession,
) -> None:
    owner = User(email="version-owner@example.com", password_hash="x")
    db_session.add(owner)
    await db_session.flush()
    tool_a, _version_a = await _create_tool_with_version(db_session, owner, slug="tool-a")
    _tool_b, version_b = await _create_tool_with_version(db_session, owner, slug="tool-b")
    await db_session.commit()

    with pytest.raises(ValidationException, match="不属于当前工具"):
        await load_resolved_tool_version(
            db_session, tool=tool_a, resolved_version_id=version_b.id
        )


@pytest.mark.asyncio
async def test_load_resolved_tool_version_rejects_mismatched_live_version(
    db_session: AsyncSession,
) -> None:
    owner = User(email="version-live-owner@example.com", password_hash="x")
    db_session.add(owner)
    await db_session.flush()
    tool_a, _version_a = await _create_tool_with_version(db_session, owner, slug="tool-c")
    tool_b, version_b = await _create_tool_with_version(db_session, owner, slug="tool-d")
    await db_session.commit()

    # Simulate a relationship that points at another tool's version: the fast
    # path must not hand it back just because the ids happen to match.
    tool_a.current_version_id = version_b.id
    tool_a.current_version = version_b

    with pytest.raises(ValidationException, match="不属于当前工具"):
        await load_resolved_tool_version(
            db_session, tool=tool_a, resolved_version_id=version_b.id
        )
    assert tool_b.id != tool_a.id
