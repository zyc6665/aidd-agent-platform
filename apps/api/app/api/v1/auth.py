# apps/api/app/api/v1/auth.py
"""认证API

登录标识从 email 改为 **username**；认证源由 ``User.auth_source`` 决定：

* ``local``：``verify_password(password, user.password_hash)``；
* ``ldap``：调用 ``get_ldap_authenticator()`` 校验企业目录，成功后回填 ``ldap_dn`` /
  ``last_login_at``，绝不落本地口令。

公开注册已移除；邮箱验证码/自助重置等链路统一停用（HTTP 403 + 业务码 40002）。
"""

from __future__ import annotations

import asyncio

from fastapi import APIRouter, Depends, Request, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import func, select
from sqlalchemy.orm import joinedload

from app.database.session import get_db
from app.models.users import User, UserStatus
from app.auth.jwt_handler import JWTHandler
from app.auth.password import verify_password
from app.auth.dependencies import get_current_user
from app.auth.cookies import (
    OIDC_STATE_COOKIE_NAME,
    REFRESH_COOKIE_NAME,
    clear_auth_cookies,
    clear_oidc_state_cookie,
    generate_csrf_token,
    set_auth_cookies,
    set_oidc_state_cookie,
)
from app.auth.ldap_provider import LdapAuthenticator, get_ldap_authenticator
from app.auth.oidc_provider import (
    AUTH_SOURCE_OIDC,
    OidcError,
    build_oidc_authorize_url,
    consume_oidc_state,
    create_oidc_state,
    exchange_oidc_code_and_fetch_profile,
    get_oidc_http_client,
    missing_oidc_settings,
    oidc_enabled,
    oidc_public_config,
    oidc_state_matches,
    oidc_state_ttl_seconds,
    sync_oidc_user,
)
from app.schemas.users import UserLogin, UserResponse
from app.schemas.verification import PasswordResetRequest
from app.services import login_throttle
from app.services.refresh_token_store import (
    ROTATE_OK,
    ROTATE_RACE,
    ROTATE_REUSE,
    expires_at_from_payload,
    revoke_all_for_user,
    revoke_refresh_token,
    rotate_refresh_token,
    store_refresh_token,
)
from app.common.responses import error_response, success_response
from app.common.exceptions import AppException, BusinessException, UnauthorizedException
from app.common.request_meta import client_meta
from app.common.time import isoformat_utc, utcnow
from app.common.trace import get_trace_id
from app.logging.audit import AuditResult, get_audit_logger

router = APIRouter()
jwt_handler = JWTHandler()

#: 统一登录失败文案：不泄露用户是否存在/认证源/是否禁用。
_LOGIN_FAILED_MESSAGE = "用户名或密码错误"
_DISABLED_MESSAGE = "该功能已停用，请联系管理员"


class RefreshTokenRequest(BaseModel):
    """刷新请求体：字段可选，兼容 Cookie 模式下的空 body。"""

    refresh_token: str | None = None


class OidcCallbackRequest(BaseModel):
    """统一门户回调：前端把门户回跳带回的 code/state 以 JSON 提交（不放 query，避免进访问日志）。"""

    code: str | None = None
    state: str | None = None


def _client_meta(request: Request | None) -> tuple[str | None, str | None]:
    """从请求里取 (client_ip, user_agent)，审计事件用。"""
    return client_meta(request)


def _login_failed() -> BusinessException:
    """统一 401 错误（信封业务码 40101，HTTP 401）。"""
    return BusinessException(_LOGIN_FAILED_MESSAGE, http_status=401, code=40101)


@router.post("/login", response_model=dict)
async def login(
    login_data: UserLogin,
    request: Request,
    response: Response,
    db: AsyncSession = Depends(get_db),
    authenticator: LdapAuthenticator | None = Depends(get_ldap_authenticator),
):
    """用户登录（username + 口令）。"""
    client_ip, user_agent = _client_meta(request)
    audit = get_audit_logger()

    username = (login_data.username or "").strip()

    # 账户级锁定：username+IP 连续失败超阈值 -> 429；计数后端不可用 -> 503（fail-closed）。
    await login_throttle.ensure_not_locked(username, client_ip)

    # 大小写不敏感按 username 查用户
    result = await db.execute(
        select(User)
        .options(joinedload(User.statistics))
        .where(func.lower(User.username) == username.lower())
    )
    user = result.scalar_one_or_none()

    if not user:
        audit.log_login(
            user_id=None,
            email=None,
            username=username,
            result=AuditResult.FAILURE,
            client_ip=client_ip,
            user_agent=user_agent,
            reason="用户不存在",
        )
        await login_throttle.register_failure(username, client_ip)
        raise _login_failed()

    if user.status != UserStatus.ACTIVE.value:
        audit.log_login(
            user_id=str(user.id),
            email=user.email,
            username=user.username,
            result=AuditResult.FAILURE,
            client_ip=client_ip,
            user_agent=user_agent,
            reason="账户已被禁用",
        )
        await login_throttle.register_failure(username, client_ip)
        raise _login_failed()

    if user.auth_source == "ldap":
        if authenticator is None:
            audit.log_login(
                user_id=str(user.id),
                email=user.email,
                username=user.username,
                result=AuditResult.FAILURE,
                client_ip=client_ip,
                user_agent=user_agent,
                reason="LDAP 未启用",
            )
            await login_throttle.register_failure(username, client_ip)
            raise _login_failed()

        # ldap3 是同步阻塞库；直接调用会在目录服务慢时卡住整个事件循环。
        ldap_result = await asyncio.to_thread(
            authenticator.authenticate, username, login_data.password
        )
        if ldap_result is None:
            audit.log_login(
                user_id=str(user.id),
                email=user.email,
                username=user.username,
                result=AuditResult.FAILURE,
                client_ip=client_ip,
                user_agent=user_agent,
                reason="LDAP 校验失败",
            )
            await login_throttle.register_failure(username, client_ip)
            raise _login_failed()

        # 回填目录 DN 与最近登录时间；不写 password_hash。
        user.ldap_dn = ldap_result.dn
        user.last_login_at = utcnow()
        await db.commit()
    else:
        if not user.password_hash or not verify_password(
            login_data.password, user.password_hash
        ):
            audit.log_login(
                user_id=str(user.id),
                email=user.email,
                username=user.username,
                result=AuditResult.FAILURE,
                client_ip=client_ip,
                user_agent=user_agent,
                reason="密码错误",
            )
            await login_throttle.register_failure(username, client_ip)
            raise _login_failed()

        user.last_login_at = utcnow()
        await db.commit()

    access_token = jwt_handler.create_access_token(
        user_id=user.id,
        username=user.username,
        email=user.email,
        role=user.role,
    )
    refresh_token = jwt_handler.create_refresh_token(user_id=user.id)

    # 落库 refresh 的 jti：后续 refresh 走轮换 + 复用检测，logout 可吊销。
    refresh_payload = jwt_handler.decode_token(refresh_token) or {}
    await store_refresh_token(
        db,
        jti=str(refresh_payload.get("jti") or ""),
        user_id=str(user.id),
        expires_at=expires_at_from_payload(refresh_payload),
        user_agent=user_agent,
        ip_address=client_ip,
    )
    await db.commit()

    # 成功登录清零账户级失败计数。
    await login_throttle.reset(username, client_ip)

    audit.log_login(
        user_id=str(user.id),
        email=user.email,
        username=user.username,
        result=AuditResult.SUCCESS,
        client_ip=client_ip,
        user_agent=user_agent,
    )

    # 新契约：httpOnly Cookie + CSRF；body 里的 token 为兼容旧客户端保留（逐步弃用）。
    set_auth_cookies(
        response,
        access_token=access_token,
        refresh_token=refresh_token,
        csrf_token=generate_csrf_token(),
    )

    return success_response(
        data={
            "user": UserResponse.model_validate(user).model_dump(),
            "access_token": access_token,
            "refresh_token": refresh_token,
            "token_type": "bearer",
        },
        message="登录成功",
    )


@router.post("/reset-password", response_model=dict)
async def reset_password(data: PasswordResetRequest | None = None):
    """邮箱自助重置密码已停用（保留路由，首行拦截）。"""
    raise BusinessException(_DISABLED_MESSAGE, http_status=403, code=40002)


@router.post("/refresh", response_model=dict)
async def refresh_token(
    request: Request,
    response: Response,
    refresh_data: RefreshTokenRequest | None = None,
    db: AsyncSession = Depends(get_db),
):
    """刷新令牌。

    优先读取 ``cpumodel_refresh`` Cookie；无 Cookie 时回退到 JSON body 的
    ``refresh_token``（旧契约，供 CLI/测试）。响应 body 默认不含 token，仅当请求头
    ``X-Token-Transport: body`` 时返回，便于非浏览器客户端迁移。
    """
    client_ip, user_agent = _client_meta(request)
    token = request.cookies.get(REFRESH_COOKIE_NAME)
    if not token and refresh_data is not None:
        token = refresh_data.refresh_token

    if not token:
        raise UnauthorizedException("无效的刷新令牌")

    try:
        payload = jwt_handler.verify_token(token, token_type="refresh")
    except Exception:
        raise UnauthorizedException("无效的刷新令牌")

    user_id = payload.get("sub")
    old_jti = payload.get("jti")
    # 旧版未带 jti 的 refresh 无法做吊销/复用检测，按无效处理（强制重新登录）。
    if not user_id or not old_jti:
        raise UnauthorizedException("无效的刷新令牌")

    result = await db.execute(select(User).where(User.id == user_id))
    user = result.scalar_one_or_none()

    if not user or user.status != UserStatus.ACTIVE.value:
        raise UnauthorizedException("用户不存在或已被禁用")

    new_access_token = jwt_handler.create_access_token(
        user_id=user.id,
        username=user.username,
        email=user.email,
        role=user.role,
    )
    new_refresh_token = jwt_handler.create_refresh_token(user_id=user.id)
    new_payload = jwt_handler.decode_token(new_refresh_token) or {}

    rotate_result = await rotate_refresh_token(
        db,
        old_jti=str(old_jti),
        user_id=str(user.id),
        new_jti=str(new_payload.get("jti") or ""),
        new_expires_at=expires_at_from_payload(new_payload),
        user_agent=user_agent,
        ip_address=client_ip,
    )

    if rotate_result == ROTATE_REUSE:
        # 已吊销的 jti 再次使用 = 复用入侵：吊销该用户全部 refresh，强制重新登录。
        await revoke_all_for_user(db, str(user.id))
        await db.commit()
        raise UnauthorizedException("刷新令牌已被使用，请重新登录")
    if rotate_result == ROTATE_RACE:
        # 并发刷新竞态：两个标签页/客户端同时拿同一个旧令牌来换，落败方不应被
        # 当成复用入侵。返回普通 401，不吊销该用户其它会话；store 已记告警。
        # 必须同时清掉浏览器里的认证 Cookie：否则落败方保留旧 refresh，下一次
        # 自动刷新会命中 REUSE 预检查，把赢家刚轮换出的会话一起吊销。
        #
        # 这里直接返回 JSONResponse 而不是 ``raise UnauthorizedException``：
        # 全局异常处理器会新建响应，注入的 ``response`` 上设置的 Set-Cookie
        # 不会被带出去。
        loser = JSONResponse(
            status_code=401,
            content=error_response(message="无效的刷新令牌", code=401),
        )
        clear_auth_cookies(loser)
        return loser
    if rotate_result != ROTATE_OK:
        raise UnauthorizedException("无效的刷新令牌")

    await db.commit()

    set_auth_cookies(
        response,
        access_token=new_access_token,
        refresh_token=new_refresh_token,
        csrf_token=generate_csrf_token(),
    )

    data: dict[str, object] = {"token_type": "bearer"}
    if request.headers.get("X-Token-Transport") == "body":
        data["access_token"] = new_access_token
        data["refresh_token"] = new_refresh_token

    return success_response(data=data, message="令牌刷新成功")


@router.post("/logout", response_model=dict)
async def logout(
    request: Request,
    response: Response,
    current_user: User = Depends(get_current_user),
    refresh_data: RefreshTokenRequest | None = None,
    db: AsyncSession = Depends(get_db),
):
    """登出：吊销当前 refresh 的 jti，清理三个认证 Cookie，保留审计。

    Cookie 场景从 ``cpumodel_refresh`` 读取；Bearer/CLI 可把 refresh 放进请求体
    ``refresh_token``（与 /refresh 一致）。access token 不落库、无需吊销。
    """
    client_ip, user_agent = _client_meta(request)
    refresh_token = request.cookies.get(REFRESH_COOKIE_NAME)
    if not refresh_token and refresh_data is not None:
        refresh_token = refresh_data.refresh_token
    if refresh_token:
        payload = jwt_handler.decode_token(refresh_token) or {}
        jti = payload.get("jti")
        if jti and payload.get("type") == "refresh":
            await revoke_refresh_token(db, str(jti))
            await db.commit()
    get_audit_logger().log_logout(
        user_id=str(current_user.id),
        client_ip=client_ip,
        user_agent=user_agent,
    )
    clear_auth_cookies(response)
    return success_response(message="登出成功")


# ==================== 统一门户 OIDC SSO（附件1 §2.1 / D-03）====================
# 默认关闭：AUTH_OIDC_ENABLED=False 时 authorize/callback 返回 404，config 只回
# {"enabled": false}。本地 / LDAP 登录（/login）不经过这里，零回归。


def _ensure_oidc_available() -> None:
    if not oidc_enabled():
        raise BusinessException("统一门户登录未启用", http_status=404, code=40400)
    if missing_oidc_settings():
        # 只给通用文案，不回显具体缺哪项配置。
        raise BusinessException(
            "统一门户登录配置不完整，请联系管理员", http_status=503, code=50300
        )


@router.get("/oidc/config", response_model=dict)
async def oidc_config():
    """前端探测是否展示「统一门户登录」入口；绝不返回 client_secret。"""
    return success_response(data=oidc_public_config())


@router.get("/oidc/authorize", response_model=dict)
async def oidc_authorize(response: Response):
    """生成一次性 state 并返回门户授权地址，由前端整页跳转。

    同时下发 HttpOnly 短期 Cookie 绑定本次 state：回调必须由发起登录的同一浏览器
    提交，防止登录 CSRF（攻击者诱导受害者用攻击者的 code/state 完成登录）。
    """
    _ensure_oidc_available()
    try:
        state, nonce = await create_oidc_state()
    except OidcError:
        raise BusinessException(
            "统一门户登录暂不可用，请稍后重试", http_status=503, code=50300
        ) from None
    set_oidc_state_cookie(response, state, max_age=oidc_state_ttl_seconds())
    return success_response(
        data={"authorize_url": build_oidc_authorize_url(state, nonce), "state": state}
    )


def _oidc_callback_failure(exc: AppException) -> JSONResponse:
    """回调失败：返回与全局 ``app_exception_handler`` 同结构的错误信封（状态码不变），
    并在这条错误响应上删除 OIDC state Cookie——全局处理器不带 Cookie 头，失败后若不清除，
    残留的绑定 Cookie 会一直挂到 TTL 过期。"""
    failure = JSONResponse(
        status_code=getattr(exc, "http_status", None) or exc.code,
        content={
            "code": exc.code,
            "message": exc.message,
            "data": None,
            "detail": exc.detail,
            "requestId": get_trace_id(),
            "timestamp": isoformat_utc(utcnow()),
        },
    )
    clear_oidc_state_cookie(failure)
    return failure


@router.post("/oidc/callback", response_model=dict)
async def oidc_callback(
    payload: OidcCallbackRequest,
    request: Request,
    response: Response,
    db: AsyncSession = Depends(get_db),
    oidc_client=Depends(get_oidc_http_client),
):
    """门户回调：浏览器绑定校验 -> 消费一次性 state -> 换令牌（id_token 验签 + iss/aud/
    exp/nonce/sub 校验）-> 按 issuer+sub 同步用户 -> 签发与本地登录一致的会话。

    任一失败路径都返回统一错误信封并清除 OIDC state Cookie，状态码保持不变。"""
    try:
        return await _oidc_callback_impl(payload, request, response, db, oidc_client)
    except AppException as exc:
        return _oidc_callback_failure(exc)


async def _oidc_callback_impl(
    payload: OidcCallbackRequest,
    request: Request,
    response: Response,
    db: AsyncSession,
    oidc_client,
):
    _ensure_oidc_available()
    client_ip, user_agent = _client_meta(request)
    audit = get_audit_logger()

    def _audit_failure(reason: str, username: str | None = None) -> None:
        audit.log_login(
            user_id=None,
            email=None,
            username=username,
            result=AuditResult.FAILURE,
            client_ip=client_ip,
            user_agent=user_agent,
            reason=f"OIDC: {reason}",
            auth_source=AUTH_SOURCE_OIDC,
        )

    state = payload.state
    # 先做浏览器绑定（常量时间比对 Cookie 与 body 的 state），通过后才消费一次性 state。
    if not oidc_state_matches(request.cookies.get(OIDC_STATE_COOKIE_NAME), state):
        _audit_failure("state 与发起登录的浏览器不匹配")
        raise BusinessException(
            "登录状态已失效，请重新发起统一门户登录", http_status=400, code=40001
        )
    nonce = await consume_oidc_state(state)
    if nonce is None:
        _audit_failure("state 校验失败")
        raise BusinessException(
            "登录状态已失效，请重新发起统一门户登录", http_status=400, code=40001
        )
    # 绑定 Cookie 已完成使命，随本次响应清除。
    clear_oidc_state_cookie(response)

    profile = None
    try:
        profile = await exchange_oidc_code_and_fetch_profile(
            payload.code, client=oidc_client, expected_nonce=nonce
        )
        user = await sync_oidc_user(db, profile)
    except OidcError as exc:
        await db.rollback()
        _audit_failure(exc.reason, profile.username if profile else None)
        raise BusinessException("统一门户登录失败", http_status=401, code=40101) from None

    access_token = jwt_handler.create_access_token(
        user_id=user.id,
        username=user.username,
        email=user.email,
        role=user.role,
    )
    refresh_token = jwt_handler.create_refresh_token(user_id=user.id)
    refresh_payload = jwt_handler.decode_token(refresh_token) or {}
    await store_refresh_token(
        db,
        jti=str(refresh_payload.get("jti") or ""),
        user_id=str(user.id),
        expires_at=expires_at_from_payload(refresh_payload),
        user_agent=user_agent,
        ip_address=client_ip,
    )
    await db.commit()

    audit.log_login(
        user_id=str(user.id),
        email=user.email,
        username=user.username,
        result=AuditResult.SUCCESS,
        client_ip=client_ip,
        user_agent=user_agent,
        auth_source=AUTH_SOURCE_OIDC,
    )

    set_auth_cookies(
        response,
        access_token=access_token,
        refresh_token=refresh_token,
        csrf_token=generate_csrf_token(),
    )
    return success_response(
        data={
            "user": UserResponse.model_validate(user).model_dump(),
            "access_token": access_token,
            "refresh_token": refresh_token,
            "token_type": "bearer",
        },
        message="统一门户登录成功",
    )
