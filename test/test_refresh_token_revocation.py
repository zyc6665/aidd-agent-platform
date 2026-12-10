# test/test_refresh_token_revocation.py
"""Q-10：改密 / 管理员重置口令后，改密前签发的 refresh token 必须失效。

验收标准（Issue 清单 Q-10）：
1. 自助改密后，改密前签发的 refresh token 换 access token 返回 401；
2. 管理员重置口令后同上；
3. 正常登录 → 改密 → 重新登录后新会话可用（不误伤）。

access token 不落库，改密后 60 分钟内仍有效——这一半是 Q-10b（token_version），
不在本批范围。
"""

from __future__ import annotations

import sys
from datetime import timedelta
from pathlib import Path

import httpx
import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

PROJECT_ROOT = Path(__file__).resolve().parents[1]
BACKEND_ROOT = PROJECT_ROOT / "apps" / "api"
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

import app.models as _models  # noqa: F401,E402  注册全部表
from app.auth.jwt_handler import jwt_handler  # noqa: E402
from app.auth.password import hash_password  # noqa: E402
from app.common.time import utcnow  # noqa: E402
from app.database.base import Base  # noqa: E402
from app.database.session import get_db  # noqa: E402
from app.main import app  # noqa: E402
from app.models.refresh_tokens import RefreshToken  # noqa: E402
from app.models.users import User, UserRole, UserStatus  # noqa: E402
from app.services import refresh_token_store  # noqa: E402

MEMBER_USERNAME = "revoke-member"
ADMIN_USERNAME = "revoke-admin"
REFRESH_COOKIE = "cpumodel_refresh"
OLD_PASSWORD = "OldPassword-123"
NEW_PASSWORD = "NewPassword-456"
ADMIN_PASSWORD = "AdminPassword-789"


@pytest_asyncio.fixture
async def db_session() -> AsyncSession:
    engine = create_async_engine(
        "sqlite+aiosqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    session_factory = async_sessionmaker(
        engine, class_=AsyncSession, expire_on_commit=False, autoflush=False
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    async with session_factory() as session:
        yield session
    await engine.dispose()


def _make_user(username: str, email: str, password: str, role: str) -> User:
    return User(
        username=username,
        email=email,
        password_hash=hash_password(password),
        display_name=username,
        auth_source="local",
        role=role,
        status=UserStatus.ACTIVE.value,
    )


@pytest_asyncio.fixture
async def member(db_session: AsyncSession) -> User:
    user = _make_user(
        MEMBER_USERNAME, "revoke-member@example.com", OLD_PASSWORD, UserRole.USER.value
    )
    db_session.add(user)
    await db_session.commit()
    await db_session.refresh(user)
    return user


@pytest_asyncio.fixture
async def admin(db_session: AsyncSession) -> User:
    user = _make_user(
        ADMIN_USERNAME, "revoke-admin@example.com", ADMIN_PASSWORD, UserRole.ADMIN.value
    )
    db_session.add(user)
    await db_session.commit()
    await db_session.refresh(user)
    return user


@pytest_asyncio.fixture
async def api_client(db_session: AsyncSession, member: User, admin: User):
    """真实认证链路：只覆盖 get_db，登录/刷新/改密都走生产代码。"""

    async def override_get_db():
        yield db_session

    app.dependency_overrides[get_db] = override_get_db
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        yield client
    app.dependency_overrides.clear()


async def _login(
    client: httpx.AsyncClient, username: str, password: str
) -> dict:
    response = await client.post(
        "/api/v1/auth/login",
        json={"username": username, "password": password},
    )
    assert response.status_code == 200, response.text
    return response.json()["data"]


async def _refresh(client: httpx.AsyncClient, refresh_token: str) -> httpx.Response:
    """用 body 里的 refresh 换新；先清 Cookie，避免 Cookie 优先于 body。"""
    client.cookies.clear()
    return await client.post(
        "/api/v1/auth/refresh", json={"refresh_token": refresh_token}
    )


@pytest.mark.asyncio
async def test_change_password_revokes_previous_refresh_tokens(
    api_client: httpx.AsyncClient,
):
    """自助改密后旧 refresh 401；重新登录的新 refresh 正常可用。"""

    old_session = await _login(api_client, MEMBER_USERNAME, OLD_PASSWORD)
    api_client.cookies.clear()

    changed = await api_client.put(
        "/api/v1/users/me/password",
        headers={"Authorization": f"Bearer {old_session['access_token']}"},
        json={
            "old_password": OLD_PASSWORD,
            "new_password": NEW_PASSWORD,
        },
    )
    assert changed.status_code == 200, changed.text

    stale = await _refresh(api_client, old_session["refresh_token"])
    assert stale.status_code == 401, stale.text

    fresh_session = await _login(api_client, MEMBER_USERNAME, NEW_PASSWORD)
    alive = await _refresh(api_client, fresh_session["refresh_token"])
    assert alive.status_code == 200, alive.text


@pytest.mark.asyncio
async def test_admin_reset_password_revokes_target_refresh_tokens(
    api_client: httpx.AsyncClient, member: User
):
    """管理员重置口令后，目标用户被重置前的 refresh 401；新口令登录可用。"""

    member_session = await _login(api_client, MEMBER_USERNAME, OLD_PASSWORD)
    admin_session = await _login(api_client, ADMIN_USERNAME, ADMIN_PASSWORD)
    api_client.cookies.clear()

    reset = await api_client.post(
        f"/api/v1/users/admin/{member.id}/reset-password",
        headers={"Authorization": f"Bearer {admin_session['access_token']}"},
        json={"new_password": NEW_PASSWORD},
    )
    assert reset.status_code == 200, reset.text

    stale = await _refresh(api_client, member_session["refresh_token"])
    assert stale.status_code == 401, stale.text

    fresh_session = await _login(api_client, MEMBER_USERNAME, NEW_PASSWORD)
    alive = await _refresh(api_client, fresh_session["refresh_token"])
    assert alive.status_code == 200, alive.text


async def _refresh_with_body(
    client: httpx.AsyncClient, refresh_token: str
) -> httpx.Response:
    """要求响应体返回新令牌，便于继续用轮换后的 refresh 做后续请求。"""
    client.cookies.clear()
    return await client.post(
        "/api/v1/auth/refresh",
        json={"refresh_token": refresh_token},
        headers={"X-Token-Transport": "body"},
    )


@pytest.mark.asyncio
async def test_change_password_does_not_revoke_session_after_relogin(
    api_client: httpx.AsyncClient,
):
    """改密 → 重新登录 → 旧令牌重放：只 401，不能连带吊销新会话（Q-10b2）。

    若改密用「吊销」语义，旧令牌记录是 revoked_at 有值、replaced_by 为空，
    重放会被判 ROTATE_REUSE 并吊销该用户全部 refresh，把刚登录的 R2 一起杀掉。
    """
    old_session = await _login(api_client, MEMBER_USERNAME, OLD_PASSWORD)
    changed = await api_client.put(
        "/api/v1/users/me/password",
        headers={"Authorization": f"Bearer {old_session['access_token']}"},
        json={
            "old_password": OLD_PASSWORD,
            "new_password": NEW_PASSWORD,
        },
    )
    assert changed.status_code == 200, changed.text

    fresh_session = await _login(api_client, MEMBER_USERNAME, NEW_PASSWORD)

    stale = await _refresh(api_client, old_session["refresh_token"])
    assert stale.status_code == 401, stale.text

    # 核心验收：旧令牌重放不能触发全量吊销，重新登录的新会话必须仍可用。
    alive = await _refresh(api_client, fresh_session["refresh_token"])
    assert alive.status_code == 200, alive.text
    # 删除语义：普通无效 401，而不是「已被使用」的复用告警。
    assert "已被使用" not in stale.text


@pytest.mark.asyncio
async def test_admin_reset_does_not_revoke_session_after_relogin(
    api_client: httpx.AsyncClient, member: User
):
    """管理员重置 → 用户重新登录 → 旧令牌重放：只 401，新会话仍可用。"""
    member_session = await _login(api_client, MEMBER_USERNAME, OLD_PASSWORD)
    admin_session = await _login(api_client, ADMIN_USERNAME, ADMIN_PASSWORD)

    reset = await api_client.post(
        f"/api/v1/users/admin/{member.id}/reset-password",
        headers={"Authorization": f"Bearer {admin_session['access_token']}"},
        json={"new_password": NEW_PASSWORD},
    )
    assert reset.status_code == 200, reset.text

    fresh_session = await _login(api_client, MEMBER_USERNAME, NEW_PASSWORD)

    stale = await _refresh(api_client, member_session["refresh_token"])
    assert stale.status_code == 401, stale.text

    alive = await _refresh(api_client, fresh_session["refresh_token"])
    assert alive.status_code == 200, alive.text
    assert "已被使用" not in stale.text


@pytest.mark.asyncio
async def test_rotated_token_replay_still_revokes_all_sessions(
    api_client: httpx.AsyncClient,
):
    """真实轮换复用（replaced_by 指向新 jti）仍触发全量吊销，安全特性不被削弱。"""
    session = await _login(api_client, MEMBER_USERNAME, OLD_PASSWORD)

    rotated = await _refresh_with_body(api_client, session["refresh_token"])
    assert rotated.status_code == 200, rotated.text
    new_refresh = rotated.json()["data"]["refresh_token"]

    reuse = await _refresh_with_body(api_client, session["refresh_token"])
    assert reuse.status_code == 401
    assert "已被使用" in reuse.text

    # 复用响应已吊销该用户全部 refresh：轮换出来的新令牌也必须失效。
    revoked = await _refresh_with_body(api_client, new_refresh)
    assert revoked.status_code == 401


@pytest.mark.asyncio
async def test_logout_token_replay_does_not_revoke_other_sessions(
    api_client: httpx.AsyncClient,
):
    """登出 → 旧令牌重放：只 401，不能连带吊销其它设备仍在用的会话（Q-25）。

    登出走 ``revoke_refresh_token``，留下 revoked_at 有值、replaced_by 为空的
    记录。若复用判定只看 revoked_at，设备 A 登出后旧令牌被重放（浏览器后退、
    移动端重试、抓包者）会把设备 B、C 的会话一起踢下线。
    """
    session_a = await _login(api_client, MEMBER_USERNAME, OLD_PASSWORD)
    session_b = await _login(api_client, MEMBER_USERNAME, OLD_PASSWORD)
    api_client.cookies.clear()

    logout = await api_client.post(
        "/api/v1/auth/logout",
        headers={"Authorization": f"Bearer {session_a['access_token']}"},
        json={"refresh_token": session_a["refresh_token"]},
    )
    assert logout.status_code == 200, logout.text

    stale = await _refresh(api_client, session_a["refresh_token"])
    assert stale.status_code == 401, stale.text
    # replaced_by 为空的吊销记录只是陈旧令牌，不能判成复用告警。
    assert "已被使用" not in stale.text

    alive = await _refresh(api_client, session_b["refresh_token"])
    assert alive.status_code == 200, alive.text


def _stale_reader(monkeypatch, stale: RefreshToken, real_get):
    """让指定 jti 的首次读取返回「轮换前快照」，其余 jti 走真实读取。

    真实的并发竞态里，两个请求都在任一 UPDATE 落库前完成了读取；这里用一份
    revoked_at 为空的脱离对象复现同一时序，从而稳定命中 ``rowcount == 0`` 分支。
    """

    async def stale_read(db: AsyncSession, jti: str):
        if jti == stale.jti:
            return stale
        return await real_get(db, jti)

    monkeypatch.setattr(refresh_token_store, "get_refresh_token", stale_read)


@pytest.mark.asyncio
async def test_concurrent_refresh_race_does_not_revoke_other_sessions(
    api_client: httpx.AsyncClient, member: User, monkeypatch, caplog
):
    """两个并发 refresh 抢同一令牌：落败方 401，其它会话不被吊销（Q-26）。

    并发请求都会在读取阶段看到 revoked_at IS NULL，条件 UPDATE 只有一个成功。
    先让「赢家」正常轮换并提交，再让「输家」读到轮换前的快照，精确复现
    rowcount == 0：此时不能判成复用入侵，更不能吊销该用户全部会话。
    """
    session_a = await _login(api_client, MEMBER_USERNAME, OLD_PASSWORD)
    session_b = await _login(api_client, MEMBER_USERNAME, OLD_PASSWORD)
    api_client.cookies.clear()

    winner = await _refresh_with_body(api_client, session_a["refresh_token"])
    assert winner.status_code == 200, winner.text
    winner_refresh = winner.json()["data"]["refresh_token"]

    old_payload = jwt_handler.decode_token(session_a["refresh_token"]) or {}
    stale = RefreshToken(
        jti=str(old_payload["jti"]),
        user_id=str(member.id),
        expires_at=utcnow() + timedelta(days=1),
    )
    _stale_reader(monkeypatch, stale, refresh_token_store.get_refresh_token)

    with caplog.at_level("WARNING", logger="app.services.refresh_token_store"):
        loser = await _refresh_with_body(api_client, session_a["refresh_token"])

    assert loser.status_code == 401, loser.text
    # 竞态不是复用：不能出现「已被使用」的复用告警文案。
    assert "已被使用" not in loser.text
    # 竞态降级必须留痕，便于事后判断是否被利用。
    assert "rotation race" in caplog.text

    # 落败方的响应必须清掉认证 Cookie：否则浏览器保留旧 refresh，下一次自动
    # 刷新会命中 REUSE 预检查，把赢家刚轮换出的会话一起吊销（P2-1）。
    cleared = [
        header
        for header in loser.headers.get_list("set-cookie")
        if header.startswith(f"{REFRESH_COOKIE}=")
    ]
    assert cleared, "ROTATE_RACE 响应必须下发清除 refresh Cookie 的 Set-Cookie"
    assert "max-age=0" in cleared[0].lower(), cleared[0]
    assert not api_client.cookies.get(REFRESH_COOKIE), "浏览器不应继续持有旧 refresh"

    # 关键验收：设备 B 与赢家刚拿到的新令牌都必须仍然可用。
    alive_b = await _refresh_with_body(api_client, session_b["refresh_token"])
    assert alive_b.status_code == 200, alive_b.text
    alive_winner = await _refresh_with_body(api_client, winner_refresh)
    assert alive_winner.status_code == 200, alive_winner.text


@pytest.mark.asyncio
async def test_rotation_race_outside_grace_window_is_still_reuse(
    db_session: AsyncSession, member: User, monkeypatch
):
    """宽限窗口外的 rowcount==0 仍判复用，竞态识别不削弱安全语义。"""
    old_jti = "race-old-outside"
    await refresh_token_store.store_refresh_token(
        db_session,
        jti=old_jti,
        user_id=str(member.id),
        expires_at=utcnow() + timedelta(days=7),
    )
    await db_session.commit()

    winner = await refresh_token_store.rotate_refresh_token(
        db_session,
        old_jti=old_jti,
        user_id=str(member.id),
        new_jti="race-new-outside",
        new_expires_at=utcnow() + timedelta(days=7),
    )
    assert winner == refresh_token_store.ROTATE_OK
    await db_session.commit()

    record = await db_session.get(RefreshToken, old_jti)
    assert record is not None
    record.revoked_at = utcnow() - timedelta(seconds=60)
    await db_session.commit()

    stale = RefreshToken(
        jti=old_jti,
        user_id=str(member.id),
        expires_at=utcnow() + timedelta(days=7),
    )
    _stale_reader(monkeypatch, stale, refresh_token_store.get_refresh_token)

    result = await refresh_token_store.rotate_refresh_token(
        db_session,
        old_jti=old_jti,
        user_id=str(member.id),
        new_jti="race-loser-outside",
        new_expires_at=utcnow() + timedelta(days=7),
    )
    assert result == refresh_token_store.ROTATE_REUSE


@pytest.mark.asyncio
async def test_rotation_race_with_logout_style_revocation_is_invalid(
    db_session: AsyncSession, member: User, monkeypatch
):
    """并发撞上「只吊销未轮换」（登出/改密）时按普通无效处理，不触发全量吊销。"""
    old_jti = "race-old-logout"
    await refresh_token_store.store_refresh_token(
        db_session,
        jti=old_jti,
        user_id=str(member.id),
        expires_at=utcnow() + timedelta(days=7),
    )
    await db_session.commit()
    assert await refresh_token_store.revoke_refresh_token(db_session, old_jti) is True
    await db_session.commit()

    stale = RefreshToken(
        jti=old_jti,
        user_id=str(member.id),
        expires_at=utcnow() + timedelta(days=7),
    )
    _stale_reader(monkeypatch, stale, refresh_token_store.get_refresh_token)

    result = await refresh_token_store.rotate_refresh_token(
        db_session,
        old_jti=old_jti,
        user_id=str(member.id),
        new_jti="race-loser-logout",
        new_expires_at=utcnow() + timedelta(days=7),
    )
    assert result == refresh_token_store.ROTATE_INVALID
