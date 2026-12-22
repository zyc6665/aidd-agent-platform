"""DEV11 内部推理适配与独立试点边界守护测试（不发起真实网络请求）。

覆盖：
- 内网端点/凭据校验白名单与黑名单；
- 内网部署登记（内存 SQLite ``model_deployments``）的落库、幂等、冲突与安全视图；
- ``InternalInferenceAdapter`` 对 ``app.agent.llm`` 兼容客户端的委托与公网拒绝；
- 独立试点 ``apps/pilot`` 三个管理操作的契约/幂等/冲突/合成探测；
- 离线边界：``apps/api/app`` 无 pilot 引用、``apps/pilot`` 在构建上下文之外、
  离线合规扫描无阻断。
"""

from __future__ import annotations

import ast
import importlib.util
import socket
import sys
from pathlib import Path
from typing import Any

import pytest
import pytest_asyncio
from pydantic import ValidationError
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import (
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from app.agent import llm
from app.database.base import Base
from app.models.platform import ModelDeployment
from app.services.inference import internal
from apps.pilot import inference_admin as pilot

ROOT = Path(__file__).resolve().parents[1]
APPS_API_DIR = ROOT / "apps" / "api"
PILOT_DIR = ROOT / "apps" / "pilot"
INTERNAL_SOURCE = APPS_API_DIR / "app" / "services" / "inference" / "internal.py"
PILOT_SOURCE = PILOT_DIR / "inference_admin.py"
OFFLINE_CHECKER = ROOT / "scripts" / "check_offline_compliance.py"


# ---------------------------------------------------------------------------
# fixtures / helpers
# ---------------------------------------------------------------------------
@pytest_asyncio.fixture
async def db() -> AsyncSession:
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(
            Base.metadata.create_all, tables=[ModelDeployment.__table__]
        )
    session_factory = async_sessionmaker(engine, expire_on_commit=False)
    async with session_factory() as session:
        yield session
    await engine.dispose()


def _spec(**overrides: Any) -> internal.InternalDeploymentSpec:
    data: dict[str, Any] = {
        "deployment_id": "InternalQwen",
        "provider_ref": "internal-vllm",
        "model_id": "Qwen/Qwen2.5-32B-Instruct",
        "model_version": "v1",
        "base_url": "http://127.0.0.1:8000/v1/",
        "residency": "internal_only",
        "capabilities": ("json", "tools", "stream"),
        "max_parallel": 2,
        "context_limit": 32768,
        "credential_ref": "secretref:internal_llm_01",
    }
    data.update(overrides)
    return internal.InternalDeploymentSpec(**data)


def _load_offline_checker():
    spec = importlib.util.spec_from_file_location(
        "dev11_check_offline_compliance", OFFLINE_CHECKER
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


# ---------------------------------------------------------------------------
# 1. 内网端点/凭据校验
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("http://127.0.0.1:3425/v1", "http://127.0.0.1:3425/v1"),
        ("HTTP://127.8.9.10:8080/v1/", "http://127.8.9.10:8080/v1"),
        ("http://localhost:8000", "http://localhost:8000"),
        ("http://[::1]:8080/v1", "http://[::1]:8080/v1"),
        ("http://10.0.0.5/v1", "http://10.0.0.5/v1"),
        ("https://172.16.0.1/v1", "https://172.16.0.1/v1"),
        ("http://172.31.255.254:9000/v1", "http://172.31.255.254:9000/v1"),
        ("http://192.168.1.10:9000/v1", "http://192.168.1.10:9000/v1"),
        ("http://llm-gateway:8000/v1", "http://llm-gateway:8000/v1"),
        ("http://llm.default.svc.cluster.local/v1", "http://llm.default.svc.cluster.local/v1"),
        ("https://inference.internal/v1", "https://inference.internal/v1"),
        ("http://model.local:5000", "http://model.local:5000"),
        ("http://api.svc/v1", "http://api.svc/v1"),
        ("http://127.0.0.1:80/v1", "http://127.0.0.1/v1"),
        ("https://inference.internal:443", "https://inference.internal"),
    ],
)
def test_validate_internal_endpoint_accepts_internal_hosts(raw: str, expected: str):
    assert internal.validate_internal_endpoint(raw) == expected


@pytest.mark.parametrize(
    "raw",
    [
        "http://203.0.113.10/v1",
        "https://8.8.8.8/v1",
        "http://192.0.2.10/v1",
        "http://public.invalid/v1",
        "https://gateway.example.invalid/v1",
        "https://api.openai.com/v1",
        "http://127.0.0.1.evil.example/v1",
    ],
)
def test_validate_internal_endpoint_rejects_external_hosts(raw: str):
    with pytest.raises(internal.ExternalEndpointRejected):
        internal.validate_internal_endpoint(raw)


@pytest.mark.parametrize(
    "raw",
    [
        "",
        "   ",
        "ftp://127.0.0.1/v1",
        "ws://127.0.0.1/v1",
        "127.0.0.1:8000/v1",
        "http://user:password@127.0.0.1/v1",
        "http://user@127.0.0.1/v1",
        "http://127.0.0.1:99999/v1",
        "http://127.0.0.1:abc/v1",
        "http://127.0.0.1:/v1",
        "http://127.0.0.1/v1?api_key=abc",
        "http://127.0.0.1/v1#frag",
        "http://bad_host/v1",
        "http://127.0.0.1/v1/../admin",
    ],
)
def test_validate_internal_endpoint_rejects_invalid_forms(raw: str):
    with pytest.raises(internal.InvalidEndpointError):
        internal.validate_internal_endpoint(raw)


def test_validate_credentials_ref_accepts_only_logical_refs():
    assert internal.validate_credentials_ref(None) is None
    assert (
        internal.validate_credentials_ref("secretref:internal_llm_01")
        == "secretref:internal_llm_01"
    )


@pytest.mark.parametrize(
    "raw",
    [
        "",
        "sk-1234567890abcdef",
        "Bearer abcdef",
        "secretref:",
        "secretref:" + "a" * 65,
        "secretref:bad space",
        "secretref:bad/slash",
        "magpie",
        " secretref:abc",
        123,
    ],
)
def test_validate_credentials_ref_rejects_plaintext_or_invalid(raw: Any):
    with pytest.raises(internal.InvalidCredentialRefError):
        internal.validate_credentials_ref(raw)


# ---------------------------------------------------------------------------
# 2. 内网部署登记
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_register_internal_deployment_persists_idempotently(db: AsyncSession):
    spec = _spec()
    view = await internal.register_internal_deployment(db, spec)

    assert view.deployment_id == "InternalQwen"
    assert view.base_url == "http://127.0.0.1:8000/v1"
    assert view.residency == "internal_only"
    assert view.capabilities == ("json", "stream", "tools")
    assert view.max_parallel == 2
    assert view.context_limit == 32768
    assert view.credentials_ref == "secretref:internal_llm_01"
    assert view.credential_present is True
    assert view.status == "active"
    view_dict = view.to_dict()
    assert "api_key" not in view_dict
    assert "secret" not in str(view_dict).lower().replace("secretref", "")

    rows = (await db.execute(select(ModelDeployment))).scalars().all()
    assert len(rows) == 1
    row = rows[0]
    assert row.endpoint_ref == "http://127.0.0.1:8000/v1"
    assert row.interfaces == {
        "interfaces_meta": 1,
        "capabilities": ["json", "stream", "tools"],
        "context_limit": 32768,
    }
    assert row.concurrency == 2
    assert row.credentials_ref == "secretref:internal_llm_01"
    assert row.status == "active"
    assert row.provider_ref == "internal-vllm"

    # 相同 spec 幂等返回既有视图，不新增行。
    again = await internal.register_internal_deployment(db, spec)
    assert again == view
    count = (await db.execute(select(func.count()).select_from(ModelDeployment))).scalar_one()
    assert count == 1

    # 不同 spec 冲突。
    with pytest.raises(internal.DeploymentConflictError):
        await internal.register_internal_deployment(
            db, _spec(max_parallel=3)
        )


@pytest.mark.asyncio
async def test_register_internal_deployment_rejects_boundary_violations(db: AsyncSession):
    bad_specs = [
        _spec(base_url="http://203.0.113.10:8000/v1"),
        _spec(base_url="https://public.invalid/v1"),
        _spec(residency="external"),
        _spec(residency="hybrid"),
        _spec(residency="public_cloud"),
        _spec(capabilities=()),
        _spec(capabilities=("json", "json")),
        _spec(capabilities=("vision",)),
        _spec(credential_ref="sk-plaintext-secret"),
        _spec(credential_ref="Bearer token"),
        _spec(max_parallel=0),
        _spec(context_limit=0),
    ]
    for bad in bad_specs:
        with pytest.raises(internal.InferenceBoundaryError):
            await internal.register_internal_deployment(db, bad)

    count = (await db.execute(select(func.count()).select_from(ModelDeployment))).scalar_one()
    assert count == 0


@pytest.mark.asyncio
async def test_register_internal_deployment_keeps_caller_transaction(db: AsyncSession):
    caller_row = ModelDeployment(
        deployment_id="CallerRow",
        provider_ref="caller-provider",
        model_id="caller-model",
        model_version="v1",
        endpoint_ref="http://127.0.0.1:8000/v1",
        residency="internal_only",
        interfaces=["json"],
        concurrency=1,
        queue_limit=0,
        status="active",
        policy_version=1,
    )
    db.add(caller_row)
    await internal.register_internal_deployment(db, _spec())

    # 调用方事务尚未提交：同连接可见两行，rollback 后两行均不存在。
    rows = (await db.execute(select(func.count()).select_from(ModelDeployment))).scalar_one()
    assert rows == 2
    await db.rollback()
    rows_after = (
        await db.execute(select(func.count()).select_from(ModelDeployment))
    ).scalar_one()
    assert rows_after == 0


@pytest.mark.asyncio
async def test_register_internal_deployment_raises_non_unique_db_error(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch
):
    from sqlalchemy.exc import IntegrityError

    caller_row = ModelDeployment(
        deployment_id="CallerRow",
        provider_ref="caller-provider",
        model_id="caller-model",
        model_version="v1",
        endpoint_ref="http://127.0.0.1:8000/v1",
        residency="internal_only",
        interfaces=["json"],
        concurrency=1,
        queue_limit=0,
        status="active",
        policy_version=1,
    )
    db.add(caller_row)
    await db.flush()
    real_flush = db.flush

    async def failing_flush(*args: Any, **kwargs: Any) -> None:
        raise IntegrityError(
            "INSERT INTO model_deployments",
            {},
            Exception("CHECK constraint failed: model_deployments"),
        )

    monkeypatch.setattr(db, "flush", failing_flush)

    with pytest.raises(IntegrityError):
        await internal.register_internal_deployment(db, _spec())

    # 调用方此前写入的行未被回滚：仍挂在 session 中，提交后留存。
    monkeypatch.setattr(db, "flush", real_flush)
    assert caller_row in db
    await db.commit()
    ids = (await db.execute(select(ModelDeployment.deployment_id))).scalars().all()
    assert ids == ["CallerRow"]


@pytest.mark.asyncio
async def test_register_internal_deployment_unique_race_rechecks_existing(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch
):
    spec = _spec()
    view = await internal.register_internal_deployment(db, spec)

    # 模拟并发插入：第二次调用首查看不到既有行，插入撞唯一约束后回查既有行。
    real_execute = db.execute
    calls = {"n": 0}

    class _EmptyResult:
        def scalar_one_or_none(self) -> None:
            return None

    async def racing_execute(statement: Any, *args: Any, **kwargs: Any):
        calls["n"] += 1
        if calls["n"] == 1:
            return _EmptyResult()
        return await real_execute(statement, *args, **kwargs)

    monkeypatch.setattr(db, "execute", racing_execute)
    again = await internal.register_internal_deployment(db, spec)
    assert again == view
    count = (
        await real_execute(select(func.count()).select_from(ModelDeployment))
    ).scalar_one()
    assert count == 1


@pytest.mark.asyncio
async def test_register_internal_deployment_context_limit_conflict_and_legacy(
    db: AsyncSession,
):
    spec = _spec(context_limit=32768)
    view = await internal.register_internal_deployment(db, spec)
    assert view.context_limit == 32768

    # 同 deployment_id 仅 context_limit 不同必须冲突。
    with pytest.raises(internal.DeploymentConflictError):
        await internal.register_internal_deployment(
            db, _spec(context_limit=16384)
        )
    with pytest.raises(internal.DeploymentConflictError):
        await internal.register_internal_deployment(db, _spec(context_limit=None))

    # 相同 context_limit 幂等。
    again = await internal.register_internal_deployment(db, spec)
    assert again == view
    count = (
        await db.execute(select(func.count()).select_from(ModelDeployment))
    ).scalar_one()
    assert count == 1


@pytest.mark.asyncio
async def test_register_internal_deployment_legacy_list_interfaces_compat(
    db: AsyncSession,
):
    # 旧格式行：interfaces 仅存能力列表，无法证明 context_limit。
    legacy = ModelDeployment(
        deployment_id="InternalQwen",
        provider_ref="internal-vllm",
        model_id="Qwen/Qwen2.5-32B-Instruct",
        model_version="v1",
        endpoint_ref="http://127.0.0.1:8000/v1",
        residency="internal_only",
        interfaces=["json", "stream", "tools"],
        concurrency=2,
        queue_limit=0,
        status="active",
        credentials_ref="secretref:internal_llm_01",
        policy_version=1,
    )
    db.add(legacy)
    await db.flush()

    # 请求未指定 context_limit：兼容旧行，返回视图不得伪造 context_limit。
    from_row = await internal.register_internal_deployment(
        db, _spec(context_limit=None)
    )
    assert from_row.deployment_id == "InternalQwen"
    assert from_row.capabilities == ("json", "stream", "tools")
    assert from_row.context_limit is None

    # 请求指定 context_limit 但旧行无法验证：判冲突，而非返回成功。
    with pytest.raises(internal.DeploymentConflictError):
        await internal.register_internal_deployment(
            db, _spec(context_limit=32768)
        )


# ---------------------------------------------------------------------------
# 3. 内网推理适配器
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_adapter_delegates_chat_and_stream_to_compatible_client(
    monkeypatch: pytest.MonkeyPatch,
):
    calls: dict[str, Any] = {}
    monkeypatch.setenv("AGENT_LLM_BASE_URL", "http://10.0.0.5:8000/v1/")
    monkeypatch.setenv("AGENT_LLM_API_KEY", "sk-internal-test-key")

    async def fake_chat(messages: list[dict[str, Any]], **kwargs: Any) -> str:
        calls["chat"] = (messages, kwargs)
        return "ok-from-internal"

    async def fake_stream(messages: list[dict[str, Any]], **kwargs: Any):
        calls["stream"] = (messages, kwargs)
        yield {"type": "reasoning", "text": "think"}
        yield {"type": "content", "text": "answer"}

    monkeypatch.setattr(llm, "chat", fake_chat)
    monkeypatch.setattr(llm, "chat_stream_events", fake_stream)

    adapter = internal.InternalInferenceAdapter(
        {
            "base_url": "http://10.0.0.5:8000/v1/",
            "model": "internal-qwen",
            "api_key": "sk-internal-test-key",
            "capabilities": ("json", "stream"),
        }
    )
    messages = [{"role": "user", "content": "hello"}]

    result = await adapter.chat(messages, temperature=0.1, max_tokens=256)
    assert result == "ok-from-internal"
    sent_messages, kwargs = calls["chat"]
    assert sent_messages == messages
    assert kwargs["model"] == "internal-qwen"
    assert kwargs["temperature"] == 0.1
    assert kwargs["max_tokens"] == 256
    assert "api_key" not in kwargs

    override = await adapter.chat(messages, model="other-model")
    assert override == "ok-from-internal"
    assert calls["chat"][1]["model"] == "other-model"

    events = [event async for event in adapter.stream(messages, tools=[{"name": "x"}])]
    assert events == [
        {"type": "reasoning", "text": "think"},
        {"type": "content", "text": "answer"},
    ]
    _, stream_kwargs = calls["stream"]
    assert stream_kwargs["model"] == "internal-qwen"
    assert stream_kwargs["tools"] == [{"name": "x"}]
    assert "api_key" not in stream_kwargs


def test_adapter_view_and_describe_never_leak_key(
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setenv("AGENT_LLM_BASE_URL", "http://inference.internal:8000/v1")
    monkeypatch.setenv("AGENT_LLM_API_KEY", "sk-view-secret-value")
    adapter = internal.InternalInferenceAdapter(
        {
            "base_url": "http://inference.internal:8000/v1",
            "model": "internal-qwen",
            "api_key": "sk-view-secret-value",
            "capabilities": ("json", "stream"),
        }
    )
    view = adapter.view()
    assert view.endpoint == "http://inference.internal:8000/v1"
    assert view.model == "internal-qwen"
    assert view.capabilities == ("json", "stream")
    assert view.credential_present is True
    described = adapter.describe()
    assert described == {
        "endpoint": "http://inference.internal:8000/v1",
        "model": "internal-qwen",
        "capabilities": ["json", "stream"],
        "credential_present": True,
    }
    assert "api_key" not in described
    assert "sk-view-secret-value" not in str(described)
    assert "sk-view-secret-value" not in repr(view)
    assert "sk-view-secret-value" not in repr(adapter)
    # 适配器实例内部也不保留明文凭据（只保留存在标记与不可逆摘要）。
    assert "sk-view-secret-value" not in repr(vars(adapter))
    assert view["endpoint"] == "http://inference.internal:8000/v1"


def test_adapter_from_llm_settings_uses_internal_default(
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setenv("AGENT_LLM_BASE_URL", "http://127.0.0.1:3425/v1/")
    monkeypatch.setenv("AGENT_LLM_MODEL", "group/workbuddy")
    adapter = internal.InternalInferenceAdapter()
    assert adapter.view().endpoint == "http://127.0.0.1:3425/v1"
    assert adapter.view().model == "group/workbuddy"


@pytest.mark.asyncio
async def test_adapter_rejects_public_endpoint_without_calling_client(
    monkeypatch: pytest.MonkeyPatch,
):
    called: list[str] = []

    async def forbidden_chat(*args: Any, **kwargs: Any) -> str:
        called.append("chat")
        return "unexpected"

    async def forbidden_stream(*args: Any, **kwargs: Any):
        called.append("stream")
        yield {"type": "content", "text": "unexpected"}

    monkeypatch.setattr(llm, "chat", forbidden_chat)
    monkeypatch.setattr(llm, "chat_stream_events", forbidden_stream)

    for base_url in (
        "http://203.0.113.10:8000/v1",
        "https://public.invalid/v1",
        "https://api.example.com/v1",
    ):
        adapter = internal.InternalInferenceAdapter(
            {"base_url": base_url, "model": "m"}
        )
        with pytest.raises(internal.ExternalEndpointRejected):
            adapter.validate_config()
        with pytest.raises(internal.ExternalEndpointRejected):
            adapter.view()
        with pytest.raises(internal.ExternalEndpointRejected):
            await adapter.chat([{"role": "user", "content": "hi"}])
        with pytest.raises(internal.ExternalEndpointRejected):
            async for _ in adapter.stream([{"role": "user", "content": "hi"}]):
                pass

    assert called == []


@pytest.mark.asyncio
async def test_adapter_rejects_config_mismatch_without_calling_client(
    monkeypatch: pytest.MonkeyPatch,
):
    called: list[str] = []

    async def forbidden_chat(*args: Any, **kwargs: Any) -> str:
        called.append("chat")
        return "unexpected"

    async def forbidden_stream(*args: Any, **kwargs: Any):
        called.append("stream")
        yield {"type": "content", "text": "unexpected"}

    monkeypatch.setattr(llm, "chat", forbidden_chat)
    monkeypatch.setattr(llm, "chat_stream_events", forbidden_stream)
    monkeypatch.setenv("AGENT_LLM_BASE_URL", "http://127.0.0.1:3425/v1")
    monkeypatch.setenv("AGENT_LLM_API_KEY", "sk-global-key")

    # 注入的内网地址与全局解析地址不同：拒绝且不调用底层客户端。
    mismatch = internal.InternalInferenceAdapter(
        {
            "base_url": "http://10.0.0.5:8000/v1",
            "model": "internal-qwen",
            "api_key": "sk-other-key",
        }
    )
    before = dict(llm.llm_settings())
    with pytest.raises(internal.ConfigurationMismatch):
        mismatch.validate_config()
    with pytest.raises(internal.ConfigurationMismatch):
        mismatch.view()
    with pytest.raises(internal.ConfigurationMismatch):
        await mismatch.chat([{"role": "user", "content": "hi"}])
    with pytest.raises(internal.ConfigurationMismatch):
        async for _ in mismatch.stream([{"role": "user", "content": "hi"}]):
            pass
    assert called == []
    assert llm.llm_settings()["base_url"] == before["base_url"] == "http://127.0.0.1:3425/v1"

    # 仅凭据与全局不一致也拒绝。
    bad_credential = internal.InternalInferenceAdapter(
        {
            "base_url": "http://127.0.0.1:3425/v1",
            "model": "internal-qwen",
            "api_key": "different-key",
        }
    )
    with pytest.raises(internal.ConfigurationMismatch):
        await bad_credential.chat([{"role": "user", "content": "hi"}])
    assert called == []

    # 与全局一致的注入配置可正常校验并调用。
    matched = internal.InternalInferenceAdapter(
        {
            "base_url": "http://127.0.0.1:3425/v1",
            "model": "internal-qwen",
            "api_key": "sk-global-key",
        }
    )
    assert matched.validate_config() == "http://127.0.0.1:3425/v1"
    assert await matched.chat([{"role": "user", "content": "hi"}]) == "unexpected"
    assert called == ["chat"]
    assert llm.llm_settings()["base_url"] == before["base_url"]


@pytest.mark.asyncio
async def test_adapter_rejects_global_config_drift_without_calling(
    monkeypatch: pytest.MonkeyPatch,
):
    called: list[str] = []

    async def forbidden_chat(*args: Any, **kwargs: Any) -> str:
        called.append("chat")
        return "unexpected"

    monkeypatch.setattr(llm, "chat", forbidden_chat)
    monkeypatch.setenv("AGENT_LLM_BASE_URL", "http://127.0.0.1:3425/v1")
    monkeypatch.setenv("AGENT_LLM_API_KEY", "sk-global-key")

    adapter = internal.InternalInferenceAdapter({"model": "internal-qwen"})
    assert adapter.validate_config() == "http://127.0.0.1:3425/v1"

    # 构造后全局 endpoint 变化：配置漂移拒绝调用，且不改写全局配置。
    monkeypatch.setenv("AGENT_LLM_BASE_URL", "http://10.0.0.9:8000/v1")
    with pytest.raises(internal.ConfigurationMismatch):
        await adapter.chat([{"role": "user", "content": "hi"}])
    assert called == []
    assert llm.llm_settings()["base_url"] == "http://10.0.0.9:8000/v1"

    # 全局配置改为公网端点同样拒绝。
    monkeypatch.setenv("AGENT_LLM_BASE_URL", "https://public.invalid/v1")
    with pytest.raises(internal.ExternalEndpointRejected):
        await adapter.chat([{"role": "user", "content": "hi"}])
    assert called == []


def test_inference_package_exports_internal_module():
    from app.services.inference import __all__ as exported

    assert "internal" in exported


# ---------------------------------------------------------------------------
# 4. 独立试点管理服务（08_pilot 三操作）
# ---------------------------------------------------------------------------
def _provider_payload(**overrides: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "provider_id": "EXT",
        "adapter": "remote",
        "base_url": "https://gateway.example.invalid/v1",
        "credential_ref": "secretref:demo_01",
        "region_ref": "zoneA",
        "terms_ref": "terms1",
    }
    payload.update(overrides)
    return payload


def _deployment_payload(**overrides: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "deployment_id": "Cloud1",
        "provider_version": 1,
        "model_ref": "reasoning-v1",
        "capabilities": ["json", "stream"],
        "price_ref": "tariff1",
        "max_parallel": 3,
        "context_limit": 32000,
    }
    payload.update(overrides)
    return payload


def _assert_envelope_shape(model: Any, *, code: int, data_keys: set[str]) -> None:
    dumped = model.model_dump()
    assert set(dumped.keys()) == {"code", "message", "data", "requestId", "timestamp"}
    assert dumped["code"] == code
    assert dumped["message"] == "success"
    assert set(dumped["data"].keys()) == data_keys
    assert dumped["requestId"]
    assert dumped["timestamp"]


def test_pilot_provider_register_idempotent_and_versioned():
    admin = pilot.PilotInferenceAdmin()
    first = admin.provider_register(
        _provider_payload(),
        idempotency_key="k1",
        request_id="r1",
        timestamp="T1",
    )
    _assert_envelope_shape(
        first,
        code=201,
        data_keys={"provider_id", "provider_version", "status"},
    )
    assert first.data.provider_id == "EXT"
    assert first.data.provider_version == 1
    assert first.data.status == "pending_probe"

    # 同内容幂等：不递增版本。
    repeat = admin.provider_register(
        _provider_payload(),
        idempotency_key="k2",
        request_id="r2",
        timestamp="T2",
    )
    assert repeat.data.provider_version == 1

    # 内容变更：新增版本，状态回到 pending_probe。
    changed = admin.provider_register(
        _provider_payload(adapter="private", region_ref="zoneB"),
        idempotency_key="k3",
        request_id="r3",
        timestamp="T3",
    )
    assert changed.data.provider_version == 2
    assert changed.data.status == "pending_probe"

    # 再次提交最新内容幂等返回 v2。
    repeat_changed = admin.provider_register(
        _provider_payload(adapter="private", region_ref="zoneB"),
        idempotency_key="k4",
        request_id="r4",
        timestamp="T4",
    )
    assert repeat_changed.data.provider_version == 2

    # 响应绝不回显凭据引用。
    assert "secretref:demo_01" not in first.model_dump_json()
    assert "credential_ref" not in first.model_dump_json()


@pytest.mark.parametrize(
    "payload",
    [
        _provider_payload(provider_id="1bad"),
        _provider_payload(provider_id="bad id"),
        _provider_payload(adapter="external"),
        _provider_payload(base_url="http://gateway.example.invalid/v1"),
        _provider_payload(credential_ref="sk-plaintext"),
        _provider_payload(credential_ref="Bearer abc"),
        _provider_payload(region_ref=""),
        _provider_payload(terms_ref="bad ref"),
        {**_provider_payload(), "extra": "nope"},
        {"provider_id": "EXT"},
    ],
)
def test_pilot_provider_register_validation_failures(payload: dict[str, Any]):
    admin = pilot.PilotInferenceAdmin()
    with pytest.raises(pilot.PilotValidationError) as exc_info:
        admin.provider_register(payload, idempotency_key="k1")
    # 安全错误不回显输入值（尤其是明文凭据）。
    for sensitive in ("sk-plaintext", "Bearer abc", "bad ref"):
        assert sensitive not in str(exc_info.value)


@pytest.mark.parametrize("key", ["", "   ", None, 123])
def test_pilot_writes_require_non_empty_idempotency_key(key: Any):
    admin = pilot.PilotInferenceAdmin()
    with pytest.raises(pilot.PilotValidationError):
        admin.provider_register(_provider_payload(), idempotency_key=key)
    with pytest.raises(pilot.PilotValidationError):
        admin.deployment_create("EXT", _deployment_payload(), idempotency_key=key)
    with pytest.raises(pilot.PilotValidationError):
        admin.deployment_probe(
            "Cloud1", {"version": 1, "fixture": "synthetic-v1"}, idempotency_key=key
        )
    assert admin._providers == {}
    assert admin._deployments == {}
    assert admin._probes == {}


def test_pilot_missing_idempotency_key_is_rejected():
    admin = pilot.PilotInferenceAdmin()
    with pytest.raises(TypeError):
        admin.provider_register(_provider_payload())  # type: ignore[call-arg]
    with pytest.raises(TypeError):
        pilot.provider_register(admin, _provider_payload())  # type: ignore[call-arg]


def test_pilot_idempotency_key_semantics_for_three_writes():
    admin = pilot.PilotInferenceAdmin()
    provider_req = _provider_payload()
    first_provider = admin.provider_register(
        provider_req, idempotency_key="reg-1", request_id="rP1", timestamp="TP1"
    )
    replay_provider = admin.provider_register(
        provider_req, idempotency_key="reg-1", request_id="rP2", timestamp="TP2"
    )
    # 同键同文返回原回执（含原始 requestId / timestamp），不重复产生版本。
    assert replay_provider.model_dump() == first_provider.model_dump()
    assert replay_provider.requestId == "rP1"
    assert replay_provider.timestamp == "TP1"
    assert len(admin._providers["EXT"]) == 1
    with pytest.raises(pilot.PilotIdempotencyConflictError):
        admin.provider_register(
            _provider_payload(region_ref="zoneChanged"), idempotency_key="reg-1"
        )
    # 不同 keys 正常独立执行（业务幂等仍生效）。
    other_provider = admin.provider_register(
        provider_req, idempotency_key="reg-2", request_id="rP3", timestamp="TP3"
    )
    assert other_provider.requestId == "rP3"

    deploy_req = _deployment_payload()
    first_dep = admin.deployment_create(
        "EXT",
        deploy_req,
        idempotency_key="dep-1",
        request_id="rD1",
        timestamp="TD1",
    )
    replay_dep = admin.deployment_create(
        "EXT",
        deploy_req,
        idempotency_key="dep-1",
        request_id="rD2",
        timestamp="TD2",
    )
    assert replay_dep.model_dump() == first_dep.model_dump()
    assert replay_dep.requestId == "rD1"
    with pytest.raises(pilot.PilotIdempotencyConflictError):
        admin.deployment_create(
            "EXT",
            _deployment_payload(model_ref="reasoning-v2"),
            idempotency_key="dep-1",
        )
    other_dep = admin.deployment_create(
        "EXT",
        deploy_req,
        idempotency_key="dep-2",
        request_id="rD3",
        timestamp="TD3",
    )
    assert other_dep.requestId == "rD3"

    probe_req = {"version": 1, "fixture": "synthetic-v1"}
    first_probe = admin.deployment_probe(
        "Cloud1",
        probe_req,
        idempotency_key="probe-1",
        request_id="rB1",
        timestamp="TB1",
    )
    replay_probe = admin.deployment_probe(
        "Cloud1",
        probe_req,
        idempotency_key="probe-1",
        request_id="rB2",
        timestamp="TB2",
    )
    assert replay_probe.model_dump() == first_probe.model_dump()
    assert replay_probe.requestId == "rB1"
    with pytest.raises(pilot.PilotIdempotencyConflictError):
        admin.deployment_probe(
            "Cloud1",
            {"version": 2, "fixture": "synthetic-v1"},
            idempotency_key="probe-1",
        )
    other_probe = admin.deployment_probe(
        "Cloud1",
        probe_req,
        idempotency_key="probe-2",
        request_id="rB3",
        timestamp="TB3",
    )
    assert other_probe.requestId == "rB3"


def test_pilot_revalidates_tampered_instance_and_does_not_leak_plaintext():
    admin = pilot.PilotInferenceAdmin()
    req = pilot.ProviderRegisterRequest(**_provider_payload())
    # 正常赋值受 validate_assignment 保护。
    with pytest.raises(ValidationError):
        req.credential_ref = "sk-plaintext-secret"
    # 绕过赋值校验篡改实例字段后，注册入口仍强制重验。
    object.__setattr__(req, "credential_ref", "sk-plaintext-secret")
    with pytest.raises(pilot.PilotValidationError) as exc_info:
        admin.provider_register(req, idempotency_key="tamper-1")
    error = exc_info.value
    assert "sk-plaintext-secret" not in str(error)
    assert "sk-plaintext-secret" not in repr(error)
    assert "sk-plaintext-secret" not in str(pilot.error_envelope(error).model_dump())
    # 原始 Pydantic ValidationError 不得留在异常链上（其 errors() 带 input 值）。
    assert error.__context__ is None
    assert error.__cause__ is None
    assert admin._providers == {}
    assert admin._idempotency == {}
    assert "sk-plaintext-secret" not in repr(vars(admin))

    tampered_dep = pilot.DeploymentCreateRequest(**_deployment_payload())
    object.__setattr__(tampered_dep, "model_ref", "")
    with pytest.raises(pilot.PilotValidationError):
        admin.deployment_create("EXT", tampered_dep, idempotency_key="tamper-2")
    assert admin._deployments == {}

    tampered_probe = pilot.DeploymentProbeRequest(version=1, fixture="synthetic-v1")
    object.__setattr__(tampered_probe, "version", 0)
    with pytest.raises(pilot.PilotValidationError):
        admin.deployment_probe("Cloud1", tampered_probe, idempotency_key="tamper-3")
    assert admin._probes == {}


def test_pilot_deployment_create_idempotent_conflict_and_errors():
    admin = pilot.PilotInferenceAdmin()
    admin.provider_register(_provider_payload(), idempotency_key="reg")

    created = admin.deployment_create(
        "EXT",
        _deployment_payload(),
        idempotency_key="k1",
        request_id="r1",
        timestamp="T1",
    )
    _assert_envelope_shape(
        created,
        code=201,
        data_keys={"deployment_id", "version", "state"},
    )
    assert created.data.deployment_id == "Cloud1"
    assert created.data.version == 1
    assert created.data.state == "registered"

    repeat = admin.deployment_create(
        "EXT",
        _deployment_payload(),
        idempotency_key="k2",
        request_id="r2",
        timestamp="T2",
    )
    assert repeat.data.model_dump() == created.data.model_dump()

    with pytest.raises(pilot.PilotConflictError):
        admin.deployment_create(
            "EXT",
            _deployment_payload(model_ref="other-v1"),
            idempotency_key="k3",
        )

    with pytest.raises(pilot.PilotNotFoundError):
        admin.deployment_create(
            "UNKNOWN",
            _deployment_payload(deployment_id="D2"),
            idempotency_key="k4",
        )

    with pytest.raises(pilot.PilotConflictError):
        admin.deployment_create(
            "EXT",
            _deployment_payload(deployment_id="D2", provider_version=9),
            idempotency_key="k5",
        )

    with pytest.raises(pilot.PilotValidationError):
        admin.deployment_create("", _deployment_payload(deployment_id="D3"), idempotency_key="k6")


@pytest.mark.parametrize(
    "payload",
    [
        _deployment_payload(deployment_id="1bad"),
        _deployment_payload(provider_version=0),
        _deployment_payload(provider_version="1"),
        _deployment_payload(provider_version=True),
        _deployment_payload(model_ref=""),
        _deployment_payload(capabilities=[]),
        _deployment_payload(capabilities=["json", "json"]),
        _deployment_payload(capabilities=["audio"]),
        _deployment_payload(price_ref=""),
        _deployment_payload(max_parallel=0),
        _deployment_payload(context_limit=0),
        {**_deployment_payload(), "extra": "nope"},
    ],
)
def test_pilot_deployment_create_validation_failures(payload: dict[str, Any]):
    admin = pilot.PilotInferenceAdmin()
    admin.provider_register(_provider_payload(), idempotency_key="reg")
    with pytest.raises(pilot.PilotValidationError):
        admin.deployment_create("EXT", payload, idempotency_key="k1")


def test_pilot_deployment_probe_synthetic_deterministic_and_no_network(
    monkeypatch: pytest.MonkeyPatch,
):
    def _blocked_network(*args: Any, **kwargs: Any):
        raise AssertionError("试点默认探测不得发起真实网络连接")

    monkeypatch.setattr(socket, "create_connection", _blocked_network)

    admin = pilot.PilotInferenceAdmin()
    admin.provider_register(_provider_payload(), idempotency_key="reg")
    admin.deployment_create("EXT", _deployment_payload(), idempotency_key="dep")

    first = admin.deployment_probe(
        "Cloud1",
        {"version": 1, "fixture": "synthetic-v1"},
        idempotency_key="p1",
        request_id="r1",
        timestamp="T1",
    )
    _assert_envelope_shape(
        first,
        code=200,
        data_keys={"probe_id", "state", "verified"},
    )
    assert first.data.state == "verified"
    assert first.data.verified == ["json", "stream"]
    assert first.data.probe_id.startswith("probe-")

    second = admin.deployment_probe(
        "Cloud1",
        {"version": 1, "fixture": "synthetic-v1"},
        idempotency_key="p2",
    )
    assert second.data.probe_id == first.data.probe_id
    assert second.data.state == "verified"
    assert second.data.verified == ["json", "stream"]
    assert "secretref" not in first.model_dump_json()

    # 仅声明合成能力集之外的能力 → 探测失败，无已验证能力。
    admin.deployment_create(
        "EXT",
        _deployment_payload(deployment_id="CloudVision", capabilities=["vision"]),
        idempotency_key="dep-v",
    )
    failed = admin.deployment_probe(
        "CloudVision",
        {"version": 1, "fixture": "synthetic-v1"},
        idempotency_key="p3",
    )
    assert failed.data.state == "failed"
    assert failed.data.verified == []

    # 错误版本 / 未知部署 / 非法 fixture / 额外字段。
    with pytest.raises(pilot.PilotConflictError):
        admin.deployment_probe(
            "Cloud1",
            {"version": 2, "fixture": "synthetic-v1"},
            idempotency_key="p4",
        )
    with pytest.raises(pilot.PilotNotFoundError):
        admin.deployment_probe(
            "Missing",
            {"version": 1, "fixture": "synthetic-v1"},
            idempotency_key="p5",
        )
    with pytest.raises(pilot.PilotValidationError):
        admin.deployment_probe(
            "Cloud1",
            {"version": 1, "fixture": "live-v1"},
            idempotency_key="p6",
        )
    with pytest.raises(pilot.PilotValidationError):
        admin.deployment_probe(
            "Cloud1",
            {"version": 1, "fixture": "synthetic-v1", "extra": 1},
            idempotency_key="p7",
        )


def test_pilot_injected_transport_receives_synthetic_payload_without_credentials():
    calls: list[pilot.ProbeCall] = []

    def transport(call: pilot.ProbeCall) -> dict[str, Any]:
        calls.append(call)
        return {"verified": ["json", "vision"]}

    admin = pilot.PilotInferenceAdmin(transport=transport)
    admin.provider_register(_provider_payload(), idempotency_key="reg")
    admin.deployment_create(
        "EXT",
        _deployment_payload(capabilities=["json", "stream", "vision"]),
        idempotency_key="dep",
    )
    response = admin.deployment_probe(
        "Cloud1",
        {"version": 1, "fixture": "synthetic-v1"},
        idempotency_key="p1",
    )
    assert len(calls) == 1
    call = calls[0]
    assert call.fixture == "synthetic-v1"
    assert call.deployment_id == "Cloud1"
    assert call.version == 1
    assert call.capabilities == ("json", "stream", "vision")
    assert not hasattr(call, "credential_ref")
    assert not hasattr(call, "base_url")
    assert response.data.verified == ["json", "vision"]
    assert response.data.state == "verified"


def test_pilot_error_envelope_matches_contract_shape():
    error = pilot.PilotConflictError(
        "版本已更新", reason="STALE_REVISION", field="version"
    )
    envelope = pilot.error_envelope(error, request_id="trace-A", timestamp="T")
    dumped = envelope.model_dump()
    assert set(dumped.keys()) == {"code", "message", "data", "requestId", "timestamp"}
    assert dumped["code"] == 409
    assert dumped["data"] == {"reason": "STALE_REVISION", "fields": ["version"]}
    assert dumped["requestId"] == "trace-A"


def test_pilot_sdk_functions_and_route_table():
    admin = pilot.PilotInferenceAdmin()
    registered = pilot.provider_register(
        admin, _provider_payload(), idempotency_key="reg"
    )
    created = pilot.deployment_create(
        admin, "EXT", _deployment_payload(), idempotency_key="dep"
    )
    probed = pilot.deployment_probe(
        admin,
        "Cloud1",
        {"version": 1, "fixture": "synthetic-v1"},
        idempotency_key="probe",
    )
    assert registered.data.provider_version == 1
    assert created.data.deployment_id == "Cloud1"
    assert probed.data.state == "verified"

    ops = {item["operationId"]: (item["method"], item["path"]) for item in pilot.PILOT_OPERATIONS}
    assert ops == {
        "providerRegister": ("POST", "/api/v1/admin/model-providers"),
        "deploymentCreate": (
            "POST",
            "/api/v1/admin/model-providers/{provider}/deployments",
        ),
        "deploymentProbe": ("POST", "/api/v1/admin/model-deployments/{d}/probes"),
    }


# ---------------------------------------------------------------------------
# 5. 离线边界验证
# ---------------------------------------------------------------------------
FORBIDDEN_API_REFERENCES = (
    "apps.pilot",
    "apps/pilot",
    "inference_admin",
    "model-providers",
    "model-deployments",
    "providerRegister",
    "deploymentCreate",
    "deploymentProbe",
    "PilotInferenceAdmin",
    "08_pilot",
)


def test_pilot_directory_is_outside_api_build_context():
    api_root = APPS_API_DIR.resolve()
    pilot_root = PILOT_DIR.resolve()
    assert pilot_root.is_dir()
    assert pilot_root.is_relative_to(api_root) is False
    assert not (api_root / "pilot").exists()

    dockerfile = (APPS_API_DIR / "Dockerfile").read_text(encoding="utf-8")
    assert "apps/pilot" not in dockerfile
    assert "inference_admin" not in dockerfile
    for compose_file in (ROOT / "deploy").rglob("*.yml"):
        text = compose_file.read_text(encoding="utf-8")
        assert "apps/pilot" not in text, compose_file


def test_api_app_has_no_pilot_references():
    offenders: list[str] = []
    for path in sorted((APPS_API_DIR / "app").rglob("*.py")):
        if "__pycache__" in path.parts:
            continue
        text = path.read_text(encoding="utf-8")
        for marker in FORBIDDEN_API_REFERENCES:
            if marker in text:
                offenders.append(f"{path.relative_to(ROOT)} contains {marker!r}")
    assert offenders == []


def test_pilot_package_not_imported_by_offline_route_modules():
    route_dir = APPS_API_DIR / "app" / "api" / "v1"
    for path in sorted(route_dir.glob("*.py")):
        text = path.read_text(encoding="utf-8")
        assert "apps.pilot" not in text
        assert "model-providers" not in text
        assert "model-deployments" not in text


def test_offline_compliance_scan_has_no_blockers_and_excludes_pilot():
    checker = _load_offline_checker()
    assert "apps/pilot" not in checker.SCAN_DIRS
    blockers = [finding for finding in checker.scan() if finding.level == "BLOCKER"]
    assert not blockers, [f"{item.path}:{item.lineno} [{item.host}]" for item in blockers]

    # 新增源码只出现允许的内网/占位主机，且无凭据字面量。
    for path in (INTERNAL_SOURCE, PILOT_SOURCE, PILOT_DIR / "__init__.py"):
        text = path.read_text(encoding="utf-8")
        for match in checker.URL_RE.finditer(text):
            host = match.group(1)
            assert checker._is_allowed_host(host), f"{path.name}: {host}"
        assert "sk-" not in text
        assert "Bearer " not in text


def test_new_modules_only_use_stdlib_and_existing_dependencies():
    allowed_roots = {
        "__future__",
        "collections",
        "dataclasses",
        "datetime",
        "hashlib",
        "ipaddress",
        "json",
        "re",
        "typing",
        "urllib",
        "uuid",
        "pydantic",
        "sqlalchemy",
        "app",
    }
    for path in (INTERNAL_SOURCE, PILOT_SOURCE, PILOT_DIR / "__init__.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module:
                roots = [node.module.split(".")[0]]
            elif isinstance(node, ast.Import):
                roots = [alias.name.split(".")[0] for alias in node.names]
            else:
                continue
            assert roots
            for root in roots:
                assert root in allowed_roots, (
                    f"{path.name}: unexpected import {root}"
                )
