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
import asyncio
import importlib.util
import json
import socket
import ssl
import sys
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Iterator

import httpcore
import httpx
import pytest
import pytest_asyncio
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID
from pydantic import ValidationError
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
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


_TEST_INTERNAL_HOST_ADDRESSES: dict[str, tuple[str, ...]] = {
    "localhost": ("127.0.0.1",),
    "llm-gateway": ("10.0.0.5",),
    "llm.default.svc.cluster.local": ("10.0.0.6",),
    "inference.internal": ("10.0.0.7",),
    "model.local": ("10.0.0.8",),
    "api.svc": ("10.0.0.9",),
}


def _addrinfo_records(*addresses: str):
    return [
        (
            socket.AF_INET6 if ":" in address else socket.AF_INET,
            socket.SOCK_STREAM,
            socket.IPPROTO_TCP,
            "",
            (address, 0),
        )
        for address in addresses
    ]


@pytest.fixture(autouse=True)
def _offline_resolver(monkeypatch: pytest.MonkeyPatch) -> None:
    """测试进程不发起真实 DNS 查询：仅已知内网测试主机名映射到内网地址。"""

    def fake_getaddrinfo(host: Any = None, *args: Any, **kwargs: Any):
        if host in _TEST_INTERNAL_HOST_ADDRESSES:
            return _addrinfo_records(*_TEST_INTERNAL_HOST_ADDRESSES[host])
        raise socket.gaierror(socket.EAI_NONAME, "offline test resolver")

    monkeypatch.setattr(socket, "getaddrinfo", fake_getaddrinfo)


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


def _caller_row(deployment_id: str = "CallerRow") -> ModelDeployment:
    return ModelDeployment(
        deployment_id=deployment_id,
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


def _load_offline_checker():
    spec = importlib.util.spec_from_file_location(
        "dev11_check_offline_compliance", OFFLINE_CHECKER
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


class _LocalServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def _llm_handler(received: list[dict[str, Any]]) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *args: Any, **kwargs: Any) -> None:  # noqa: D401
            return

        def do_CONNECT(self) -> None:  # noqa: N802
            # 代理若被误用，HTTPS 请求会先以 CONNECT 到达代理：记录并拒绝。
            received.append({"method": "CONNECT", "path": self.path, "headers": {}})
            self.send_response(502)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def do_POST(self) -> None:  # noqa: N802
            length = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(length) if length else b""
            try:
                payload = json.loads(raw.decode("utf-8")) if raw else {}
            except ValueError:
                payload = {}
            received.append(
                {
                    "path": self.path,
                    "headers": {k.lower(): v for k, v in self.headers.items()},
                    "body": payload,
                }
            )
            if payload.get("stream"):
                status = 200
                content = (
                    'data: {"choices":[{"delta":{"content":"direct-chunk"}}]}\n\n'
                    "data: [DONE]\n\n"
                ).encode("utf-8")
                headers = {"Content-Type": "text/event-stream"}
            else:
                status = 200
                content = json.dumps(
                    {"choices": [{"message": {"content": "direct-ok"}}]}
                ).encode("utf-8")
                headers = {"Content-Type": "application/json"}
            self.send_response(status)
            for key, value in headers.items():
                self.send_header(key, value)
            self.send_header("Content-Length", str(len(content)))
            self.end_headers()
            self.wfile.write(content)

    return Handler


@contextmanager
def _local_llm_server() -> Iterator[tuple[ThreadingHTTPServer, list[dict[str, Any]]]]:
    """本地回环 OpenAI 兼容桩服务：只记录请求并返回确定性响应。"""
    received: list[dict[str, Any]] = []
    server = _LocalServer(("127.0.0.1", 0), _llm_handler(received))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server, received
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def _issue_private_ca_bundle(tmp_path: Path) -> tuple[Path, Path, Path]:
    """生成本地私有 CA 与由该 CA 签发的服务器证书（只写临时目录，不触网）。"""
    now = datetime.now(timezone.utc)
    ca_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    ca_name = x509.Name(
        [x509.NameAttribute(NameOID.COMMON_NAME, "DEV11 Test Private CA")]
    )
    ca_cert = (
        x509.CertificateBuilder()
        .subject_name(ca_name)
        .issuer_name(ca_name)
        .public_key(ca_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(days=1))
        .not_valid_after(now + timedelta(days=30))
        .add_extension(
            x509.BasicConstraints(ca=True, path_length=None), critical=True
        )
        .sign(ca_key, hashes.SHA256())
    )
    server_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    server_name = x509.Name(
        [x509.NameAttribute(NameOID.COMMON_NAME, "gateway.internal")]
    )
    server_cert = (
        x509.CertificateBuilder()
        .subject_name(server_name)
        .issuer_name(ca_name)
        .public_key(server_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(days=1))
        .not_valid_after(now + timedelta(days=30))
        .add_extension(
            x509.SubjectAlternativeName(
                [
                    x509.DNSName("gateway.internal"),
                    x509.DNSName("inference.internal"),
                ]
            ),
            critical=False,
        )
        .add_extension(
            x509.ExtendedKeyUsage([x509.oid.ExtendedKeyUsageOID.SERVER_AUTH]),
            critical=False,
        )
        .add_extension(
            x509.BasicConstraints(ca=False, path_length=None), critical=True
        )
        .sign(ca_key, hashes.SHA256())
    )
    ca_path = tmp_path / "dev11-private-ca.pem"
    cert_path = tmp_path / "dev11-server-cert.pem"
    key_path = tmp_path / "dev11-server-key.pem"
    ca_path.write_bytes(ca_cert.public_bytes(serialization.Encoding.PEM))
    cert_path.write_bytes(server_cert.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(
        server_key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    return ca_path, cert_path, key_path


@contextmanager
def _local_https_llm_server(
    cert_path: Path, key_path: Path
) -> Iterator[tuple[ThreadingHTTPServer, list[dict[str, Any]], list[str | None]]]:
    """本地 HTTPS OpenAI 兼容桩服务，并记录客户端握手的 TLS SNI。"""
    received: list[dict[str, Any]] = []
    sni_names: list[str | None] = []
    server = _LocalServer(("127.0.0.1", 0), _llm_handler(received))
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(certfile=str(cert_path), keyfile=str(key_path))

    def _record_sni(_sslobj: Any, server_name: str | None, _ctx: Any) -> None:
        sni_names.append(server_name)

    context.sni_callback = _record_sni
    server.socket = context.wrap_socket(server.socket, server_side=True)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server, received, sni_names
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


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


@pytest.mark.parametrize(
    "raw",
    [
        "http://0x08080808:8000/v1",
        "http://0x7f000001/v1",
        "http://134744072/v1",
        "http://0177.0.0.1/v1",
        "http://0x7f.0.0.1/v1",
        "http://0177.0x0.0.1/v1",
        "http://127.1/v1",
        "http://2130706433/v1",
        "http://[::ffff:8.8.8.8]:8000/v1",
        "http://[::ffff:808:808]/v1",
        "http://[::ffff:127.0.0.1]/v1",
        "http://1llm-gateway/v1",
    ],
)
def test_validate_internal_endpoint_rejects_numeric_alias_hosts(raw: str):
    with pytest.raises(internal.InvalidEndpointError):
        internal.validate_internal_endpoint(raw)


def _fake_resolver(*addresses: str):
    def fake_getaddrinfo(host: Any = None, *args: Any, **kwargs: Any):
        return [
            (
                socket.AF_INET6 if ":" in address else socket.AF_INET,
                socket.SOCK_STREAM,
                socket.IPPROTO_TCP,
                "",
                (address, 0),
            )
            for address in addresses
        ]

    return fake_getaddrinfo


def test_validate_internal_endpoint_requires_resolved_addresses_internal(
    monkeypatch: pytest.MonkeyPatch,
):
    # 解析到内网地址：接受。
    monkeypatch.setattr(socket, "getaddrinfo", _fake_resolver("10.0.0.5", "127.0.0.1"))
    assert (
        internal.validate_internal_endpoint("http://llm-gateway:8000/v1")
        == "http://llm-gateway:8000/v1"
    )
    assert (
        internal.validate_internal_endpoint("http://inference.internal/v1")
        == "http://inference.internal/v1"
    )

    # 任一解析结果为公网地址：拒绝单标签服务名与内网后缀。
    for addresses in (
        ("203.0.113.10",),
        ("10.0.0.5", "203.0.113.10"),
        ("2001:4860:4860::8888",),
    ):
        monkeypatch.setattr(socket, "getaddrinfo", _fake_resolver(*addresses))
        for raw in (
            "http://llm-gateway:8000/v1",
            "http://inference.internal/v1",
        ):
            with pytest.raises(internal.ExternalEndpointRejected):
                internal.validate_internal_endpoint(raw)

    # 解析失败：不得按离线语义放行给连接阶段再次解析，必须直接拒绝。
    def unresolved(host: Any = None, *args: Any, **kwargs: Any):
        raise socket.gaierror(socket.EAI_NONAME, "unresolved")

    monkeypatch.setattr(socket, "getaddrinfo", unresolved)
    for raw in (
        "http://llm-gateway:8000/v1",
        "http://inference.internal/v1",
        "http://model.local:5000",
    ):
        with pytest.raises(internal.ExternalEndpointRejected):
            internal.validate_internal_endpoint(raw)
        with pytest.raises(internal.ExternalEndpointRejected):
            internal.resolve_internal_endpoint(raw)

    # 解析返回空地址列表同样拒绝。
    monkeypatch.setattr(socket, "getaddrinfo", lambda *args, **kwargs: [])
    with pytest.raises(internal.ExternalEndpointRejected):
        internal.validate_internal_endpoint("http://llm-gateway:8000/v1")


def test_resolve_internal_endpoint_pins_validated_addresses(
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setattr(
        socket, "getaddrinfo", _fake_resolver("10.0.0.5", "127.0.0.1", "10.0.0.5")
    )
    resolved = internal.resolve_internal_endpoint(
        "http://llm-gateway:8000/v1/"
    )
    assert resolved.url == "http://llm-gateway:8000/v1"
    assert resolved.host == "llm-gateway"
    assert resolved.addresses == ("10.0.0.5", "127.0.0.1")

    literal = internal.resolve_internal_endpoint("http://10.0.0.5:8000/v1")
    assert literal.host == "10.0.0.5"
    assert literal.addresses == ("10.0.0.5",)

    ipv6 = internal.resolve_internal_endpoint("http://[::1]:8080/v1")
    assert ipv6.host == "::1"
    assert ipv6.addresses == ("::1",)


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
async def test_register_internal_deployment_rolls_back_in_empty_sqlite_transaction(
    db: AsyncSession,
):
    # 调用方没有任何待写数据时，SQLite 底层未开启真实事务；
    # 登记的 SAVEPOINT 不得提前提交，调用方 rollback 后必须清零。
    view = await internal.register_internal_deployment(db, _spec())
    assert view.deployment_id == "InternalQwen"
    count = (
        await db.execute(select(func.count()).select_from(ModelDeployment))
    ).scalar_one()
    assert count == 1
    await db.rollback()
    count_after = (
        await db.execute(select(func.count()).select_from(ModelDeployment))
    ).scalar_one()
    assert count_after == 0


@pytest.mark.asyncio
async def test_register_internal_deployment_propagates_caller_pending_unique_conflict():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    try:
        async with engine.begin() as conn:
            await conn.run_sync(
                Base.metadata.create_all, tables=[ModelDeployment.__table__]
            )
        session_factory = async_sessionmaker(
            engine, expire_on_commit=False, autoflush=False
        )
        async with session_factory() as session:
            # autoflush=False：调用方两条待写行存在唯一键冲突，预 flush 时
            # 应原样抛出 IntegrityError，不得被误判为本次插入竞争或覆盖。
            session.add(_caller_row("CallerDup"))
            session.add(_caller_row("CallerDup"))
            with pytest.raises(IntegrityError) as exc_info:
                await internal.register_internal_deployment(session, _spec())
            assert not isinstance(exc_info.value, internal.DeploymentConflictError)
            await session.rollback()
            ids = (
                await session.execute(select(ModelDeployment.deployment_id))
            ).scalars().all()
            assert ids == []
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_register_internal_deployment_keeps_caller_pending_rows_and_rolls_back(
    db: AsyncSession,
):
    db.add(_caller_row())
    await internal.register_internal_deployment(db, _spec())
    count = (
        await db.execute(select(func.count()).select_from(ModelDeployment))
    ).scalar_one()
    assert count == 2
    await db.rollback()
    count_after = (
        await db.execute(select(func.count()).select_from(ModelDeployment))
    ).scalar_one()
    assert count_after == 0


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
    assert kwargs["trust_env"] is False
    assert kwargs["pinned_addresses"] == ("10.0.0.5",)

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
    assert stream_kwargs["trust_env"] is False
    assert stream_kwargs["pinned_addresses"] == ("10.0.0.5",)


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
async def test_adapter_rejects_numeric_alias_endpoints_without_calling_client(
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

    alias_urls = (
        "http://0x08080808:8000/v1",
        "http://134744072/v1",
        "http://0177.0.0.1/v1",
        "http://0x7f.0.0.1/v1",
        "http://0177.0x0.0.1/v1",
        "http://[::ffff:8.8.8.8]:8000/v1",
        "http://[::ffff:808:808]/v1",
    )
    for base_url in alias_urls:
        # 声明端点本身为数字别名，全局配置为合法内网地址。
        monkeypatch.setenv("AGENT_LLM_BASE_URL", "http://127.0.0.1:3425/v1")
        declared = internal.InternalInferenceAdapter(
            {"base_url": base_url, "model": "m"}
        )
        with pytest.raises(internal.ExternalEndpointRejected):
            declared.validate_config()
        with pytest.raises(internal.ExternalEndpointRejected):
            declared.view()
        with pytest.raises(internal.ExternalEndpointRejected):
            await declared.chat([{"role": "user", "content": "hi"}])
        with pytest.raises(internal.ExternalEndpointRejected):
            async for _ in declared.stream([{"role": "user", "content": "hi"}]):
                pass

        # 全局生效端点为数字别名：同样拒绝且不调用客户端。
        monkeypatch.setenv("AGENT_LLM_BASE_URL", base_url)
        from_settings = internal.InternalInferenceAdapter({"model": "m"})
        with pytest.raises(internal.ExternalEndpointRejected):
            from_settings.validate_config()
        with pytest.raises(internal.ExternalEndpointRejected):
            await from_settings.chat([{"role": "user", "content": "hi"}])
        with pytest.raises(internal.ExternalEndpointRejected):
            async for _ in from_settings.stream([{"role": "user", "content": "hi"}]):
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


@pytest.mark.asyncio
async def test_adapter_pins_validated_config_snapshot_against_drift(
    monkeypatch: pytest.MonkeyPatch,
):
    endpoint_a = "http://10.0.0.5:8000/v1"
    key_a = "sk-internal-snapshot-a"
    endpoint_b = "http://10.0.0.9:9000/v1"
    key_b = "sk-drifted-key-b"
    monkeypatch.setenv("AGENT_LLM_BASE_URL", endpoint_a + "/")
    monkeypatch.setenv("AGENT_LLM_API_KEY", key_a)

    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        payload = json.loads(request.content.decode("utf-8"))
        if payload.get("stream"):
            body = (
                'data: {"choices":[{"delta":{"content":"chunk"}}]}\n\n'
                "data: [DONE]\n\n"
            )
            return httpx.Response(
                200,
                content=body.encode("utf-8"),
                headers={"content-type": "text/event-stream"},
            )
        return httpx.Response(
            200, json={"choices": [{"message": {"content": "ok-snapshot"}}]}
        )

    transport = httpx.MockTransport(handler)
    adapter = internal.InternalInferenceAdapter(
        {
            "base_url": endpoint_a + "/",
            "model": "internal-qwen",
            "api_key": key_a,
        },
        transport=transport,
    )
    real_settings = llm.llm_settings
    settings_reads: list[int] = []

    def drifting_settings() -> dict[str, Any]:
        cfg = real_settings()
        settings_reads.append(1)
        # 适配器完成校验读取后，环境立刻漂移到未校验的地址与凭据。
        monkeypatch.setenv("AGENT_LLM_BASE_URL", endpoint_b)
        monkeypatch.setenv("AGENT_LLM_API_KEY", key_b)
        return cfg

    monkeypatch.setattr(llm, "llm_settings", drifting_settings)

    result = await adapter.chat([{"role": "user", "content": "hi"}])
    assert result == "ok-snapshot"
    assert len(settings_reads) == 1
    assert len(requests) == 1
    assert str(requests[0].url) == endpoint_a + "/chat/completions"
    assert requests[0].headers["authorization"] == f"Bearer {key_a}"

    # 流式调用同样只读一次配置并固定到已校验快照。
    monkeypatch.setenv("AGENT_LLM_BASE_URL", endpoint_a + "/")
    monkeypatch.setenv("AGENT_LLM_API_KEY", key_a)
    settings_reads.clear()
    requests.clear()
    events = [
        event
        async for event in adapter.stream([{"role": "user", "content": "hi"}])
    ]
    assert events == [{"type": "content", "text": "chunk"}]
    assert len(settings_reads) == 1
    assert len(requests) == 1
    assert str(requests[0].url) == endpoint_a + "/chat/completions"
    assert requests[0].headers["authorization"] == f"Bearer {key_a}"

    # 环境当前已漂移到 B：声明配置与全局不一致，直接拒绝且不发起请求。
    requests.clear()
    with pytest.raises(internal.ConfigurationMismatch) as exc_info:
        await adapter.chat([{"role": "user", "content": "hi"}])
    assert key_a not in str(exc_info.value)
    assert key_b not in str(exc_info.value)
    assert requests == []
    with pytest.raises(internal.ConfigurationMismatch):
        async for _ in adapter.stream([{"role": "user", "content": "hi"}]):
            pass
    assert requests == []

    # 适配器实例始终不保留明文 key。
    dumped = repr(vars(adapter))
    assert key_a not in dumped
    assert key_b not in dumped


class _FakeInnerBackend:
    def __init__(self, failures: set[str] | None = None) -> None:
        self.calls: list[tuple[str, int]] = []
        self.timeouts: list[float | None] = []
        self._failures = failures or set()

    async def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: Any | None = None,
    ) -> Any:
        self.calls.append((host, port))
        self.timeouts.append(timeout)
        if host in self._failures:
            raise OSError(f"connection failed: {host}")
        return ("stream", host, port)

    async def connect_unix_socket(self, *args: Any, **kwargs: Any) -> Any:
        raise AssertionError("unexpected unix socket")

    async def sleep(self, seconds: float) -> None:
        return None


@pytest.mark.asyncio
async def test_pinned_network_backend_only_dials_validated_addresses():
    inner = _FakeInnerBackend()
    backend = llm._PinnedNetworkBackend(
        inner,
        expected_host="gateway.internal",
        addresses=("10.0.0.5", "10.0.0.6", "10.0.0.7"),
    )
    assert await backend.connect_tcp("gateway.internal", 8000, timeout=1) == (
        "stream",
        "10.0.0.5",
        8000,
    )
    assert inner.calls == [("10.0.0.5", 8000)]

    # 主机名不匹配：拒绝且绝不拨号。
    inner.calls.clear()
    with pytest.raises(httpcore.ConnectError, match="拒绝连接未校验主机"):
        await backend.connect_tcp("public.invalid", 8000)
    assert inner.calls == []
    with pytest.raises(httpcore.ConnectError, match="拒绝连接未校验主机"):
        await backend.connect_tcp("10.0.0.5", 8000)
    assert inner.calls == []

    # Unix socket 一律拒绝。
    with pytest.raises(httpcore.ConnectError, match="Unix 域套接字"):
        await backend.connect_unix_socket("/tmp/sock")
    assert inner.calls == []

    # 首个固定地址失败时只尝试其余已校验地址，仍不解析主机名。
    failing = _FakeInnerBackend(failures={"10.0.0.5"})
    fallback = llm._PinnedNetworkBackend(
        failing,
        expected_host="gateway.internal",
        addresses=("10.0.0.5", "10.0.0.6"),
    )
    assert await fallback.connect_tcp("gateway.internal", 9000) == (
        "stream",
        "10.0.0.6",
        9000,
    )
    assert failing.calls == [("10.0.0.5", 9000), ("10.0.0.6", 9000)]

    # 没有固定地址时拒绝构造，避免退化成自由解析。
    with pytest.raises(ValueError):
        llm._PinnedNetworkBackend(inner, expected_host="gateway.internal", addresses=())


class _BudgetConsumingBackend:
    """模拟每次拨号都耗尽所给超时预算的底层网络后端。"""

    def __init__(self, clock: list[float], spend: float) -> None:
        self._clock = clock
        self._spend = spend
        self.calls: list[tuple[str, float | None]] = []

    async def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: Any | None = None,
    ) -> Any:
        self.calls.append((host, timeout))
        # 每次拨号消耗固定时间；若剩余预算不足则按剩余时间超时。
        consumed = self._spend if timeout is None else min(self._spend, timeout)
        self._clock[0] += consumed
        if timeout is None or self._spend >= timeout:
            raise httpcore.ConnectTimeout(f"connect timed out: {host}")
        raise OSError(f"connection refused: {host}")

    async def connect_unix_socket(self, *args: Any, **kwargs: Any) -> Any:
        raise AssertionError("unexpected unix socket")

    async def sleep(self, seconds: float) -> None:
        return None


@pytest.mark.asyncio
async def test_pinned_network_backend_shares_single_timeout_budget_across_addresses():
    # 3 个固定地址共享同一总预算 80ms：每个地址只能拿到剩余时间。
    clock = [100.0]
    inner = _BudgetConsumingBackend(clock, spend=0.03)
    backend = llm._PinnedNetworkBackend(
        inner,
        expected_host="gateway.internal",
        addresses=("10.0.0.5", "10.0.0.6", "10.0.0.7"),
        clock=lambda: clock[0],
    )
    with pytest.raises(httpcore.ConnectTimeout):
        await backend.connect_tcp("gateway.internal", 8000, timeout=0.08)
    assert [host for host, _ in inner.calls] == ["10.0.0.5", "10.0.0.6", "10.0.0.7"]
    first, second, third = (timeout for _, timeout in inner.calls)
    assert first == pytest.approx(0.08)
    assert second == pytest.approx(0.05)
    assert third == pytest.approx(0.02)
    assert clock[0] - 100.0 == pytest.approx(0.08)

    # 预算已耗尽时不再继续尝试后续地址。
    clock = [200.0]
    exhausted = _BudgetConsumingBackend(clock, spend=0.06)
    backend2 = llm._PinnedNetworkBackend(
        exhausted,
        expected_host="gateway.internal",
        addresses=("10.0.0.5", "10.0.0.6", "10.0.0.7"),
        clock=lambda: clock[0],
    )
    with pytest.raises(httpcore.ConnectTimeout):
        await backend2.connect_tcp("gateway.internal", 8000, timeout=0.05)
    assert [host for host, _ in exhausted.calls] == ["10.0.0.5"]

    # 零预算直接拒绝，不发起任何拨号。
    clock = [300.0]
    zero = _BudgetConsumingBackend(clock, spend=0.01)
    backend3 = llm._PinnedNetworkBackend(
        zero,
        expected_host="gateway.internal",
        addresses=("10.0.0.5", "10.0.0.6"),
        clock=lambda: clock[0],
    )
    with pytest.raises(httpcore.ConnectTimeout):
        await backend3.connect_tcp("gateway.internal", 8000, timeout=0)
    assert zero.calls == []


@pytest.mark.asyncio
async def test_pinned_network_backend_total_time_bounded_for_three_addresses():
    # 真实计时：3 个各耗 80ms 的地址，总耗时仍受 80ms 预算约束（而非 240ms）。
    class _SlowBackend:
        def __init__(self) -> None:
            self.calls: list[tuple[str, float | None]] = []

        async def connect_tcp(self, host, port, timeout=None, **_kwargs):
            self.calls.append((host, timeout))
            delay = 0.08 if timeout is None else min(0.08, timeout)
            if delay > 0:
                await asyncio.sleep(delay)
            raise httpcore.ConnectTimeout(f"connect timed out: {host}")

        async def connect_unix_socket(self, *args: Any, **kwargs: Any) -> Any:
            raise AssertionError("unexpected unix socket")

        async def sleep(self, seconds: float) -> None:
            return None

    slow = _SlowBackend()
    backend = llm._PinnedNetworkBackend(
        slow,
        expected_host="gateway.internal",
        addresses=("10.0.0.5", "10.0.0.6", "10.0.0.7"),
    )
    started = time.monotonic()
    with pytest.raises(httpcore.ConnectTimeout):
        await backend.connect_tcp("gateway.internal", 8000, timeout=0.08)
    elapsed = time.monotonic() - started
    assert elapsed < 0.16, f"多地址总耗时超出预算: {elapsed:.3f}s"
    assert len(slow.calls) <= 2
    timeouts = [timeout for _, timeout in slow.calls]
    assert all(value is not None and value > 0 for value in timeouts)
    assert timeouts == sorted(timeouts, reverse=True)


def test_llm_default_client_kwargs_preserve_existing_behavior():
    # 默认调用方不传新参数：不注入 transport / trust_env / verify，行为与之前一致。
    assert llm._client_kwargs({"timeout": 3.0}, None) == {"timeout": 3.0}
    custom = object()
    assert llm._client_kwargs({"timeout": 3.0}, custom) == {
        "timeout": 3.0,
        "transport": custom,
    }


def test_pinned_ssl_context_keeps_private_ca_trust_when_env_proxy_disabled(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    ca_path, _cert_path, _key_path = _issue_private_ca_bundle(tmp_path)
    monkeypatch.delenv("SSL_CERT_FILE", raising=False)
    monkeypatch.delenv("SSL_CERT_DIR", raising=False)
    baseline = llm._build_pinned_ssl_context()
    baseline_stats = baseline.cert_store_stats()
    monkeypatch.setenv("SSL_CERT_FILE", str(ca_path))
    monkeypatch.delenv("SSL_CERT_DIR", raising=False)
    context = llm._build_pinned_ssl_context()
    assert isinstance(context, ssl.SSLContext)
    assert context.verify_mode == ssl.CERT_REQUIRED
    assert context.check_hostname is True
    # 私有 CA 与默认根证书合并加载，而不是互相替换。
    stats = context.cert_store_stats()
    assert stats["x509_ca"] == baseline_stats["x509_ca"] + 1

    # 固定 IP 传输层与显式 trust_env=False 路径都使用该上下文，且不读取环境代理。
    cfg = {"base_url": "https://gateway.internal/v1", "timeout": 3.0}
    transport = llm._build_pinned_transport(cfg, ("127.0.0.1",))
    pool = transport._pool
    assert isinstance(pool, httpcore.AsyncConnectionPool)
    assert not isinstance(pool, httpcore.AsyncHTTPProxy)
    assert pool._ssl_context.verify_mode == ssl.CERT_REQUIRED
    assert pool._ssl_context.check_hostname is True
    assert pool._ssl_context.cert_store_stats()["x509_ca"] == stats["x509_ca"]
    kwargs = llm._client_kwargs(cfg, None, trust_env=False)
    assert kwargs["trust_env"] is False
    assert isinstance(kwargs["verify"], ssl.SSLContext)
    assert kwargs["verify"].cert_store_stats()["x509_ca"] == stats["x509_ca"]
    assert "proxy" not in kwargs and "mounts" not in kwargs


def test_pinned_ssl_context_honors_cert_file_and_cert_dir_env(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    recorded: list[tuple[str | None, str | None]] = []

    class _RecordingContext:
        verify_mode = ssl.CERT_REQUIRED
        check_hostname = True

        def load_verify_locations(
            self,
            cafile: str | None = None,
            capath: str | None = None,
            cadata: Any = None,
        ) -> None:
            recorded.append((cafile, capath))

    monkeypatch.setattr(
        llm.ssl, "create_default_context", lambda **kwargs: _RecordingContext()
    )
    ca_file = tmp_path / "ca.pem"
    ca_dir = tmp_path / "ca-dir"
    monkeypatch.setenv("SSL_CERT_FILE", str(ca_file))
    monkeypatch.setenv("SSL_CERT_DIR", str(ca_dir))
    context = llm._build_pinned_ssl_context()
    assert isinstance(context, _RecordingContext)
    assert recorded == [(str(ca_file), None), (None, str(ca_dir))]

    # 未设置环境变量时不额外加载，只保留默认根证书。
    recorded.clear()
    monkeypatch.delenv("SSL_CERT_FILE", raising=False)
    monkeypatch.delenv("SSL_CERT_DIR", raising=False)
    llm._build_pinned_ssl_context()
    assert recorded == []


@pytest.mark.asyncio
async def test_adapter_https_uses_private_ca_and_sni_without_env_proxy(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    ca_path, cert_path, key_path = _issue_private_ca_bundle(tmp_path)
    with _local_https_llm_server(cert_path, key_path) as (
        target_server,
        target_received,
        sni_names,
    ), _local_llm_server() as (proxy_server, proxy_received):
        target_port = target_server.server_address[1]
        proxy_url = f"http://127.0.0.1:{proxy_server.server_address[1]}"
        endpoint = f"https://gateway.internal:{target_port}/v1"

        monkeypatch.setenv("SSL_CERT_FILE", str(ca_path))
        monkeypatch.delenv("SSL_CERT_DIR", raising=False)
        monkeypatch.setenv("AGENT_LLM_BASE_URL", endpoint)
        monkeypatch.setenv("AGENT_LLM_API_KEY", "sk-https-key")
        monkeypatch.setenv("AGENT_LLM_TIMEOUT_SECONDS", "5")
        monkeypatch.setenv("AGENT_LLM_RETRIES", "0")
        for name in (
            "HTTP_PROXY",
            "HTTPS_PROXY",
            "ALL_PROXY",
            "http_proxy",
            "https_proxy",
            "all_proxy",
        ):
            monkeypatch.setenv(name, proxy_url)
        for name in ("NO_PROXY", "no_proxy"):
            monkeypatch.delenv(name, raising=False)
        monkeypatch.setattr(socket, "getaddrinfo", _fake_resolver("127.0.0.1"))

        adapter = internal.InternalInferenceAdapter(
            {"base_url": endpoint, "model": "internal-qwen", "api_key": "sk-https-key"}
        )
        assert await adapter.chat([{"role": "user", "content": "hi"}]) == "direct-ok"
        events = [
            event
            async for event in adapter.stream([{"role": "user", "content": "hi"}])
        ]
        assert events == [{"type": "content", "text": "direct-chunk"}]

        # 直连固定 IP，且 TLS SNI / Host 仍是校验过的原主机名。
        assert proxy_received == []
        assert len(target_received) == 2
        assert all(
            item["headers"]["host"] == f"gateway.internal:{target_port}"
            for item in target_received
        )
        assert sni_names == ["gateway.internal", "gateway.internal"]

        # 去掉私有 CA 信任后同一 HTTPS 握手必须失败（证明上述成功依赖私有 CA）。
        monkeypatch.delenv("SSL_CERT_FILE", raising=False)
        monkeypatch.setenv("AGENT_LLM_RETRIES", "0")
        with pytest.raises(httpx.ConnectError):
            await adapter.chat([{"role": "user", "content": "hi"}])
        assert proxy_received == []
        assert len(target_received) == 2


@pytest.mark.asyncio
async def test_adapter_pins_dns_resolved_ip_and_survives_rebinding(
    monkeypatch: pytest.MonkeyPatch,
):
    with _local_llm_server() as (server, received):
        port = server.server_address[1]
        endpoint = f"http://gateway.internal:{port}/v1"
        monkeypatch.setenv("AGENT_LLM_BASE_URL", endpoint)
        monkeypatch.setenv("AGENT_LLM_API_KEY", "sk-rebind-key")
        monkeypatch.setenv("AGENT_LLM_TIMEOUT_SECONDS", "1")
        monkeypatch.setenv("AGENT_LLM_RETRIES", "0")

        state = {"calls": 0}

        def rebinding_resolver(host: Any = None, *args: Any, **kwargs: Any):
            assert host == "gateway.internal"
            state["calls"] += 1
            # 首次校验解析到私网 127.0.0.1；连接阶段若再解析会得到不同地址。
            address = "127.0.0.1" if state["calls"] <= 2 else "127.0.0.2"
            return _addrinfo_records(address)

        monkeypatch.setattr(socket, "getaddrinfo", rebinding_resolver)

        adapter = internal.InternalInferenceAdapter(
            {
                "base_url": endpoint,
                "model": "internal-qwen",
                "api_key": "sk-rebind-key",
            }
        )
        result = await adapter.chat([{"role": "user", "content": "hi"}])
        assert result == "direct-ok"
        assert state["calls"] == 2
        assert len(received) == 1
        assert received[0]["path"] == "/v1/chat/completions"
        assert received[0]["headers"]["host"] == f"gateway.internal:{port}"

        state["calls"] = 0
        events = [
            event
            async for event in adapter.stream([{"role": "user", "content": "hi"}])
        ]
        assert events == [{"type": "content", "text": "direct-chunk"}]
        assert state["calls"] == 2
        assert len(received) == 2
        assert received[1]["headers"]["host"] == f"gateway.internal:{port}"


@pytest.mark.asyncio
async def test_adapter_rejects_unresolved_endpoint_without_connecting(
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

    def unresolved(host: Any = None, *args: Any, **kwargs: Any):
        raise socket.gaierror(socket.EAI_NONAME, "unresolved")

    monkeypatch.setattr(socket, "getaddrinfo", unresolved)
    monkeypatch.setattr(
        socket,
        "create_connection",
        lambda *args, **kwargs: pytest.fail("初次解析失败不得连接"),
    )

    endpoint = "http://unresolved.internal:8000/v1"
    monkeypatch.setenv("AGENT_LLM_BASE_URL", endpoint)
    monkeypatch.setenv("AGENT_LLM_API_KEY", "sk-unresolved-key")
    adapter = internal.InternalInferenceAdapter(
        {"base_url": endpoint, "model": "internal-qwen", "api_key": "sk-unresolved-key"}
    )
    with pytest.raises(internal.ExternalEndpointRejected):
        adapter.validate_config()
    with pytest.raises(internal.ExternalEndpointRejected):
        await adapter.chat([{"role": "user", "content": "hi"}])
    with pytest.raises(internal.ExternalEndpointRejected):
        async for _ in adapter.stream([{"role": "user", "content": "hi"}]):
            pass
    assert called == []


@pytest.mark.asyncio
async def test_adapter_ignores_environment_proxy_and_connects_directly(
    monkeypatch: pytest.MonkeyPatch,
):
    with _local_llm_server() as (target_server, target_received), _local_llm_server() as (
        proxy_server,
        proxy_received,
    ):
        target_port = target_server.server_address[1]
        proxy_port = proxy_server.server_address[1]
        endpoint = f"http://gateway.internal:{target_port}/v1"
        proxy_url = f"http://127.0.0.1:{proxy_port}"

        monkeypatch.setenv("AGENT_LLM_BASE_URL", endpoint)
        monkeypatch.setenv("AGENT_LLM_API_KEY", "sk-proxy-key")
        monkeypatch.setenv("AGENT_LLM_TIMEOUT_SECONDS", "5")
        monkeypatch.setenv("AGENT_LLM_RETRIES", "0")
        for name in (
            "HTTP_PROXY",
            "HTTPS_PROXY",
            "ALL_PROXY",
            "http_proxy",
            "https_proxy",
            "all_proxy",
        ):
            monkeypatch.setenv(name, proxy_url)
        for name in ("NO_PROXY", "no_proxy"):
            monkeypatch.delenv(name, raising=False)

        monkeypatch.setattr(socket, "getaddrinfo", _fake_resolver("127.0.0.1"))
        adapter = internal.InternalInferenceAdapter(
            {"base_url": endpoint, "model": "internal-qwen", "api_key": "sk-proxy-key"}
        )
        assert await adapter.chat([{"role": "user", "content": "hi"}]) == "direct-ok"
        events = [
            event
            async for event in adapter.stream([{"role": "user", "content": "hi"}])
        ]
        assert events == [{"type": "content", "text": "direct-chunk"}]
        assert proxy_received == []
        assert len(target_received) == 2
        assert all(
            item["headers"]["host"] == f"gateway.internal:{target_port}"
            for item in target_received
        )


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


def test_pilot_model_assignment_error_hides_plaintext_input():
    req = pilot.ProviderRegisterRequest(**_provider_payload())
    with pytest.raises(ValidationError) as exc_info:
        req.credential_ref = "sk-plaintext-assignment-secret"
    assert "sk-plaintext-assignment-secret" not in str(exc_info.value)
    assert "sk-plaintext-assignment-secret" not in repr(exc_info.value)
    assert req.credential_ref == "secretref:demo_01"


def test_pilot_validation_errors_do_not_echo_unknown_fields_or_inputs():
    admin = pilot.PilotInferenceAdmin()
    unknown_field = "user_controlled_field_zzz"
    secret_value = "sk-extra-secret-value"
    payloads = [
        (
            {**_provider_payload(), unknown_field: secret_value},
            (unknown_field, secret_value),
            ["body"],
        ),
        (
            _provider_payload(credential_ref="sk-" + "x" * 512),
            ("sk-" + "x" * 64,),
            ["credential_ref"],
        ),
    ]
    for payload, markers, expected_fields in payloads:
        with pytest.raises(pilot.PilotValidationError) as exc_info:
            admin.provider_register(payload, idempotency_key="k1")
        error = exc_info.value
        envelope = pilot.error_envelope(error).model_dump()
        blob = " ".join(
            (
                str(error),
                repr(error),
                str(error.fields),
                str(envelope),
                json.dumps(envelope, ensure_ascii=False),
            )
        )
        for marker in markers:
            assert marker not in blob
        assert set(error.fields) <= set(pilot.ProviderRegisterRequest.model_fields) | {"body"}
        assert error.fields == expected_fields
        assert error.__context__ is None
        assert error.__cause__ is None
    assert admin._providers == {}
    assert admin._idempotency == {}


def test_pilot_accepts_long_idempotency_keys_without_length_cap():
    admin = pilot.PilotInferenceAdmin()
    long_key = "k" * 4096
    first = admin.provider_register(
        _provider_payload(), idempotency_key=long_key, request_id="r1", timestamp="T1"
    )
    replay = admin.provider_register(
        _provider_payload(), idempotency_key=long_key, request_id="r2", timestamp="T2"
    )
    assert replay.model_dump() == first.model_dump()
    assert first.data.provider_version == 1
    assert len(admin._providers["EXT"]) == 1
    assert not hasattr(pilot, "MAX_IDEMPOTENCY_KEY_LENGTH")


@pytest.mark.asyncio
async def test_pilot_same_key_concurrent_probe_executes_once():
    calls: list[pilot.ProbeCall] = []
    entered = threading.Event()
    release = threading.Event()

    def transport(call: pilot.ProbeCall) -> dict[str, Any]:
        calls.append(call)
        entered.set()
        release.wait(timeout=5)
        return {"verified": ["json", "stream"]}

    admin = pilot.PilotInferenceAdmin(transport=transport)
    admin.provider_register(_provider_payload(), idempotency_key="reg")
    admin.deployment_create("EXT", _deployment_payload(), idempotency_key="dep")
    payload = {"version": 1, "fixture": "synthetic-v1"}

    def probe(request_id: str, timestamp: str) -> pilot.DeploymentProbeResponse:
        return admin.deployment_probe(
            "Cloud1",
            payload,
            idempotency_key="shared-probe-key",
            request_id=request_id,
            timestamp=timestamp,
        )

    task1 = asyncio.create_task(asyncio.to_thread(probe, "r1", "T1"))
    try:
        while not entered.is_set():
            await asyncio.sleep(0.005)
        task2 = asyncio.create_task(asyncio.to_thread(probe, "r2", "T2"))
        await asyncio.sleep(0.05)
        release.set()
        results = await asyncio.gather(task1, task2)
    finally:
        release.set()
    first, second = results
    assert len(calls) == 1
    assert first.model_dump() == second.model_dump()
    assert first.data.probe_id == second.data.probe_id
    assert first.requestId == second.requestId
    assert first.requestId in {"r1", "r2"}


@pytest.mark.asyncio
async def test_pilot_same_key_concurrent_conflicting_probe_rejected():
    calls: list[pilot.ProbeCall] = []
    entered = threading.Event()
    release = threading.Event()

    def transport(call: pilot.ProbeCall) -> dict[str, Any]:
        calls.append(call)
        entered.set()
        release.wait(timeout=5)
        return {"verified": ["json"]}

    admin = pilot.PilotInferenceAdmin(transport=transport)
    admin.provider_register(_provider_payload(), idempotency_key="reg")
    admin.deployment_create("EXT", _deployment_payload(), idempotency_key="dep")

    def first_probe() -> pilot.DeploymentProbeResponse:
        return admin.deployment_probe(
            "Cloud1",
            {"version": 1, "fixture": "synthetic-v1"},
            idempotency_key="conflict-shared-key",
            request_id="r1",
            timestamp="T1",
        )

    def conflicting_probe() -> pilot.DeploymentProbeResponse:
        return admin.deployment_probe(
            "Cloud1",
            {"version": 2, "fixture": "synthetic-v1"},
            idempotency_key="conflict-shared-key",
            request_id="r2",
            timestamp="T2",
        )

    task1 = asyncio.create_task(asyncio.to_thread(first_probe))
    try:
        while not entered.is_set():
            await asyncio.sleep(0.005)
        task2 = asyncio.create_task(asyncio.to_thread(conflicting_probe))
        await asyncio.sleep(0.05)
        release.set()
        results = await asyncio.gather(task1, task2, return_exceptions=True)
    finally:
        release.set()
    assert len(calls) == 1
    success = [item for item in results if not isinstance(item, BaseException)]
    errors = [item for item in results if isinstance(item, BaseException)]
    assert len(success) == 1
    assert len(errors) == 1
    assert isinstance(errors[0], pilot.PilotIdempotencyConflictError)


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
        "socket",
        "threading",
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
