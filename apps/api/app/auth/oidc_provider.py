# apps/api/app/auth/oidc_provider.py
"""统一门户 OIDC SSO 适配层（附件1 §2.1 / D-03）。

授权码流程：

1. ``create_oidc_state`` 生成一次性 state（防 CSRF）与 nonce，写入缓存并设 TTL；
2. ``build_oidc_authorize_url`` 拼接门户授权地址，浏览器跳转到统一门户；
3. 回调时 ``consume_oidc_state`` 校验并删除 state（一次性，防重放）；
4. ``exchange_oidc_code_and_fetch_profile`` 服务端用 code 换 token、拉取 userinfo；
   token 响应必须带 ``id_token``：用 JWKS（``AUTH_OIDC_JWKS_URL`` 内网地址或
   ``AUTH_OIDC_JWKS_JSON`` 离线预置）验签，并逐项校验 iss / aud / exp / nonce / sub
   （见 :func:`validate_id_token_claims`）。仅非生产环境允许不配 JWKS，此时只校验
   claims 并打告警日志；
5. ``sync_oidc_user`` 按「issuer + sub」映射/创建平台用户（``auth_source=oidc``）：
   以 ``oidc:{sha256(issuer)[:16]}:{sub}`` 持久化在 ``User.ldap_dn``（已有部分唯一
   索引，无需迁移），不同签发者或不同 sub 绝不合并到同一账号；role claim 命中管理员
   角色集合时映射为平台 admin，department 作为组织信息。

回调须由发起登录的同一浏览器提交：authorize 下发 HttpOnly state Cookie，callback
常量时间比对 Cookie 与 body 中的 state（见 :func:`oidc_state_matches`）。

默认关闭（``AUTH_OIDC_ENABLED=False``）。client_secret 只在服务端换令牌时使用，
不出现在任何接口响应与日志中；所有错误原因均为脱敏文案。
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import math
import re
import secrets
import time
from dataclasses import dataclass
from typing import Any, Optional
from urllib.parse import urlencode

import httpx
from jose import jws
from jose.exceptions import JOSEError
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import joinedload

from app.cache import get_cache
from app.common.redact import quiet_http_client_loggers, redact_url
from app.common.time import utcnow
from app.config import settings
from app.models.users import User, UserRole, UserStatus

logger = logging.getLogger(__name__)
# 真实生效点：API（uvicorn）与 Celery worker 都不经 setup_logging，模块加载即把
# httpx/httpcore 压到 WARNING，避免授权码、令牌随完整请求 URL 进日志。
quiet_http_client_loggers()

#: ``User.auth_source`` 取值（列为 String(16)，无需迁移）。
AUTH_SOURCE_OIDC = "oidc"

_STATE_KEY_PREFIX = "auth:oidc:state:"
_MAX_STATE_LENGTH = 256
_MAX_CODE_LENGTH = 4096
_MAX_ID_TOKEN_LENGTH = 16384
#: 门户 sub 持久化到 ``User.ldap_dn``（String(512)）的前缀，与 LDAP DN（attr=value 语法）天然区分。
OIDC_SUBJECT_PREFIX = "oidc:"
#: ldap_dn 为 String(512)：扣除 ``oidc:`` + 16 位 issuer 指纹 + ``:``（共 22 字符）后留余量。
_MAX_SUBJECT_LENGTH = 480
_USERNAME_INVALID_CHARS = re.compile(r"[^A-Za-z0-9._-]")
_REQUIRED_SETTINGS = (
    "AUTH_OIDC_AUTHORIZE_URL",
    "AUTH_OIDC_TOKEN_URL",
    "AUTH_OIDC_USERINFO_URL",
    "AUTH_OIDC_CLIENT_ID",
    "AUTH_OIDC_CLIENT_SECRET",
    "AUTH_OIDC_REDIRECT_URI",
    "AUTH_OIDC_ISSUER",
)
#: id_token 只接受非对称签名算法：杜绝 ``none`` 与「拿公钥当 HMAC 密钥」的算法混淆攻击。
_ID_TOKEN_ALGORITHMS = ("RS256", "RS384", "RS512", "ES256", "ES384", "ES512")
_MAX_JWKS_BYTES = 256 * 1024


class OidcError(Exception):
    """OIDC 流程失败；``reason`` 为可写入审计的脱敏原因，不含令牌/密钥。"""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True)
class OidcUserProfile:
    """从门户 userinfo 归一化得到的用户画像。"""

    subject: str
    username: str
    email: Optional[str] = None
    display_name: Optional[str] = None
    roles: tuple[str, ...] = ()
    organization: Optional[str] = None
    is_admin: bool = False


# ---------------------------------------------------------------------------
# 配置
# ---------------------------------------------------------------------------

def oidc_enabled() -> bool:
    return bool(settings.AUTH_OIDC_ENABLED)


def missing_oidc_settings() -> list[str]:
    """返回缺失的必填配置名（只返回名字，不返回值）。"""
    return [
        name
        for name in _REQUIRED_SETTINGS
        if not str(getattr(settings, name, "") or "").strip()
    ]


def oidc_public_config() -> dict[str, Any]:
    """前端可见的 OIDC 配置：只含公开字段，绝不包含 client_secret。"""
    if not oidc_enabled():
        return {"enabled": False}
    return {
        "enabled": True,
        "configured": not missing_oidc_settings(),
        "client_id": settings.AUTH_OIDC_CLIENT_ID,
        "redirect_uri": settings.AUTH_OIDC_REDIRECT_URI,
        "scopes": settings.AUTH_OIDC_SCOPES,
    }


def _admin_roles() -> set[str]:
    return {
        role.strip().lower()
        for role in (settings.AUTH_OIDC_ADMIN_ROLES or "").split(",")
        if role.strip()
    }


# ---------------------------------------------------------------------------
# state / 授权地址
# ---------------------------------------------------------------------------

def oidc_state_ttl_seconds() -> int:
    """state（缓存）与浏览器绑定 Cookie 的共同有效期。"""
    return max(60, int(settings.AUTH_OIDC_STATE_TTL_SECONDS))


async def create_oidc_state() -> tuple[str, str]:
    """生成一次性 state 与 nonce，并以 TTL 写入缓存。"""
    state = secrets.token_urlsafe(32)
    nonce = secrets.token_urlsafe(16)
    ttl = oidc_state_ttl_seconds()
    stored = await get_cache().set(_STATE_KEY_PREFIX + state, nonce, nx=True, ex=ttl)
    if not stored:
        raise OidcError("state 写入缓存失败")
    return state, nonce


async def consume_oidc_state(state: Optional[str]) -> Optional[str]:
    """校验并删除 state；合法返回对应 nonce，否则返回 None（含重放）。"""
    if not state or len(state) > _MAX_STATE_LENGTH:
        return None
    cache = get_cache()
    key = _STATE_KEY_PREFIX + state
    nonce = await cache.get(key)
    if nonce is None:
        return None
    # delete 返回 False 说明已被并发请求消费，按重放处理。
    if not await cache.delete(key):
        return None
    return str(nonce)


def oidc_state_matches(cookie_state: Optional[str], body_state: Optional[str]) -> bool:
    """常量时间比对浏览器绑定 Cookie 与回调 body 中的 state；任一缺失/超长即不匹配。"""
    if not cookie_state or not body_state:
        return False
    if len(cookie_state) > _MAX_STATE_LENGTH or len(body_state) > _MAX_STATE_LENGTH:
        return False
    return secrets.compare_digest(
        cookie_state.encode("utf-8"), body_state.encode("utf-8")
    )


def build_oidc_authorize_url(state: str, nonce: Optional[str] = None) -> str:
    """拼接统一门户授权地址（授权码模式）。"""
    params = {
        "response_type": "code",
        "client_id": settings.AUTH_OIDC_CLIENT_ID,
        "redirect_uri": settings.AUTH_OIDC_REDIRECT_URI,
        "scope": settings.AUTH_OIDC_SCOPES,
        "state": state,
    }
    if nonce:
        params["nonce"] = nonce
    base = settings.AUTH_OIDC_AUTHORIZE_URL
    separator = "&" if "?" in base else "?"
    return f"{base}{separator}{urlencode(params)}"


# ---------------------------------------------------------------------------
# claim 解析
# ---------------------------------------------------------------------------

def _claim(claims: dict[str, Any], path: str) -> Any:
    """按点号路径取 claim，例如 ``realm_access.roles``。"""
    current: Any = claims
    for part in (path or "").split("."):
        if not part:
            continue
        if not isinstance(current, dict):
            return None
        current = current.get(part)
    return current


def _as_list(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        return [item for item in re.split(r"[,\s]+", value) if item]
    if isinstance(value, (list, tuple, set)):
        return [str(item).strip() for item in value if str(item).strip()]
    return [str(value)]


def _first_text(value: Any) -> Optional[str]:
    if isinstance(value, (list, tuple)):
        value = value[0] if value else None
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _normalize_username(raw: Any) -> str:
    text = str(raw).strip() if raw is not None else ""
    return _USERNAME_INVALID_CHARS.sub("_", text)[:64]


def profile_from_claims(claims: dict[str, Any]) -> OidcUserProfile:
    """把 userinfo claims 归一化为 :class:`OidcUserProfile`。"""
    subject = str(claims.get("sub") or "").strip()
    if not subject:
        raise OidcError("userinfo 缺少 sub")
    if len(subject) > _MAX_SUBJECT_LENGTH:
        raise OidcError("userinfo sub 过长")

    email = _first_text(claims.get("email"))
    candidates = (
        claims.get("preferred_username"),
        email.split("@", 1)[0] if email else None,
        subject,
    )
    username = ""
    for candidate in candidates:
        username = _normalize_username(candidate)
        if username.strip("_"):
            break
    if not username.strip("_"):
        raise OidcError("无法从 userinfo 推导用户名")

    display_name = _first_text(claims.get("name") or claims.get("nickname"))
    roles = tuple(_as_list(_claim(claims, settings.AUTH_OIDC_ROLE_CLAIM)))
    organization = _first_text(_claim(claims, settings.AUTH_OIDC_ORG_CLAIM))
    admin_roles = _admin_roles()
    return OidcUserProfile(
        subject=subject,
        username=username,
        email=email[:255] if email else None,
        display_name=display_name[:100] if display_name else None,
        roles=roles,
        organization=organization[:255] if organization else None,
        is_admin=any(role.lower() in admin_roles for role in roles),
    )


# ---------------------------------------------------------------------------
# 换令牌 / userinfo
# ---------------------------------------------------------------------------

def _build_http_client() -> httpx.AsyncClient:
    # 兜底：启动后若有人重新配置 logging 把级别调低，建客户端前再压一次。
    quiet_http_client_loggers()
    return httpx.AsyncClient(timeout=settings.AUTH_OIDC_TIMEOUT_SECONDS)


def get_oidc_http_client() -> Optional[httpx.AsyncClient]:
    """FastAPI 依赖：默认 None（按请求新建客户端），测试可覆盖为 MockTransport 客户端。"""
    return None


def _json_object(response: httpx.Response, what: str) -> dict[str, Any]:
    try:
        body = response.json()
    except ValueError:
        raise OidcError(f"{what}响应不是 JSON") from None
    if not isinstance(body, dict):
        raise OidcError(f"{what}响应格式错误")
    return body


def oidc_issuer() -> str:
    return str(settings.AUTH_OIDC_ISSUER or "").strip()


def oidc_subject_key(subject: str, issuer: Optional[str] = None) -> str:
    """门户身份在 ``User.ldap_dn`` 中的持久化形式：``oidc:{sha256(issuer)[:16]}:{sub}``。

    sub 只在同一签发者内唯一（OIDC Core §2），外部键必须带 issuer 命名空间，
    否则更换/并存多个门户时，同一 sub 会撞到别人的账号。
    """
    iss = oidc_issuer() if issuer is None else issuer
    namespace = hashlib.sha256(iss.encode("utf-8")).hexdigest()[:16]
    return f"{OIDC_SUBJECT_PREFIX}{namespace}:{subject}"


def _b64url_decode(segment: str) -> bytes:
    return base64.urlsafe_b64decode(segment + "=" * (-len(segment) % 4))


def decode_id_token_claims(id_token: Any) -> dict[str, Any]:
    """解码 id_token 的 payload（JWS 第二段）。

    这里只做结构解码；签名由 :func:`verify_id_token_signature` 校验，claims 由
    :func:`validate_id_token_claims` 校验。
    """
    if (
        not isinstance(id_token, str)
        or not id_token
        or len(id_token) > _MAX_ID_TOKEN_LENGTH
    ):
        raise OidcError("id_token 格式非法")
    parts = id_token.split(".")
    if len(parts) != 3 or not parts[1]:
        raise OidcError("id_token 格式非法")
    try:
        claims = json.loads(_b64url_decode(parts[1]).decode("utf-8"))
    except ValueError:
        raise OidcError("id_token 格式非法") from None
    if not isinstance(claims, dict):
        raise OidcError("id_token 格式非法")
    return claims


def _text_equals(value: Any, expected: str) -> bool:
    if not isinstance(value, str):
        return False
    return secrets.compare_digest(value.encode("utf-8"), expected.encode("utf-8"))


def _audiences(value: Any) -> Optional[list[str]]:
    if isinstance(value, str):
        return [value]
    if isinstance(value, list) and value and all(isinstance(item, str) for item in value):
        return list(value)
    return None


def validate_id_token_claims(
    claims: dict[str, Any],
    *,
    expected_nonce: Optional[str],
    subject: str,
    now: Optional[float] = None,
) -> None:
    """逐项校验 id_token claims（OIDC Core §3.1.3.7），任一不符抛 :class:`OidcError`：

    * ``iss`` 必须等于 ``AUTH_OIDC_ISSUER``（启用 OIDC 时必填）；
    * ``aud`` 必须仅为 ``AUTH_OIDC_CLIENT_ID``（字符串，或只含 client_id 的列表）；列表里
      夹带任何其他受众一律拒绝；存在 ``azp`` 时必须等于 client_id；
    * ``exp`` 必须是有限数值且晚于当前时间；
    * ``nonce`` 必须等于本次 authorize 下发值；
    * ``sub`` 必须等于 userinfo 的 sub。
    """
    issuer = oidc_issuer()
    if not issuer or not _text_equals(claims.get("iss"), issuer):
        raise OidcError("id_token iss 不匹配")
    client_id = str(settings.AUTH_OIDC_CLIENT_ID or "")
    audiences = _audiences(claims.get("aud"))
    if (
        not client_id
        or audiences is None
        or not all(_text_equals(aud, client_id) for aud in audiences)
    ):
        # 只信任本应用：aud 列表里出现任何其他受众即拒绝（令牌可能同时签发给不受信任的
        # RP），不再凭 azp 放行多受众令牌。
        raise OidcError("id_token aud 含未信任受众或不包含本应用")
    if "azp" in claims and not _text_equals(claims.get("azp"), client_id):
        raise OidcError("id_token azp 不匹配")
    exp = claims.get("exp")
    current = time.time() if now is None else now
    if (
        isinstance(exp, bool)
        or not isinstance(exp, (int, float))
        or not math.isfinite(exp)
        or exp <= current
    ):
        raise OidcError("id_token 已过期或缺少 exp")
    if not expected_nonce or not _text_equals(claims.get("nonce"), expected_nonce):
        raise OidcError("id_token nonce 不匹配")
    if not _text_equals(claims.get("sub"), subject):
        raise OidcError("id_token sub 与 userinfo 不一致")


def _parse_jwks(raw: Any) -> dict[str, Any]:
    """规范化 JWKS：接受 ``{"keys": [...]}`` 或单个 JWK；只做结构校验，不记录内容。"""
    if isinstance(raw, (str, bytes)):
        if len(raw) > _MAX_JWKS_BYTES:
            raise OidcError("JWKS 过大")
        try:
            raw = json.loads(raw)
        except ValueError:
            raise OidcError("JWKS 不是合法 JSON") from None
    if isinstance(raw, dict) and "keys" not in raw and raw.get("kty"):
        raw = {"keys": [raw]}
    keys = raw.get("keys") if isinstance(raw, dict) else None
    if (
        not isinstance(keys, list)
        or not keys
        or not all(isinstance(key, dict) for key in keys)
    ):
        raise OidcError("JWKS 不含可用公钥")
    return {"keys": keys}


async def _load_jwks(http: httpx.AsyncClient) -> Optional[dict[str, Any]]:
    """优先离线预置的 ``AUTH_OIDC_JWKS_JSON``，其次内网 ``AUTH_OIDC_JWKS_URL``；都未配返回 None。"""
    inline = str(settings.AUTH_OIDC_JWKS_JSON or "").strip()
    if inline:
        return _parse_jwks(inline)
    url = str(settings.AUTH_OIDC_JWKS_URL or "").strip()
    if not url:
        return None
    try:
        resp = await http.get(
            url,
            headers={"Accept": "application/json"},
            timeout=settings.AUTH_OIDC_TIMEOUT_SECONDS,
        )
    except httpx.HTTPError as exc:
        _log_endpoint_failure("JWKS 请求", url, type(exc).__name__)
        raise OidcError(f"JWKS 端点不可达: {type(exc).__name__}") from None
    if resp.status_code != 200:
        _log_endpoint_failure("JWKS 请求", url, f"HTTP {resp.status_code}")
        raise OidcError(f"JWKS 端点返回 HTTP {resp.status_code}")
    if len(resp.content) > _MAX_JWKS_BYTES:
        raise OidcError("JWKS 过大")
    return _parse_jwks(_json_object(resp, "JWKS 端点"))


def verify_id_token_signature(id_token: str, jwks: dict[str, Any]) -> None:
    """用 JWKS 校验 id_token 签名；只接受 :data:`_ID_TOKEN_ALGORITHMS` 中的非对称算法。"""
    try:
        header = jws.get_unverified_header(id_token)
    except (JOSEError, ValueError, TypeError):
        raise OidcError("id_token 格式非法") from None
    if not isinstance(header, dict) or header.get("alg") not in _ID_TOKEN_ALGORITHMS:
        raise OidcError("id_token 签名算法不受支持")
    try:
        jws.verify(id_token, jwks, algorithms=list(_ID_TOKEN_ALGORITHMS))
    except (JOSEError, ValueError, TypeError, KeyError):
        raise OidcError("id_token 签名校验失败") from None


def _log_endpoint_failure(what: str, url: Any, detail: str) -> None:
    """失败日志只记 scheme://host/path 与异常类型/状态码，绝不记 code/token/secret。"""
    logger.warning("OIDC %s失败: endpoint=%s detail=%s", what, redact_url(url), detail)


async def exchange_oidc_code_and_fetch_profile(
    code: Optional[str],
    *,
    client: Optional[httpx.AsyncClient] = None,
    expected_nonce: Optional[str] = None,
) -> OidcUserProfile:
    """用授权码换 access_token 并拉取 userinfo；任何失败抛 :class:`OidcError`。

    token 响应必须带 ``id_token``：先验签（非生产环境未配 JWKS 时退化为仅校验 claims
    并告警），拉取 userinfo 后由 :func:`validate_id_token_claims` 逐项校验。
    """
    if not code or len(code) > _MAX_CODE_LENGTH:
        raise OidcError("缺少或非法的授权码")

    owns_client = client is None
    http = client or _build_http_client()
    token_url = settings.AUTH_OIDC_TOKEN_URL
    userinfo_url = settings.AUTH_OIDC_USERINFO_URL
    try:
        try:
            token_resp = await http.post(
                token_url,
                data={
                    "grant_type": "authorization_code",
                    "code": code,
                    "redirect_uri": settings.AUTH_OIDC_REDIRECT_URI,
                    "client_id": settings.AUTH_OIDC_CLIENT_ID,
                    "client_secret": settings.AUTH_OIDC_CLIENT_SECRET,
                },
                headers={"Accept": "application/json"},
                timeout=settings.AUTH_OIDC_TIMEOUT_SECONDS,
            )
        except httpx.HTTPError as exc:
            _log_endpoint_failure("令牌端点请求", token_url, type(exc).__name__)
            raise OidcError(f"令牌端点不可达: {type(exc).__name__}") from None
        if token_resp.status_code != 200:
            _log_endpoint_failure("令牌端点请求", token_url, f"HTTP {token_resp.status_code}")
            raise OidcError(f"令牌端点返回 HTTP {token_resp.status_code}")
        token_body = _json_object(token_resp, "令牌端点")
        access_token = token_body.get("access_token")
        if not access_token or not isinstance(access_token, str):
            raise OidcError("令牌端点未返回 access_token")
        raw_id_token = token_body.get("id_token")
        if raw_id_token is None:
            raise OidcError("令牌端点未返回 id_token")
        id_claims = decode_id_token_claims(raw_id_token)
        jwks = await _load_jwks(http)
        if jwks is not None:
            verify_id_token_signature(raw_id_token, jwks)
        elif settings.ENVIRONMENT == "production":
            raise OidcError("未配置 id_token 验签公钥")
        else:
            logger.warning(
                "OIDC 未配置 AUTH_OIDC_JWKS_URL / AUTH_OIDC_JWKS_JSON：id_token 仅校验 "
                "claims、未验签，只允许在开发环境这样使用"
            )

        try:
            userinfo_resp = await http.get(
                userinfo_url,
                headers={
                    "Accept": "application/json",
                    "Authorization": f"Bearer {access_token}",
                },
                timeout=settings.AUTH_OIDC_TIMEOUT_SECONDS,
            )
        except httpx.HTTPError as exc:
            _log_endpoint_failure("userinfo 请求", userinfo_url, type(exc).__name__)
            raise OidcError(f"userinfo 端点不可达: {type(exc).__name__}") from None
        if userinfo_resp.status_code != 200:
            _log_endpoint_failure(
                "userinfo 请求", userinfo_url, f"HTTP {userinfo_resp.status_code}"
            )
            raise OidcError(f"userinfo 端点返回 HTTP {userinfo_resp.status_code}")
        profile = profile_from_claims(_json_object(userinfo_resp, "userinfo 端点"))
        validate_id_token_claims(
            id_claims, expected_nonce=expected_nonce, subject=profile.subject
        )
        return profile
    finally:
        if owns_client:
            await http.aclose()


# ---------------------------------------------------------------------------
# 用户同步
# ---------------------------------------------------------------------------

async def _load_user_with_statistics(db: AsyncSession, user_id: Any) -> User:
    result = await db.execute(
        select(User)
        .options(joinedload(User.statistics))
        .where(User.id == user_id)
        .execution_options(populate_existing=True)
    )
    return result.scalar_one()


async def _username_taken(db: AsyncSession, username: str) -> bool:
    result = await db.execute(
        select(User.id).where(func.lower(User.username) == username.lower()).limit(1)
    )
    return result.first() is not None


async def _allocate_oidc_username(db: AsyncSession, profile: OidcUserProfile) -> str:
    """为新门户身份分配用户名；绝不复用其他 sub 已占用的账号。"""
    base = profile.username
    result = await db.execute(
        select(User).where(func.lower(User.username) == base.lower())
    )
    clash = result.scalar_one_or_none()
    if clash is None:
        return base
    if clash.auth_source != AUTH_SOURCE_OIDC:
        raise OidcError("同名账号已存在且认证源不是 OIDC")
    # 同名 OIDC 账号属于其他门户身份（或未绑定 sub）：不接管，派生带 sub 指纹的用户名。
    digest = hashlib.sha256(profile.subject.encode("utf-8")).hexdigest()
    for length in (8, 12, 16):
        candidate = f"{base[:64 - length - 1]}_{digest[:length]}"
        if not await _username_taken(db, candidate):
            return candidate
    raise OidcError("无法为门户身份分配唯一用户名")


async def sync_oidc_user(db: AsyncSession, profile: OidcUserProfile) -> User:
    """按门户 sub 映射或创建 OIDC 用户，并同步角色/资料。

    身份归属以「issuer + sub」为准（``ldap_dn = oidc_subject_key(sub)``，部分唯一
    索引兜底），username 只是展示名：

    * sub 已绑定账号：该账号认证源必须是 oidc 且状态为 active；
    * sub 未绑定：同名本地/LDAP 账号拒绝登录；同名 OIDC 账号属于其他 sub 时不接管，
      改用带 sub 指纹后缀的用户名新建，保证不同 sub 绝不撞到同一账号。
    """
    subject_key = oidc_subject_key(profile.subject)
    role = UserRole.ADMIN.value if profile.is_admin else UserRole.USER.value
    now = utcnow()

    result = await db.execute(select(User).where(User.ldap_dn == subject_key))
    user = result.scalar_one_or_none()

    if user is None:
        username = await _allocate_oidc_username(db, profile)
        user = User(
            username=username,
            email=profile.email,
            display_name=profile.display_name,
            auth_source=AUTH_SOURCE_OIDC,
            ldap_dn=subject_key,
            role=role,
            status=UserStatus.ACTIVE.value,
            last_login_at=now,
        )
        db.add(user)
    else:
        if user.auth_source != AUTH_SOURCE_OIDC:
            raise OidcError("门户身份绑定的账号认证源不是 OIDC")
        if user.status != UserStatus.ACTIVE.value:
            raise OidcError("账户已被禁用")
        user.role = role
        if profile.email:
            user.email = profile.email
        if profile.display_name:
            user.display_name = profile.display_name
        user.last_login_at = now

    try:
        await db.commit()
    except IntegrityError:
        # 并发首登或唯一约束冲突：不合并账号，按失败处理。
        await db.rollback()
        raise OidcError("门户账号写入冲突") from None
    return await _load_user_with_statistics(db, user.id)
