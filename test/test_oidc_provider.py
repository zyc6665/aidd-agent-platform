"""统一门户 OIDC SSO 适配层测试（Issue #386，附件1 §2.1 / D-03）。

门户全部用 httpx.MockTransport 模拟，地址只用内网占位域名，不触网。
"""

from __future__ import annotations

import base64
import hashlib
import json
import re
import sys
import time
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
import pytest_asyncio
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from jose import jwk, jws
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

PROJECT_ROOT = Path(__file__).resolve().parents[1]
BACKEND_ROOT = PROJECT_ROOT / "apps" / "api"
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

import app.models as _models  # noqa: F401,E402  注册全部表
from app.auth import oidc_provider  # noqa: E402
from app.auth.cookies import OIDC_STATE_COOKIE_NAME, OIDC_STATE_COOKIE_PATH  # noqa: E402
from app.auth.jwt_handler import jwt_handler  # noqa: E402
from app.config import settings  # noqa: E402
from app.database.base import Base  # noqa: E402
from app.database.session import get_db  # noqa: E402
from app.main import app  # noqa: E402
from app.models.users import User, UserRole, UserStatus  # noqa: E402

PORTAL = "http://portal.internal.local"
CLIENT_SECRET_VALUE = "portal-client-secret-value"
AUTHORIZE = "/api/v1/auth/oidc/authorize"
CALLBACK = "/api/v1/auth/oidc/callback"
CLIENT_ID = "aidd-platform"
SIGNING_KID = "portal-key-1"


def _rsa_private_pem() -> str:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    return key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ).decode()


#: 本地生成的门户签名密钥（测试进程内存中，不落盘、不触网）。
SIGNING_KEY_PEM = _rsa_private_pem()
#: 不在 JWKS 中的「伪造者」密钥。
ROGUE_KEY_PEM = _rsa_private_pem()
JWKS = {
    "keys": [
        {
            **jwk.construct(SIGNING_KEY_PEM, "RS256").public_key().to_dict(),
            "kid": SIGNING_KID,
            "use": "sig",
        }
    ]
}
OIDC_SETTINGS = {
    "AUTH_OIDC_ENABLED": True,
    "AUTH_OIDC_AUTHORIZE_URL": f"{PORTAL}/oauth2/authorize",
    "AUTH_OIDC_TOKEN_URL": f"{PORTAL}/oauth2/token",
    "AUTH_OIDC_USERINFO_URL": f"{PORTAL}/oauth2/userinfo",
    "AUTH_OIDC_CLIENT_ID": "aidd-platform",
    "AUTH_OIDC_CLIENT_SECRET": CLIENT_SECRET_VALUE,
    "AUTH_OIDC_REDIRECT_URI": "http://127.0.0.1:5173/auth/oidc/callback",
    "AUTH_OIDC_ROLE_CLAIM": "roles",
    "AUTH_OIDC_ADMIN_ROLES": "admin,aidd_admin",
    "AUTH_OIDC_ORG_CLAIM": "department",
    "AUTH_OIDC_ISSUER": PORTAL,
    "AUTH_OIDC_JWKS_URL": "",
    "AUTH_OIDC_JWKS_JSON": json.dumps(JWKS),
    "COOKIE_SECURE": False,
    "COOKIE_SAMESITE": "lax",
}


class RecordingLogger:
    def __init__(self) -> None:
        self.messages: list[str] = []

    def _record(self, msg, *args, **kwargs):
        self.messages.append(msg % args if args else str(msg))

    warning = _record
    info = _record
    debug = _record
    error = _record
    exception = _record


def _b64(obj: dict) -> str:
    return base64.urlsafe_b64encode(json.dumps(obj).encode()).rstrip(b"=").decode()


def make_id_token(claims: dict) -> str:
    """构造 header.payload.sig 形式的**未签名** id_token（签名段为占位）。"""
    return f"{_b64({'alg': 'RS256', 'typ': 'JWT'})}.{_b64(claims)}.c2lnbmF0dXJl"


def sign_id_token(claims: dict, key_pem: str = SIGNING_KEY_PEM) -> str:
    """用本地 RSA 私钥签发 RS256 id_token。"""
    return jws.sign(claims, key_pem, headers={"kid": SIGNING_KID}, algorithm="RS256")


class FakePortal:
    """内存版统一门户：令牌端点 + userinfo 端点。"""

    def __init__(self) -> None:
        self.claims: dict = {
            "sub": "portal-001",
            "preferred_username": "zhangsan",
            "email": "zhangsan@portal.internal.local",
            "name": "张三",
            "roles": ["aidd_admin"],
            "department": "药物研发中心",
        }
        self.token_status = 200
        self.token_forms: list[dict] = []
        self.userinfo_auth: list[str] = []
        #: 非 None 时令牌端点原样返回该 id_token（畸形 / 伪造用例）；None 时默认签发合法令牌。
        self.id_token: Any = None
        #: True 时令牌端点不返回 id_token。
        self.omit_id_token = False
        #: 默认 id_token 的 claim 覆盖项；值为 None 表示删除该 claim。
        self.id_token_overrides: dict = {}
        self.issuer = PORTAL
        self.signing_key = SIGNING_KEY_PEM
        #: 最近一次 authorize 下发的 nonce（由 api_client 的响应钩子记录）。
        self.nonce: str | None = None
        self.jwks_status = 200
        self.jwks_requests = 0

    def default_id_token_claims(self) -> dict:
        now = int(time.time())
        claims = {
            "iss": self.issuer,
            "aud": CLIENT_ID,
            "sub": self.claims.get("sub"),
            "nonce": self.nonce,
            "iat": now,
            "exp": now + 300,
        }
        for key, value in self.id_token_overrides.items():
            if value is None:
                claims.pop(key, None)
            else:
                claims[key] = value
        return claims

    def handler(self, request: httpx.Request) -> httpx.Response:
        if request.url.path == "/oauth2/token":
            self.token_forms.append(parse_qs(request.content.decode()))
            if self.token_status != 200:
                return httpx.Response(self.token_status, json={"error": "server_error"})
            body = {"access_token": "portal-at", "token_type": "Bearer"}
            if not self.omit_id_token:
                body["id_token"] = (
                    self.id_token
                    if self.id_token is not None
                    else sign_id_token(self.default_id_token_claims(), self.signing_key)
                )
            return httpx.Response(200, json=body)
        if request.url.path == "/oauth2/jwks":
            self.jwks_requests += 1
            return httpx.Response(self.jwks_status, json=JWKS)
        if request.url.path == "/oauth2/userinfo":
            self.userinfo_auth.append(request.headers.get("Authorization", ""))
            return httpx.Response(200, json=self.claims)
        return httpx.Response(404)


@pytest.fixture
def oidc_on(monkeypatch):
    for key, value in OIDC_SETTINGS.items():
        monkeypatch.setattr(settings, key, value)


@pytest.fixture
def portal() -> FakePortal:
    return FakePortal()


@pytest_asyncio.fixture
async def db_session() -> AsyncSession:
    engine = create_async_engine(
        "sqlite+aiosqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    factory = async_sessionmaker(
        engine, class_=AsyncSession, expire_on_commit=False, autoflush=False
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    async with factory() as session:
        session.add(
            User(
                username="localuser",
                email="local@portal.internal.local",
                auth_source="local",
                role=UserRole.USER.value,
                status=UserStatus.ACTIVE.value,
            )
        )
        await session.commit()
        yield session
    await engine.dispose()


@pytest_asyncio.fixture
async def api_client(db_session: AsyncSession, portal: FakePortal):
    portal_client = httpx.AsyncClient(transport=httpx.MockTransport(portal.handler))

    async def override_get_db():
        yield db_session

    app.dependency_overrides[get_db] = override_get_db
    app.dependency_overrides[oidc_provider.get_oidc_http_client] = lambda: portal_client
    async def remember_nonce(response: httpx.Response) -> None:
        # 模拟门户：记住本次 authorize 下发的 nonce，令牌端点据此签发 id_token。
        if response.request.url.path == AUTHORIZE and response.status_code == 200:
            await response.aread()
            url = response.json()["data"]["authorize_url"]
            portal.nonce = parse_qs(urlsplit(url).query)["nonce"][0]

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(
        transport=transport,
        base_url="http://testserver",
        event_hooks={"response": [remember_nonce]},
    ) as client:
        yield client
    app.dependency_overrides.clear()
    await portal_client.aclose()


async def _authorize(client: httpx.AsyncClient) -> tuple[str, str, httpx.Response]:
    resp = await client.get(AUTHORIZE)
    assert resp.status_code == 200, resp.text
    data = resp.json()["data"]
    nonce = parse_qs(urlsplit(data["authorize_url"]).query)["nonce"][0]
    return data["state"], nonce, resp


async def _start_login(client: httpx.AsyncClient) -> str:
    state, _, _ = await _authorize(client)
    return state


async def _callback(
    client: httpx.AsyncClient,
    *,
    code: str | None,
    state: str | None,
    cookie: str | None = None,
) -> httpx.Response:
    """POST 回调；``cookie`` 非 None 时显式覆盖浏览器绑定 Cookie（模拟另一浏览器）。"""
    headers = {"Cookie": f"{OIDC_STATE_COOKIE_NAME}={cookie}"} if cookie is not None else None
    return await client.post(CALLBACK, json={"code": code, "state": state}, headers=headers)


def _set_cookie_for(resp: httpx.Response, name: str) -> str:
    for header in resp.headers.get_list("set-cookie"):
        if header.startswith(f"{name}="):
            return header
    raise AssertionError(f"响应未设置 Cookie {name}")


async def _oidc_user_count(db_session: AsyncSession) -> int:
    return (
        await db_session.execute(
            select(func.count()).select_from(User).where(User.auth_source == "oidc")
        )
    ).scalar_one()


# --------------------------------------------------------------------------- #
# 开关关闭：零回归
# --------------------------------------------------------------------------- #


def test_oidc_disabled_by_default():
    assert settings.AUTH_OIDC_ENABLED is False
    assert settings.AUTH_OIDC_ISSUER == ""
    assert settings.AUTH_OIDC_JWKS_URL == ""
    assert settings.AUTH_OIDC_JWKS_JSON == ""
    assert oidc_provider.oidc_public_config() == {"enabled": False}


@pytest.mark.asyncio
async def test_endpoints_return_404_when_disabled(api_client, portal):
    config = await api_client.get("/api/v1/auth/oidc/config")
    assert config.status_code == 200
    assert config.json()["data"] == {"enabled": False}

    authorize = await api_client.get(AUTHORIZE)
    assert authorize.status_code == 404
    assert OIDC_STATE_COOKIE_NAME not in authorize.headers.get("set-cookie", "")

    callback = await _callback(api_client, code="c", state="s", cookie="s")
    assert callback.status_code == 404
    assert portal.token_forms == []


# --------------------------------------------------------------------------- #
# config / authorize
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_config_never_leaks_secret(api_client, oidc_on):
    resp = await api_client.get("/api/v1/auth/oidc/config")
    assert resp.status_code == 200
    data = resp.json()["data"]
    assert data["enabled"] is True
    assert data["configured"] is True
    assert data["client_id"] == "aidd-platform"
    assert CLIENT_SECRET_VALUE not in resp.text
    assert "secret" not in resp.text.lower()


@pytest.mark.asyncio
async def test_authorize_url_and_state(api_client, oidc_on):
    resp = await api_client.get(AUTHORIZE)
    assert resp.status_code == 200, resp.text
    data = resp.json()["data"]
    parts = urlsplit(data["authorize_url"])
    assert f"{parts.scheme}://{parts.netloc}{parts.path}" == OIDC_SETTINGS["AUTH_OIDC_AUTHORIZE_URL"]
    query = parse_qs(parts.query)
    assert query["response_type"] == ["code"]
    assert query["client_id"] == ["aidd-platform"]
    assert query["redirect_uri"] == [OIDC_SETTINGS["AUTH_OIDC_REDIRECT_URI"]]
    assert query["state"] == [data["state"]]
    assert query["nonce"]
    assert CLIENT_SECRET_VALUE not in resp.text


@pytest.mark.asyncio
async def test_authorize_sets_browser_binding_cookie(api_client, oidc_on):
    state, _, resp = await _authorize(api_client)
    header = _set_cookie_for(resp, OIDC_STATE_COOKIE_NAME)
    assert header.startswith(f"{OIDC_STATE_COOKIE_NAME}={state}")
    lowered = header.lower()
    assert "httponly" in lowered
    assert "samesite=lax" in lowered
    assert f"path={OIDC_STATE_COOKIE_PATH}" in lowered
    assert "max-age=" in lowered
    assert "secure" not in lowered  # 开发环境 COOKIE_SECURE=False


@pytest.mark.asyncio
async def test_authorize_cookie_is_secure_when_configured(api_client, oidc_on, monkeypatch):
    monkeypatch.setattr(settings, "COOKIE_SECURE", True)
    _, _, resp = await _authorize(api_client)
    assert "secure" in _set_cookie_for(resp, OIDC_STATE_COOKIE_NAME).lower()


@pytest.mark.asyncio
async def test_authorize_returns_503_when_misconfigured(api_client, oidc_on, monkeypatch):
    monkeypatch.setattr(settings, "AUTH_OIDC_TOKEN_URL", "")
    resp = await api_client.get(AUTHORIZE)
    assert resp.status_code == 503
    assert "AUTH_OIDC_TOKEN_URL" not in resp.text


# --------------------------------------------------------------------------- #
# callback：浏览器绑定（防登录 CSRF）
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_callback_get_is_not_allowed(api_client, oidc_on):
    resp = await api_client.get(CALLBACK, params={"code": "c", "state": "s"})
    assert resp.status_code == 405


@pytest.mark.asyncio
async def test_callback_rejects_missing_state_cookie(api_client, oidc_on, portal, db_session):
    state = await _start_login(api_client)
    api_client.cookies.clear()
    resp = await _callback(api_client, code="good-code", state=state)
    assert resp.status_code == 400
    assert portal.token_forms == []
    assert await _oidc_user_count(db_session) == 0


@pytest.mark.asyncio
async def test_callback_rejects_cookie_body_state_mismatch(
    api_client, oidc_on, portal, db_session
):
    victim_state = await _start_login(api_client)
    # 攻击者自己发起的、在服务端有效的 state（登录 CSRF：诱导受害者浏览器提交）。
    attacker_state, _ = await oidc_provider.create_oidc_state()

    forged = await _callback(
        api_client, code="attacker-code", state=attacker_state, cookie=victim_state
    )
    assert forged.status_code == 400
    other_browser = await _callback(
        api_client, code="good-code", state=victim_state, cookie=attacker_state
    )
    assert other_browser.status_code == 400
    # 失败路径一律清除 state Cookie。
    for failed in (forged, other_browser):
        assert "max-age=0" in _set_cookie_for(failed, OIDC_STATE_COOKIE_NAME).lower()
    assert portal.token_forms == []
    assert await _oidc_user_count(db_session) == 0

    # 比对失败不消费服务端 state：携带原绑定 Cookie 的合法回调仍可成功。
    ok = await _callback(api_client, code="good-code", state=victim_state, cookie=victim_state)
    assert ok.status_code == 200, ok.text


@pytest.mark.asyncio
async def test_callback_rejects_invalid_and_replayed_state(api_client, oidc_on, portal):
    bad = await _callback(api_client, code="good-code", state="forged")
    assert bad.status_code == 400
    missing = await _callback(api_client, code="x", state=None, cookie="x")
    assert missing.status_code == 400
    # Cookie 与 body 一致但服务端不认识的 state 同样拒绝。
    unknown = await _callback(api_client, code="x", state="forged", cookie="forged")
    assert unknown.status_code == 400
    assert portal.token_forms == []

    state = await _start_login(api_client)
    first = await _callback(api_client, code="good-code", state=state)
    assert first.status_code == 200, first.text
    # 即使重放方同时伪造出匹配的 Cookie，一次性 state 已被消费。
    replay = await _callback(api_client, code="good-code", state=state, cookie=state)
    assert replay.status_code == 400
    assert len(portal.token_forms) == 1


# --------------------------------------------------------------------------- #
# callback：成功路径与账号映射
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_callback_creates_admin_user_and_issues_session(
    api_client, oidc_on, portal, db_session
):
    state = await _start_login(api_client)
    resp = await _callback(api_client, code="good-code", state=state)
    assert resp.status_code == 200, resp.text
    data = resp.json()["data"]
    assert data["user"]["username"] == "zhangsan"
    assert data["user"]["auth_source"] == "oidc"
    assert data["user"]["role"] == UserRole.ADMIN.value
    assert data["token_type"] == "bearer"

    claims = jwt_handler.verify_token(data["access_token"])
    assert claims["username"] == "zhangsan"
    assert claims["role"] == UserRole.ADMIN.value
    refresh = jwt_handler.verify_token(data["refresh_token"], token_type="refresh")
    assert refresh.get("jti")
    assert resp.cookies or resp.headers.get("set-cookie")

    # 绑定 Cookie 随成功响应清除。
    cleared = _set_cookie_for(resp, OIDC_STATE_COOKIE_NAME).lower()
    assert "max-age=0" in cleared
    assert f"path={OIDC_STATE_COOKIE_PATH}" in cleared

    # 服务端用 client_secret 换令牌，并用门户 access_token 拉 userinfo。
    form = portal.token_forms[-1]
    assert form["grant_type"] == ["authorization_code"]
    assert form["code"] == ["good-code"]
    assert form["client_secret"] == [CLIENT_SECRET_VALUE]
    assert portal.userinfo_auth[-1] == "Bearer portal-at"
    assert CLIENT_SECRET_VALUE not in resp.text

    user = (
        await db_session.execute(select(User).where(User.username == "zhangsan"))
    ).scalar_one()
    assert user.password_hash is None
    assert user.last_login_at is not None
    assert user.ldap_dn == oidc_provider.oidc_subject_key("portal-001", PORTAL)
    assert re.fullmatch(r"oidc:[0-9a-f]{16}:portal-001", user.ldap_dn)


@pytest.mark.asyncio
async def test_callback_role_mapping_follows_portal(api_client, oidc_on, portal):
    portal.claims["roles"] = ["viewer"]
    state = await _start_login(api_client)
    resp = await _callback(api_client, code="c1", state=state)
    assert resp.status_code == 200, resp.text
    assert resp.json()["data"]["user"]["role"] == UserRole.USER.value

    # 门户授予管理员角色后再次登录，平台角色随之更新（同一账号，不重复建号）。
    portal.claims["roles"] = ["ADMIN"]
    state = await _start_login(api_client)
    again = await _callback(api_client, code="c2", state=state)
    assert again.status_code == 200, again.text
    assert again.json()["data"]["user"]["role"] == UserRole.ADMIN.value
    assert again.json()["data"]["user"]["id"] == resp.json()["data"]["user"]["id"]


@pytest.mark.asyncio
async def test_different_subjects_never_share_an_account(
    api_client, oidc_on, portal, db_session
):
    first_state = await _start_login(api_client)
    first = await _callback(api_client, code="c1", state=first_state)
    assert first.status_code == 200, first.text
    first_user = first.json()["data"]["user"]

    # 另一门户身份（不同 sub）用同一个 preferred_username 登录：绝不能接管第一个账号。
    portal.claims.update(
        {"sub": "portal-002", "email": "other@portal.internal.local", "roles": ["viewer"]}
    )
    second_state = await _start_login(api_client)
    second = await _callback(api_client, code="c2", state=second_state)
    assert second.status_code == 200, second.text
    second_user = second.json()["data"]["user"]
    assert second_user["id"] != first_user["id"]
    expected = "zhangsan_" + hashlib.sha256(b"portal-002").hexdigest()[:8]
    assert second_user["username"] == expected
    assert second_user["role"] == UserRole.USER.value

    original = (
        await db_session.execute(select(User).where(User.username == "zhangsan"))
    ).scalar_one()
    assert original.ldap_dn == oidc_provider.oidc_subject_key("portal-001", PORTAL)
    assert original.role == UserRole.ADMIN.value
    assert original.email == "zhangsan@portal.internal.local"

    # 第一个身份再次登录仍回到自己的账号。
    portal.claims.update(
        {"sub": "portal-001", "email": "zhangsan@portal.internal.local", "roles": ["aidd_admin"]}
    )
    third_state = await _start_login(api_client)
    third = await _callback(api_client, code="c3", state=third_state)
    assert third.status_code == 200, third.text
    assert third.json()["data"]["user"]["id"] == first_user["id"]
    assert await _oidc_user_count(db_session) == 2


@pytest.mark.asyncio
async def test_unbound_oidc_account_is_not_taken_over(
    api_client, oidc_on, portal, db_session
):
    """未绑定 sub 的同名 OIDC 账号（历史数据）不得被任意 sub 接管。"""
    legacy = User(
        username="zhangsan",
        auth_source="oidc",
        role=UserRole.USER.value,
        status=UserStatus.ACTIVE.value,
    )
    db_session.add(legacy)
    await db_session.commit()

    state = await _start_login(api_client)
    resp = await _callback(api_client, code="c", state=state)
    assert resp.status_code == 200, resp.text
    user = resp.json()["data"]["user"]
    assert user["id"] != str(legacy.id)
    assert user["username"] != "zhangsan"
    await db_session.refresh(legacy)
    assert legacy.ldap_dn is None
    assert legacy.role == UserRole.USER.value


@pytest.mark.asyncio
async def test_callback_refuses_local_account_takeover(
    api_client, oidc_on, portal, db_session
):
    portal.claims["preferred_username"] = "LocalUser"
    state = await _start_login(api_client)
    resp = await _callback(api_client, code="c", state=state)
    assert resp.status_code == 401
    user = (
        await db_session.execute(
            select(User).where(func.lower(User.username) == "localuser")
        )
    ).scalar_one()
    assert user.auth_source == "local"
    assert user.role == UserRole.USER.value
    assert user.ldap_dn is None


@pytest.mark.asyncio
async def test_callback_refuses_disabled_oidc_user(api_client, oidc_on, portal, db_session):
    db_session.add(
        User(
            username="zhangsan",
            auth_source="oidc",
            ldap_dn=oidc_provider.oidc_subject_key("portal-001", PORTAL),
            role=UserRole.USER.value,
            status=UserStatus.DISABLED.value,
        )
    )
    await db_session.commit()
    state = await _start_login(api_client)
    resp = await _callback(api_client, code="c", state=state)
    assert resp.status_code == 401


@pytest.mark.asyncio
async def test_callback_token_endpoint_failure_is_sanitized(
    api_client, oidc_on, portal, db_session
):
    portal.token_status = 500
    state = await _start_login(api_client)
    resp = await _callback(api_client, code="c", state=state)
    assert resp.status_code == 401
    assert CLIENT_SECRET_VALUE not in resp.text
    assert PORTAL not in resp.text
    assert await _oidc_user_count(db_session) == 0


# --------------------------------------------------------------------------- #
# id_token：验签 + iss / aud / exp / nonce / sub 逐项校验
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_signed_id_token_with_matching_claims_succeeds(api_client, oidc_on, portal):
    state, nonce, _ = await _authorize(api_client)
    assert portal.nonce == nonce
    resp = await _callback(api_client, code="c", state=state)
    assert resp.status_code == 200, resp.text
    assert resp.json()["data"]["user"]["username"] == "zhangsan"


@pytest.mark.asyncio
async def test_single_element_audience_list_succeeds(api_client, oidc_on, portal):
    portal.id_token_overrides = {"aud": [CLIENT_ID], "azp": CLIENT_ID}
    state = await _start_login(api_client)
    resp = await _callback(api_client, code="c", state=state)
    assert resp.status_code == 200, resp.text


@pytest.mark.asyncio
async def test_multi_audience_with_untrusted_extra_audience_is_rejected(
    api_client, oidc_on, portal, db_session
):
    """aud 夹带未信任受众时，即使 azp 指向本应用也必须拒绝（令牌可能签发给别的 RP）。"""
    portal.id_token_overrides = {"aud": [CLIENT_ID, "other-client"], "azp": CLIENT_ID}
    state = await _start_login(api_client)
    resp = await _callback(api_client, code="c", state=state)
    assert resp.status_code == 401
    assert await _oidc_user_count(db_session) == 0


@pytest.mark.asyncio
async def test_missing_id_token_is_rejected(api_client, oidc_on, portal, db_session):
    portal.omit_id_token = True
    state = await _start_login(api_client)
    resp = await _callback(api_client, code="c", state=state)
    assert resp.status_code == 401
    assert portal.userinfo_auth == []
    assert await _oidc_user_count(db_session) == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "overrides",
    [
        {"nonce": "replayed-nonce"},
        {"nonce": None},
        {"sub": "portal-999"},
        {"sub": None},
        {"iss": "http://rogue.internal.local"},
        {"iss": None},
        {"aud": "other-client"},
        {"aud": ["other-client", "another-client"]},
        {"aud": None},
        {"aud": [CLIENT_ID, "untrusted-client"]},
        {"aud": CLIENT_ID, "azp": "other-client"},
        {"exp": "__past__"},
        {"exp": None},
        {"exp": "not-a-number"},
    ],
    ids=[
        "nonce-mismatch",
        "nonce-missing",
        "sub-mismatch",
        "sub-missing",
        "iss-mismatch",
        "iss-missing",
        "aud-mismatch",
        "aud-list-without-client",
        "aud-missing",
        "aud-list-with-untrusted-extra",
        "azp-mismatch",
        "exp-expired",
        "exp-missing",
        "exp-not-number",
    ],
)
async def test_id_token_claim_mismatch_is_rejected(
    api_client, oidc_on, portal, db_session, overrides
):
    if overrides.get("exp") == "__past__":
        overrides = {**overrides, "exp": int(time.time()) - 60}
    portal.id_token_overrides = overrides
    state = await _start_login(api_client)
    resp = await _callback(api_client, code="c", state=state)
    assert resp.status_code == 401
    assert await _oidc_user_count(db_session) == 0


@pytest.mark.asyncio
async def test_id_token_explicit_null_azp_is_rejected(
    api_client, oidc_on, portal, db_session
):
    """显式 JSON null 的 azp（{"azp": null}）不能被当作缺省字段放行。"""
    state = await _start_login(api_client)
    claims = {**portal.default_id_token_claims(), "azp": None}
    portal.id_token = sign_id_token(claims)
    resp = await _callback(api_client, code="c", state=state)
    assert resp.status_code == 401
    assert await _oidc_user_count(db_session) == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "forgery", ["rogue-key", "hs256-confusion", "alg-none", "tampered-payload"]
)
async def test_id_token_bad_signature_is_rejected(
    api_client, oidc_on, portal, db_session, forgery
):
    state = await _start_login(api_client)
    claims = portal.default_id_token_claims()
    if forgery == "rogue-key":
        token = sign_id_token(claims, ROGUE_KEY_PEM)
    elif forgery == "hs256-confusion":
        token = jws.sign(claims, "shared-secret", algorithm="HS256")
    elif forgery == "alg-none":
        token = f"{_b64({'alg': 'none', 'typ': 'JWT'})}.{_b64(claims)}."
    else:
        header, _, signature = sign_id_token(claims).split(".")
        token = f"{header}.{_b64({**claims, 'iat': claims['iat'] + 1})}.{signature}"
    portal.id_token = token
    resp = await _callback(api_client, code="c", state=state)
    assert resp.status_code == 401
    assert await _oidc_user_count(db_session) == 0


def test_verify_id_token_signature_reasons():
    claims = {"sub": "s-1"}
    oidc_provider.verify_id_token_signature(sign_id_token(claims), JWKS)
    with pytest.raises(oidc_provider.OidcError) as rogue:
        oidc_provider.verify_id_token_signature(sign_id_token(claims, ROGUE_KEY_PEM), JWKS)
    assert "签名校验失败" in rogue.value.reason
    with pytest.raises(oidc_provider.OidcError) as hmac:
        oidc_provider.verify_id_token_signature(
            jws.sign(claims, "shared-secret", algorithm="HS256"), JWKS
        )
    assert "不受支持" in hmac.value.reason


@pytest.mark.asyncio
async def test_dev_without_jwks_validates_claims_only_and_warns(
    api_client, oidc_on, portal, monkeypatch
):
    assert settings.ENVIRONMENT != "production"
    log = RecordingLogger()
    monkeypatch.setattr(oidc_provider, "logger", log)
    monkeypatch.setattr(settings, "AUTH_OIDC_JWKS_JSON", "")

    # 占位签名但 claims 合法：非生产环境放行，并打明确告警。
    state = await _start_login(api_client)
    portal.id_token = make_id_token(portal.default_id_token_claims())
    resp = await _callback(api_client, code="c1", state=state)
    assert resp.status_code == 200, resp.text
    assert any("未验签" in message for message in log.messages)

    # claims 校验仍然生效。
    state = await _start_login(api_client)
    portal.id_token = make_id_token(
        {**portal.default_id_token_claims(), "exp": int(time.time()) - 60}
    )
    expired = await _callback(api_client, code="c2", state=state)
    assert expired.status_code == 401


@pytest.mark.asyncio
async def test_production_without_jwks_refuses_unverified_id_token(
    oidc_on, portal, monkeypatch
):
    monkeypatch.setattr(settings, "ENVIRONMENT", "production")
    monkeypatch.setattr(settings, "AUTH_OIDC_JWKS_JSON", "")
    portal.nonce = "n-1"
    async with httpx.AsyncClient(transport=httpx.MockTransport(portal.handler)) as client:
        with pytest.raises(oidc_provider.OidcError) as excinfo:
            await oidc_provider.exchange_oidc_code_and_fetch_profile(
                "c", client=client, expected_nonce="n-1"
            )
    assert "验签公钥" in excinfo.value.reason
    assert portal.userinfo_auth == []


@pytest.mark.asyncio
async def test_jwks_url_is_fetched_from_intranet_portal(
    api_client, oidc_on, portal, monkeypatch
):
    monkeypatch.setattr(settings, "AUTH_OIDC_JWKS_JSON", "")
    monkeypatch.setattr(settings, "AUTH_OIDC_JWKS_URL", f"{PORTAL}/oauth2/jwks")
    state = await _start_login(api_client)
    ok = await _callback(api_client, code="c1", state=state)
    assert ok.status_code == 200, ok.text
    assert portal.jwks_requests == 1

    portal.signing_key = ROGUE_KEY_PEM
    state = await _start_login(api_client)
    forged = await _callback(api_client, code="c2", state=state)
    assert forged.status_code == 401

    portal.signing_key = SIGNING_KEY_PEM
    portal.jwks_status = 503
    state = await _start_login(api_client)
    unavailable = await _callback(api_client, code="c3", state=state)
    assert unavailable.status_code == 401


# --------------------------------------------------------------------------- #
# 外部键：issuer 命名空间
# --------------------------------------------------------------------------- #


def test_oidc_subject_key_is_namespaced_by_issuer(oidc_on):
    key = oidc_provider.oidc_subject_key("portal-001", PORTAL)
    digest = hashlib.sha256(PORTAL.encode("utf-8")).hexdigest()[:16]
    assert key == f"oidc:{digest}:portal-001"
    assert oidc_provider.oidc_subject_key("portal-001") == key
    assert key != oidc_provider.oidc_subject_key("portal-001", "http://portal-b.internal.local")


@pytest.mark.asyncio
async def test_same_subject_from_another_issuer_never_shares_an_account(
    api_client, oidc_on, portal, db_session, monkeypatch
):
    first_state = await _start_login(api_client)
    first = await _callback(api_client, code="c1", state=first_state)
    assert first.status_code == 200, first.text
    first_user = first.json()["data"]["user"]

    # 另一个门户签发者下的同一 sub：绝不能落到第一个账号上。
    other_issuer = "http://portal-b.internal.local"
    monkeypatch.setattr(settings, "AUTH_OIDC_ISSUER", other_issuer)
    portal.issuer = other_issuer
    second_state = await _start_login(api_client)
    second = await _callback(api_client, code="c2", state=second_state)
    assert second.status_code == 200, second.text
    second_user = second.json()["data"]["user"]
    assert second_user["id"] != first_user["id"]
    assert second_user["username"] == "zhangsan_" + hashlib.sha256(b"portal-001").hexdigest()[:8]

    stored = set(
        (
            await db_session.execute(
                select(User.ldap_dn).where(User.auth_source == "oidc")
            )
        ).scalars()
    )
    assert stored == {
        oidc_provider.oidc_subject_key("portal-001", PORTAL),
        oidc_provider.oidc_subject_key("portal-001", other_issuer),
    }

    # 切回原签发者，仍回到原账号。
    monkeypatch.setattr(settings, "AUTH_OIDC_ISSUER", PORTAL)
    portal.issuer = PORTAL
    third_state = await _start_login(api_client)
    third = await _callback(api_client, code="c3", state=third_state)
    assert third.status_code == 200, third.text
    assert third.json()["data"]["user"]["id"] == first_user["id"]
    assert await _oidc_user_count(db_session) == 2


# --------------------------------------------------------------------------- #
# callback 失败路径：清除 state Cookie，状态码不变
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "scenario, status, code",
    [
        ("cookie-mismatch", 400, 40001),
        ("unknown-state", 400, 40001),
        ("misconfigured", 503, 50300),
        ("token-endpoint-error", 401, 40101),
        ("missing-id-token", 401, 40101),
        ("bad-signature", 401, 40101),
        ("expired-id-token", 401, 40101),
    ],
)
async def test_callback_failures_clear_state_cookie(
    api_client, oidc_on, portal, monkeypatch, scenario, status, code
):
    state = await _start_login(api_client)
    cookie = None
    if scenario == "cookie-mismatch":
        cookie = "other-browser-state"
    elif scenario == "unknown-state":
        state = cookie = "forged-state"
    elif scenario == "misconfigured":
        monkeypatch.setattr(settings, "AUTH_OIDC_TOKEN_URL", "")
    elif scenario == "token-endpoint-error":
        portal.token_status = 500
    elif scenario == "missing-id-token":
        portal.omit_id_token = True
    elif scenario == "bad-signature":
        portal.signing_key = ROGUE_KEY_PEM
    else:
        portal.id_token_overrides = {"exp": int(time.time()) - 60}

    resp = await _callback(api_client, code="c", state=state, cookie=cookie)
    assert resp.status_code == status, resp.text
    body = resp.json()
    assert body["code"] == code
    assert body["data"] is None
    assert body["message"]
    assert {"requestId", "timestamp"} <= body.keys()
    cleared = _set_cookie_for(resp, OIDC_STATE_COOKIE_NAME).lower()
    assert "max-age=0" in cleared
    assert f"path={OIDC_STATE_COOKIE_PATH}" in cleared
    assert CLIENT_SECRET_VALUE not in resp.text


@pytest.mark.asyncio
@pytest.mark.parametrize("raw", ["not-a-jwt", "a.b", "a.!!!.c", 12345, ""])
async def test_malformed_id_token_is_rejected(api_client, oidc_on, portal, db_session, raw):
    state = await _start_login(api_client)
    portal.id_token = raw
    resp = await _callback(api_client, code="c", state=state)
    assert resp.status_code == 401
    assert await _oidc_user_count(db_session) == 0


# --------------------------------------------------------------------------- #
# 纯函数 / 日志脱敏
# --------------------------------------------------------------------------- #


def test_oidc_state_matches_is_strict():
    assert oidc_provider.oidc_state_matches("abc", "abc") is True
    assert oidc_provider.oidc_state_matches("abc", "abd") is False
    assert oidc_provider.oidc_state_matches(None, "abc") is False
    assert oidc_provider.oidc_state_matches("abc", None) is False
    assert oidc_provider.oidc_state_matches("", "") is False
    long_state = "x" * 300
    assert oidc_provider.oidc_state_matches(long_state, long_state) is False


def test_profile_from_claims_nested_role_claim(monkeypatch, oidc_on):
    monkeypatch.setattr(settings, "AUTH_OIDC_ROLE_CLAIM", "realm_access.roles")
    profile = oidc_provider.profile_from_claims(
        {
            "sub": "s-1",
            "email": "li.si@portal.internal.local",
            "realm_access": {"roles": ["user", "aidd_admin"]},
            "department": ["化学部"],
        }
    )
    assert profile.username == "li.si"
    assert profile.is_admin is True
    assert profile.organization == "化学部"


def test_profile_from_claims_requires_sub(oidc_on):
    with pytest.raises(oidc_provider.OidcError):
        oidc_provider.profile_from_claims({"preferred_username": "x"})
    with pytest.raises(oidc_provider.OidcError):
        oidc_provider.profile_from_claims({"sub": "s" * 600, "preferred_username": "x"})


@pytest.mark.asyncio
async def test_exchange_network_error_raises_oidc_error(oidc_on, monkeypatch):
    log = RecordingLogger()
    monkeypatch.setattr(oidc_provider, "logger", log)

    def boom(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(boom)) as client:
        with pytest.raises(oidc_provider.OidcError) as excinfo:
            await oidc_provider.exchange_oidc_code_and_fetch_profile("c", client=client)
    assert CLIENT_SECRET_VALUE not in excinfo.value.reason
    joined = "\n".join(log.messages)
    assert "ConnectError" in joined
    assert CLIENT_SECRET_VALUE not in joined


@pytest.mark.asyncio
async def test_oidc_failure_logs_are_redacted(oidc_on, portal, monkeypatch):
    log = RecordingLogger()
    monkeypatch.setattr(oidc_provider, "logger", log)
    monkeypatch.setattr(
        settings,
        "AUTH_OIDC_TOKEN_URL",
        "http://svc:pw-SHOULD-NOT-LOG@portal.internal.local/oauth2/token?sig=sig-SHOULD-NOT-LOG",
    )
    portal.token_status = 500
    async with httpx.AsyncClient(transport=httpx.MockTransport(portal.handler)) as client:
        with pytest.raises(oidc_provider.OidcError):
            await oidc_provider.exchange_oidc_code_and_fetch_profile(
                "code-SHOULD-NOT-LOG", client=client, expected_nonce="n"
            )
    joined = "\n".join(log.messages)
    assert "http://portal.internal.local/oauth2/token" in joined
    assert "HTTP 500" in joined
    assert "SHOULD-NOT-LOG" not in joined
    assert "svc" not in joined
    assert CLIENT_SECRET_VALUE not in joined
    assert "portal-at" not in joined


# --------------------------------------------------------------------------- #
# 框架级 422 / 意外 500：回调错误响应同样清除 state Cookie
# --------------------------------------------------------------------------- #


@pytest_asyncio.fixture
async def lenient_client(db_session: AsyncSession):
    """不把应用异常重新抛给测试的客户端，用来观察 ServerErrorMiddleware 产出的 500 响应。"""

    async def override_get_db():
        yield db_session

    app.dependency_overrides[get_db] = override_get_db
    app.dependency_overrides[oidc_provider.get_oidc_http_client] = lambda: None
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        yield client
    app.dependency_overrides.clear()


def _assert_state_cookie_cleared(resp: httpx.Response) -> None:
    header = _set_cookie_for(resp, OIDC_STATE_COOKIE_NAME).lower()
    assert "max-age=0" in header
    assert "path=/api/v1/auth/oidc" in header


@pytest.mark.asyncio
async def test_callback_validation_error_clears_state_cookie(lenient_client):
    resp = await lenient_client.post(
        CALLBACK,
        json={"code": "c", "state": ["not", "a", "string"]},
        headers={"Cookie": f"{OIDC_STATE_COOKIE_NAME}=bound-state"},
    )
    assert resp.status_code == 422, resp.text
    assert resp.json()["code"] == 422
    _assert_state_cookie_cleared(resp)


@pytest.mark.asyncio
async def test_callback_unexpected_error_clears_state_cookie(lenient_client, monkeypatch):
    from app.api.v1 import auth as auth_api

    async def boom(*args, **kwargs):
        raise RuntimeError("unexpected callback failure")

    monkeypatch.setattr(auth_api, "_oidc_callback_impl", boom)
    resp = await lenient_client.post(
        CALLBACK,
        json={"code": "c", "state": "s"},
        headers={"Cookie": f"{OIDC_STATE_COOKIE_NAME}=bound-state"},
    )
    assert resp.status_code == 500, resp.text
    assert resp.json()["code"] == 500
    _assert_state_cookie_cleared(resp)


@pytest.mark.asyncio
async def test_callback_validation_error_without_state_cookie_sets_no_cookie(lenient_client):
    resp = await lenient_client.post(CALLBACK, json={"code": "c", "state": ["x"]})
    assert resp.status_code == 422, resp.text
    assert not any(
        header.startswith(f"{OIDC_STATE_COOKIE_NAME}=")
        for header in resp.headers.get_list("set-cookie")
    )


def test_error_cookie_cleanup_is_scoped_to_callback_path():
    from types import SimpleNamespace

    from starlette.responses import Response

    from app.main import _clear_oidc_state_on_callback_error

    cookies = {OIDC_STATE_COOKIE_NAME: "bound-state"}
    other = Response()
    _clear_oidc_state_on_callback_error(
        SimpleNamespace(url=SimpleNamespace(path="/api/v1/auth/login"), cookies=cookies), other
    )
    assert "set-cookie" not in other.headers
    callback = Response()
    _clear_oidc_state_on_callback_error(
        SimpleNamespace(url=SimpleNamespace(path=CALLBACK), cookies=cookies), callback
    )
    assert callback.headers["set-cookie"].startswith(f"{OIDC_STATE_COOKIE_NAME}=")
