"""就绪探针 ``/system/ready`` 测试（Q-05）。

口径：``/system/health`` 保持 200 + 明细（管理页依赖），新增 ``/system/ready``
只给编排层用——healthy/degraded → 200，unhealthy → 503，响应体只含 ``status``。
"""

from __future__ import annotations

import httpx
import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from app.api.v1 import system as system_module
from app.database.base import Base
from app.database.session import get_db
from app.main import app


@pytest_asyncio.fixture
async def session_factory():
    engine = create_async_engine(
        "sqlite+aiosqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    factory = async_sessionmaker(engine, expire_on_commit=False, autoflush=False)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    try:
        yield factory
    finally:
        await engine.dispose()


@pytest_asyncio.fixture
async def client(session_factory):
    async def override_get_db():
        async with session_factory() as session:
            yield session

    app.dependency_overrides[get_db] = override_get_db
    try:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://testserver"
        ) as http_client:
            yield http_client
    finally:
        app.dependency_overrides.clear()


@pytest.fixture(autouse=True)
def _reset_probe_state():
    """去抖状态是模块级全局量，逐用例清空，避免相互污染。"""
    system_module.reset_health_probe_state_for_tests()
    yield
    system_module.reset_health_probe_state_for_tests()


def _patch_status(monkeypatch: pytest.MonkeyPatch, status: str) -> None:
    async def fake_collect(_db: AsyncSession, probe_state=None):
        return status, []

    monkeypatch.setattr(system_module, "_collect_health_status", fake_collect)


@pytest.mark.parametrize(
    ("overall_status", "expected_code"),
    [("healthy", 200), ("degraded", 200), ("unhealthy", 503)],
)
@pytest.mark.asyncio
async def test_ready_maps_three_states(
    client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
    overall_status: str,
    expected_code: int,
) -> None:
    _patch_status(monkeypatch, overall_status)

    response = await client.get("/api/v1/system/ready")

    assert response.status_code == expected_code
    assert response.json() == {"status": overall_status}


@pytest.mark.asyncio
async def test_ready_reuses_the_same_collection_as_health(
    client: httpx.AsyncClient,
) -> None:
    """两个端点必须给出同一个总体状态，只是 HTTP 码不同。"""
    health = await client.get("/api/v1/system/health")
    assert health.status_code == 200, "管理页依赖 /health 永远 200"
    overall_status = health.json()["data"]["status"]

    ready = await client.get("/api/v1/system/ready")

    assert ready.json() == {"status": overall_status}
    assert ready.status_code == (
        503 if overall_status == "unhealthy" else 200
    )


def _patch_cache_failure(
    monkeypatch: pytest.MonkeyPatch, *, ok: bool
) -> None:
    class _Cache:
        async def set(self, key, value, expire=None):
            if not ok:
                raise RuntimeError("Timeout reading from socket")

        async def get(self, key):
            return "ok" if ok else None

        async def delete(self, key):
            return None

    import app.cache as cache_module

    monkeypatch.setattr(cache_module, "get_cache_backend", lambda: _Cache())


def _patch_other_checks_healthy(monkeypatch: pytest.MonkeyPatch) -> None:
    """固定除缓存外的探针，让总体状态只反映 cache 的去抖演进。"""

    def _healthy(*args, **kwargs):
        return system_module.ServiceStatus(
            name="probe", status="healthy", message="ok"
        )

    async def _healthy_async(*args, **kwargs):
        return _healthy()

    for name in (
        "_check_database",
        "_check_database_schema",
        "_check_storage",
        "_check_tool_package_runtime",
        "_check_celery",
    ):
        monkeypatch.setattr(system_module, name, _healthy_async)
    monkeypatch.setattr(system_module, "_check_executor_gateway", _healthy)


@pytest.mark.asyncio
async def test_ready_requests_do_not_advance_health_debounce(
    client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """编排层轮询 /ready 不能改变 /health 的 degraded 演进（Q-05 回归）。

    交错顺序：ready 失败 → health 失败 → health 再失败（进入 degraded）→
    ready 恢复 → health 仍 degraded。若两者共享计数，第一步 ready 的失败就会
    让 health 首次请求直接 degraded，且 ready 的成功会清掉 health 的计数。
    """
    _patch_other_checks_healthy(monkeypatch)
    _patch_cache_failure(monkeypatch, ok=False)

    # ready 先失败一次：只推进 ready 自己的计数。
    ready_first = await client.get("/api/v1/system/ready")
    assert ready_first.status_code == 200
    assert ready_first.json() == {"status": "healthy"}

    # health 自己是第一次失败 → 仍在阈值内，不能被 ready 的失败「连坐」推进。
    health_first = await client.get("/api/v1/system/health")
    assert health_first.json()["data"]["status"] == "healthy"

    # health 第二次失败 → 自己达到阈值，进入 degraded。
    health_second = await client.get("/api/v1/system/health")
    assert health_second.json()["data"]["status"] == "degraded"

    # 缓存恢复后 ready 成功：只能清 ready 自己的计数。
    _patch_cache_failure(monkeypatch, ok=True)
    ready_recovered = await client.get("/api/v1/system/ready")
    assert ready_recovered.status_code == 200
    assert ready_recovered.json() == {"status": "healthy"}

    # health 的计数没被 ready 清掉：再失败一次仍直接 degraded。
    _patch_cache_failure(monkeypatch, ok=False)
    health_third = await client.get("/api/v1/system/health")
    assert health_third.json()["data"]["status"] == "degraded"

    # health 自己恢复后重新计数：正常 → 故障 → 恢复 → 再故障只算第一次。
    _patch_cache_failure(monkeypatch, ok=True)
    health_recovered = await client.get("/api/v1/system/health")
    assert health_recovered.json()["data"]["status"] == "healthy"
    _patch_cache_failure(monkeypatch, ok=False)
    health_after_recovery = await client.get("/api/v1/system/health")
    assert health_after_recovery.json()["data"]["status"] == "healthy"
