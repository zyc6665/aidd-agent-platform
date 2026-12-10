# apps/api/app/services/refresh_token_store.py
"""Refresh Token 的 jti 存储、轮换与复用检测。

调用方（``app/api/v1/auth.py``）在 login 时 ``store_refresh_token``，refresh 时
``rotate_refresh_token``，logout 时 ``revoke_refresh_token``。本模块只负责持久化与
状态判断，不构造 HTTP 响应，便于单测直接验证。
"""

from __future__ import annotations

import logging
from datetime import datetime
from typing import Optional

from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.common.time import utcfromtimestamp, utcnow
from app.models.refresh_tokens import RefreshToken

logger = logging.getLogger(__name__)

#: 轮换/校验结果常量。
ROTATE_OK = "ok"
ROTATE_INVALID = "invalid"
ROTATE_EXPIRED = "expired"
ROTATE_REUSE = "reuse"
#: 并发轮换竞态：另一个请求刚刚用同一个 old_jti 完成轮换，落败方不是复用入侵。
ROTATE_RACE = "race"

#: 并发轮换竞态的宽限窗口（秒）。条件 UPDATE 落败后重读该行，只有轮换发生在
#: 这个窗口内才判为良性竞态；窗口外的重放仍按复用处理。
ROTATION_RACE_GRACE_SECONDS = 5.0


def expires_at_from_payload(payload: dict) -> datetime:
    """从 JWT payload 的 ``exp`` 解析出 naive UTC 过期时间。

    ``python-jose`` 解码后 ``exp`` 是 Unix 时间戳（int/float）；编码前也可能直接
    拿到 ``datetime``，两种都兼容。
    """
    exp = payload.get("exp")
    if isinstance(exp, datetime):
        return exp.replace(tzinfo=None) if exp.tzinfo is not None else exp
    if exp is None:
        return utcnow()
    return utcfromtimestamp(float(exp))


async def store_refresh_token(
    db: AsyncSession,
    *,
    jti: str,
    user_id: str,
    expires_at: datetime,
    user_agent: Optional[str] = None,
    ip_address: Optional[str] = None,
) -> RefreshToken:
    """落库一个新签发的 refresh jti（不 commit，由调用方统一提交）。"""
    record = RefreshToken(
        jti=jti,
        user_id=user_id,
        expires_at=expires_at,
        user_agent=(user_agent or None),
        ip_address=(ip_address or None),
    )
    db.add(record)
    await db.flush()
    return record


async def get_refresh_token(db: AsyncSession, jti: str) -> Optional[RefreshToken]:
    """按 jti 取记录。"""
    return await db.get(RefreshToken, jti)


async def revoke_refresh_token(
    db: AsyncSession, jti: str, *, replaced_by: Optional[str] = None
) -> bool:
    """吊销单个 jti（已吊销则返回 False）。不 commit。"""
    result = await db.execute(
        update(RefreshToken)
        .where(RefreshToken.jti == jti, RefreshToken.revoked_at.is_(None))
        .values(revoked_at=utcnow(), replaced_by=replaced_by)
    )
    return bool(result.rowcount)


async def revoke_all_for_user(db: AsyncSession, user_id: str) -> int:
    """吊销某用户全部未吊销的 refresh（复用入侵响应）。返回受影响行数。"""
    result = await db.execute(
        update(RefreshToken)
        .where(RefreshToken.user_id == user_id, RefreshToken.revoked_at.is_(None))
        .values(revoked_at=utcnow())
    )
    return int(result.rowcount or 0)


async def invalidate_all_for_user(db: AsyncSession, user_id: str) -> int:
    """口令变更时作废该用户全部 refresh 记录（删除而非吊销）。返回删除行数。

    与 ``revoke_all_for_user`` 必须分开：被吊销但 ``replaced_by`` 为空的记录，
    在 ``rotate_refresh_token`` 里会被判成 ``ROTATE_REUSE``，调用方随即吊销该
    用户全部 refresh。若改密也走吊销，就会出现「改密 → 重新登录 → 旧设备拿
    旧令牌刷新 → 新会话被一起踢掉」。删除后旧令牌重放得到 ``ROTATE_INVALID``
    （普通 401），不会再触发全量吊销。

    删除该用户全部行（含已吊销行）而不是只删未吊销行：已吊销的旧令牌同样是
    「旧口令时期签发的凭证」，留着它被重放仍会命中复用检测。改密的行级证据由
    ``AuditAction.PASSWORD_CHANGE`` 审计承担。
    """
    result = await db.execute(
        delete(RefreshToken).where(RefreshToken.user_id == user_id)
    )
    return int(result.rowcount or 0)


async def _classify_rotation_race(
    db: AsyncSession,
    *,
    old_jti: str,
    user_id: str,
    ip_address: Optional[str],
) -> str:
    """条件 UPDATE 落败后的判定：良性并发轮换，还是轮换后的重放。

    两个请求同时拿同一个 old_jti 刷新时，都会在读取阶段看到
    ``revoked_at IS NULL``；一个 UPDATE 成功，另一个 ``rowcount == 0``。同一瞬间
    仅凭 rowcount 区分不了「攻击者与合法方同时抢」和「用户两个标签页同时刷新」，
    所以重读该行再判：

    * ``replaced_by`` 有值且轮换发生在宽限窗口内 → ``ROTATE_RACE``：良性竞态，
      调用方返回普通 401、**不**吊销其它会话，但这里留 warning 供事后审计；
    * 窗口外的重放 → ``ROTATE_REUSE``：保持原有「复用即全量吊销」的安全语义；
    * 行已删除或只吊销未轮换（登出/改密并发）→ ``ROTATE_INVALID``：与 Q-25 的
      预检查分支一致，陈旧令牌不应触发全量吊销。
    """
    current = (
        await db.execute(
            select(RefreshToken)
            .where(RefreshToken.jti == old_jti)
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()

    if current is None or not current.replaced_by or current.revoked_at is None:
        return ROTATE_INVALID

    age_seconds = (utcnow() - current.revoked_at).total_seconds()
    if age_seconds <= ROTATION_RACE_GRACE_SECONDS:
        logger.warning(
            "refresh rotation race: jti=%s user_id=%s replaced_by=%s ip=%s "
            "age=%.3fs — 按普通无效令牌处理，不触发全量吊销",
            old_jti,
            user_id,
            current.replaced_by,
            ip_address,
            age_seconds,
        )
        return ROTATE_RACE
    return ROTATE_REUSE


async def rotate_refresh_token(
    db: AsyncSession,
    *,
    old_jti: str,
    user_id: str,
    new_jti: str,
    new_expires_at: datetime,
    user_agent: Optional[str] = None,
    ip_address: Optional[str] = None,
) -> str:
    """把 ``old_jti`` 轮换成 ``new_jti``。

    返回 ``ROTATE_OK`` 表示成功；``ROTATE_REUSE`` 表示旧 jti 已被轮换过
    （``replaced_by`` 指向新 jti）且不是在竞态窗口内，疑似复用，调用方应吊销
    该用户全部 refresh 并 401。``ROTATE_RACE`` 表示条件 UPDATE 落败、但重读
    发现是另一个并发请求刚刚完成轮换——良性竞态，调用方按普通 401 处理即可，
    不应触发全量吊销。``ROTATE_INVALID`` 表示不存在/不属于该用户，或已被登出、
    强制吊销等「只吊销未轮换」的操作作废——后者重放只是陈旧令牌，不应触发
    全量吊销。``ROTATE_EXPIRED`` 表示已过期。

    并发保护：吊销用条件 UPDATE（``revoked_at IS NULL``），两个并发 refresh 只有
    一个能拿到 ``rowcount == 1``；落败方重读该行，交给
    :func:`_classify_rotation_race` 区分「同一瞬间的良性抢占」与「轮换后重放」。
    """
    record = await get_refresh_token(db, old_jti)
    if record is None or record.user_id != user_id:
        return ROTATE_INVALID
    if record.revoked_at is not None:
        # 只有「轮换过」的记录（replaced_by 有值）才可能是真复用。登出、强制吊销
        # 留下的记录 revoked_at 有值但 replaced_by 为空，重放只是陈旧令牌；若判成
        # REUSE，设备 A 登出后旧令牌被重放会把 B、C 的会话一起踢掉（Q-25）。
        return ROTATE_REUSE if record.replaced_by else ROTATE_INVALID
    if record.expires_at is not None and record.expires_at <= utcnow():
        return ROTATE_EXPIRED

    result = await db.execute(
        update(RefreshToken)
        .where(RefreshToken.jti == old_jti, RefreshToken.revoked_at.is_(None))
        .values(revoked_at=utcnow(), replaced_by=new_jti)
    )
    if not result.rowcount:
        return await _classify_rotation_race(
            db, old_jti=old_jti, user_id=user_id, ip_address=ip_address
        )

    db.add(
        RefreshToken(
            jti=new_jti,
            user_id=user_id,
            expires_at=new_expires_at,
            user_agent=(user_agent or None),
            ip_address=(ip_address or None),
        )
    )
    await db.flush()
    return ROTATE_OK


async def purge_expired_for_user(db: AsyncSession, user_id: str) -> None:
    """清理某用户已过期且未吊销的记录（维护用，非必需）。"""
    await db.execute(
        delete(RefreshToken).where(
            RefreshToken.user_id == user_id,
            RefreshToken.expires_at <= utcnow(),
            RefreshToken.revoked_at.is_(None),
        )
    )
