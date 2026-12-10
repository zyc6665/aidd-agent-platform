"""项目间数据授权与化合物项目引用服务（DATA-01-5 / G7）。

本模块承载两类领域用例，API 层只负责 HTTP 语义：

``project_data_grant``
    项目间数据授权：创建（源项目 owner/editor、同项目拒绝、目标项目与资源
    归属校验）、出站/入站列表、撤销，以及跨项目可见性判断
    :func:`has_active_grant`。创建时按主键升序锁定两个 ``projects`` 行，
    与 ``delete_project`` 的清理路径串行化并避免死锁。
``compound_project_ref``
    化合物项目空间：导入 / 创建候选物时自动 upsert 引用（唯一约束冲突走
    ``SAVEPOINT`` + :func:`is_unique_violation_error` 兜底），列表 / 更新
    （可见范围、标签、备注）/ 软删除，以及项目化合物列表的可见性条件
    （候选物引用、项目引用、有效 COMPOUND 授权三者的并集）。跨项目授权要求
    源项目仍公开暴露该分子（活动且非 ``PRIVATE`` 的引用，或没有任何引用行的
    历史候选物数据），源引用转私有 / 软删除后授权立即失效。

跨方言口径：查询只用通用 SQL；不使用 ``SELECT DISTINCT``（达梦 DM8 默认
拒绝对 CLOB 列做 DISTINCT），可见性并集用相关 ``EXISTS`` 子查询表达。
"""

from __future__ import annotations

from collections.abc import Collection, Iterable
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import and_, exists, func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.common.exceptions import (
    ConflictException,
    ForbiddenException,
    NotFoundException,
    ValidationException,
)
from app.common.time import isoformat_utc, utcnow
from app.database.errors import is_unique_violation_error
from app.models.compounds import Candidate, Compound
from app.models.project_data_grants import (
    COMPOUND_REF_VISIBILITIES,
    GRANT_STATUS_ACTIVE,
    GRANT_STATUS_EXPIRED,
    GRANT_STATUS_REVOKED,
    PERMISSION_TYPE_READ,
    PERMISSION_TYPES,
    RESOURCE_TYPE_COMPOUND,
    RESOURCE_TYPES,
    VISIBILITY_PRIVATE,
    VISIBILITY_PROJECT,
    CompoundProjectRef,
    ProjectDataGrant,
    generate_compound_project_ref_id,
    generate_grant_id,
)
from app.models.projects import Project, ProjectMember
from app.models.users import User, UserRole
from app.schemas.project_data_grants import (
    CompoundProjectRefUpdate,
    ProjectDataGrantCreate,
)
from app.services.project_access import load_project_membership, require_project_role

WRITE_ROLES = ("owner", "editor")
READ_ROLES = ("owner", "editor", "runner", "viewer")

GRANT_DIRECTIONS = ("outgoing", "incoming", "all")

#: 可见性判断允许的授权权限：READ / REFERENCE / COPY 都能看到资源。
_GRANT_READ_PERMISSIONS = PERMISSION_TYPES


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------


def is_admin(user: Any) -> bool:
    return getattr(user, "role", None) == UserRole.ADMIN.value


def _user_id(user: Any) -> str:
    return str(user.id)


def _expunge_if_present(db: AsyncSession, instance: Any) -> None:
    """SAVEPOINT 回滚后把失败的 ORM 实例从 session 摘掉，避免重复插入。"""
    if instance in db:
        db.expunge(instance)


def _as_naive_utc(value: datetime | None) -> datetime | None:
    """统一成朴素 UTC：库里所有时间列都是 naive UTC，带时区的请求值先归一。"""
    if value is None:
        return None
    if value.tzinfo is None:
        return value
    return value.astimezone(timezone.utc).replace(tzinfo=None)


def effective_status(record: ProjectDataGrant, *, now: datetime | None = None) -> str:
    """返回告警的**有效**状态：过期的 ACTIVE 授权对外显示为 ``EXPIRED``。

    不依赖后台任务把状态刷成 ``EXPIRED``：读取与可见性判断都以 ``expires_at``
    为准，状态列保留最后一个人工动作（创建 / 撤销）。
    """
    current = _as_naive_utc(now) if now is not None else utcnow()
    expires_at = _as_naive_utc(record.expires_at)
    if (
        record.status == GRANT_STATUS_ACTIVE
        and expires_at is not None
        and expires_at <= current
    ):
        return GRANT_STATUS_EXPIRED
    return record.status


def _grant_status_conditions(status: str, *, now: datetime) -> list[Any]:
    """把列表筛选的 ``status`` 翻译成 SQL 条件（含「ACTIVE 但已过期」口径）。"""
    if status == GRANT_STATUS_EXPIRED:
        return [
            or_(
                ProjectDataGrant.status == GRANT_STATUS_EXPIRED,
                and_(
                    ProjectDataGrant.status == GRANT_STATUS_ACTIVE,
                    ProjectDataGrant.expires_at.is_not(None),
                    ProjectDataGrant.expires_at <= now,
                ),
            )
        ]
    if status == GRANT_STATUS_ACTIVE:
        return [
            ProjectDataGrant.status == GRANT_STATUS_ACTIVE,
            or_(
                ProjectDataGrant.expires_at.is_(None),
                ProjectDataGrant.expires_at > now,
            ),
        ]
    return [ProjectDataGrant.status == status]


async def _lock_projects(db: AsyncSession, project_ids: Iterable[str]) -> None:
    """按主键升序锁住 ``projects`` 行。

    与 ``delete_project`` 的 ``Project`` 行锁串行化：创建授权 / 更新引用不会在
    项目删除清理之后又写回新行。**统一升序**保证两个项目互相授权时不会因加锁
    顺序相反形成死锁。锁在 savepoint 释放后仍保留到外层事务提交。
    """
    ids = sorted({str(value) for value in project_ids})
    rows = list(
        (
            await db.execute(
                select(Project.id)
                .where(Project.id.in_(ids))
                .order_by(Project.id)
                .with_for_update()
            )
        ).scalars()
    )
    if len(rows) != len(ids):
        raise NotFoundException("研究项目不存在")


def _require_known_resource_type(resource_type: str) -> None:
    if resource_type not in RESOURCE_TYPES:
        raise ValidationException(f"不支持的资源类型: {resource_type}")


def _require_creatable_resource_type(resource_type: str) -> None:
    """创建授权当前只开放化合物。

    数据库列保持 ``VARCHAR(32)`` 通用，为后续阶段的其他资源类型留位；API 先按
    白名单收紧，避免为尚未建模的资源创建出无法兑现的授权。
    """
    _require_known_resource_type(resource_type)
    if resource_type != RESOURCE_TYPE_COMPOUND:
        raise ValidationException(
            f"暂只支持化合物（{RESOURCE_TYPE_COMPOUND}）授权，不支持: {resource_type}"
        )


async def _resource_exists_in_project(
    db: AsyncSession,
    *,
    project_id: str,
    resource_type: str,
    resource_id: str,
) -> bool:
    """资源必须存在且以**可对外暴露**的方式归属源项目。

    ``COMPOUND`` 的归属由 ``compound_project_ref`` / ``candidates`` 表达。
    口径（与 :func:`source_compound_exposure_condition` 一致）：

    * 存在活动且非 ``PRIVATE`` 的项目引用 → 可授权；
    * 只要存在引用行（即使已软删除或已改成 ``PRIVATE``），候选物分支不再兜底，
      避免「先标记私有 / 删除引用、靠候选物继续对外授权」；
    * 没有任何引用行时才回退到历史数据口径（仅 ``candidates`` 引用）。
    """
    if resource_type != RESOURCE_TYPE_COMPOUND:
        return False
    compound = await db.get(Compound, resource_id)
    if compound is None:
        return False
    ref_rows = list(
        (
            await db.execute(
                select(CompoundProjectRef.visibility, CompoundProjectRef.deleted_at)
                .where(
                    CompoundProjectRef.project_id == project_id,
                    CompoundProjectRef.compound_id == resource_id,
                )
            )
        ).all()
    )
    if ref_rows:
        return any(
            deleted_at is None and visibility != VISIBILITY_PRIVATE
            for visibility, deleted_at in ref_rows
        )
    candidate_id = await db.scalar(
        select(Candidate.id)
        .where(
            Candidate.project_id == project_id,
            Candidate.compound_id == resource_id,
        )
        .limit(1)
    )
    return candidate_id is not None


def source_compound_exposure_condition(
    *,
    source_project_id: Any,
    compound_id: Any,
    correlate: tuple[Any, ...] = (),
) -> Any:
    """源项目仍公开暴露某分子的 SQL 条件（供授权读取与可见性判断复用）。

    与 :func:`_resource_exists_in_project` 同一口径：活动非 ``PRIVATE`` 引用，
    或完全没有引用行的历史数据里存在候选物引用。引用被改成 ``PRIVATE`` / 软删除
    后候选物不再兜底，跨项目暴露立即失效。

    ``correlate`` 必须由调用方显式传入外层查询里被本条件引用的表：本函数会被嵌进
    两层 ``EXISTS``，SQLAlchemy 的自动相关只看**紧邻**外层，像 ``compounds`` 这样
    隔了一层的表会被误加进子查询的 FROM，退化成笛卡尔积——源项目里任意一个无关的
    公开分子都能让目标项目继续看到被授予的 ``PRIVATE`` / 已删除分子。
    """
    def _select(stmt: Any) -> Any:
        return stmt.correlate(*correlate) if correlate else stmt

    public_ref = exists(
        _select(
            select(CompoundProjectRef.ref_id).where(
                CompoundProjectRef.project_id == source_project_id,
                CompoundProjectRef.compound_id == compound_id,
                CompoundProjectRef.deleted_at.is_(None),
                CompoundProjectRef.visibility != VISIBILITY_PRIVATE,
            )
        )
    )
    any_ref = exists(
        _select(
            select(CompoundProjectRef.ref_id).where(
                CompoundProjectRef.project_id == source_project_id,
                CompoundProjectRef.compound_id == compound_id,
            )
        )
    )
    legacy_candidate = exists(
        _select(
            select(Candidate.id).where(
                Candidate.project_id == source_project_id,
                Candidate.compound_id == compound_id,
            )
        )
    )
    return or_(public_ref, and_(~any_ref, legacy_candidate))


# ---------------------------------------------------------------------------
# Serialization
# ---------------------------------------------------------------------------


def serialize_grant(
    record: ProjectDataGrant, *, now: datetime | None = None
) -> dict[str, Any]:
    return {
        "grant_id": record.grant_id,
        "source_project_id": record.source_project_id,
        "target_project_id": record.target_project_id,
        "resource_type": record.resource_type,
        "resource_id": record.resource_id,
        "permission_type": record.permission_type,
        "status": effective_status(record, now=now),
        "granted_by": record.granted_by,
        "granted_at": isoformat_utc(record.granted_at),
        "expires_at": isoformat_utc(record.expires_at),
        "revoked_at": isoformat_utc(record.revoked_at),
        "remark": record.remark,
    }


def serialize_compound_ref(record: CompoundProjectRef) -> dict[str, Any]:
    return {
        "ref_id": record.ref_id,
        "project_id": record.project_id,
        "compound_id": record.compound_id,
        "owner_user_id": record.owner_user_id,
        "visibility": record.visibility,
        "source_type": record.source_type,
        "source_id": record.source_id,
        "tags": record.tags,
        "note": record.note,
        "created_at": isoformat_utc(record.created_at),
        "created_by": record.created_by,
        "deleted_at": isoformat_utc(record.deleted_at),
    }


# ---------------------------------------------------------------------------
# Project data grants
# ---------------------------------------------------------------------------


async def create_data_grant(
    db: AsyncSession,
    *,
    project_id: str,
    data: ProjectDataGrantCreate,
    user: User,
) -> tuple[ProjectDataGrant, bool]:
    """创建授权，返回 ``(record, created)``。

    同一 ``(source, target, resource_type, resource_id, permission_type)``
    已有**有效**授权时直接复用，避免重复点击产生多条相同授权；已过期的不复用，
    新授权表达的是新一轮授权意图。
    """
    if data.target_project_id == project_id:
        raise ValidationException("不能向源项目自身授权")
    _require_creatable_resource_type(data.resource_type)

    await require_project_role(
        db,
        project_id=project_id,
        user=user,
        allowed_roles=WRITE_ROLES,
    )

    expires_at = _as_naive_utc(data.expires_at)
    now = utcnow()
    if expires_at is not None and expires_at <= now:
        raise ValidationException("授权有效期必须晚于当前时间")

    async with db.begin_nested():
        await _lock_projects(db, {project_id, data.target_project_id})
        if not await _resource_exists_in_project(
            db,
            project_id=project_id,
            resource_type=data.resource_type,
            resource_id=data.resource_id,
        ):
            raise ValidationException("资源不存在或不属于源项目")
        existing = await db.scalar(
            select(ProjectDataGrant)
            .where(
                ProjectDataGrant.source_project_id == project_id,
                ProjectDataGrant.target_project_id == data.target_project_id,
                ProjectDataGrant.resource_type == data.resource_type,
                ProjectDataGrant.resource_id == data.resource_id,
                ProjectDataGrant.permission_type == data.permission_type,
                ProjectDataGrant.status == GRANT_STATUS_ACTIVE,
            )
            .order_by(ProjectDataGrant.granted_at.desc())
            .limit(1)
        )
        if existing is not None and effective_status(existing, now=now) == (
            GRANT_STATUS_ACTIVE
        ):
            return existing, False

    record = ProjectDataGrant(
        grant_id=generate_grant_id(),
        source_project_id=project_id,
        target_project_id=data.target_project_id,
        resource_type=data.resource_type,
        resource_id=data.resource_id,
        permission_type=data.permission_type,
        status=GRANT_STATUS_ACTIVE,
        granted_by=_user_id(user),
        granted_at=now,
        expires_at=expires_at,
        remark=data.remark,
    )
    db.add(record)
    await db.flush()
    return record, True


async def list_data_grants(
    db: AsyncSession,
    *,
    project_id: str,
    user: User,
    direction: str = "outgoing",
    status: str | None = None,
    resource_type: str | None = None,
    page: int = 1,
    page_size: int = 20,
) -> tuple[list[ProjectDataGrant], int]:
    await load_project_membership(
        db, project_id=project_id, user_id=_user_id(user)
    )
    if direction not in GRANT_DIRECTIONS:
        raise ValidationException(f"不支持的授权方向: {direction}")

    conditions: list[Any] = []
    if direction == "outgoing":
        conditions.append(ProjectDataGrant.source_project_id == project_id)
    elif direction == "incoming":
        conditions.append(ProjectDataGrant.target_project_id == project_id)
    else:
        conditions.append(
            or_(
                ProjectDataGrant.source_project_id == project_id,
                ProjectDataGrant.target_project_id == project_id,
            )
        )
    if resource_type:
        _require_known_resource_type(resource_type)
        conditions.append(ProjectDataGrant.resource_type == resource_type)
    if status:
        conditions.extend(_grant_status_conditions(status, now=utcnow()))

    total = await db.scalar(
        select(func.count())
        .select_from(ProjectDataGrant)
        .where(*conditions)
    )
    result = await db.execute(
        select(ProjectDataGrant)
        .where(*conditions)
        .order_by(
            ProjectDataGrant.granted_at.desc(),
            ProjectDataGrant.grant_id.desc(),
        )
        .offset((page - 1) * page_size)
        .limit(page_size)
    )
    return list(result.scalars().all()), int(total or 0)


async def revoke_data_grant(
    db: AsyncSession,
    *,
    project_id: str,
    grant_id: str,
    user: User,
    remark: str | None = None,
) -> ProjectDataGrant:
    """撤销授权。只有**源项目**的 owner/editor 可以撤销；重复撤销幂等。"""
    await require_project_role(
        db,
        project_id=project_id,
        user=user,
        allowed_roles=WRITE_ROLES,
    )
    async with db.begin_nested():
        await _lock_projects(db, {project_id})
        record = await db.scalar(
            select(ProjectDataGrant)
            .where(
                ProjectDataGrant.grant_id == grant_id,
                ProjectDataGrant.source_project_id == project_id,
            )
            .with_for_update()
        )
        if record is None:
            raise NotFoundException("数据授权不存在")
        if record.status != GRANT_STATUS_REVOKED:
            record.status = GRANT_STATUS_REVOKED
            record.revoked_at = utcnow()
            if remark is not None:
                record.remark = remark
            await db.flush()
    return record


async def has_active_grant(
    db: AsyncSession,
    *,
    target_project_id: str,
    resource_type: str,
    resource_id: str,
    required_permissions: Collection[str] = (PERMISSION_TYPE_READ,),
) -> bool:
    """目标项目对某资源是否存在有效授权（未撤销、未过期、权限匹配）。

    ``COMPOUND`` 额外要求源项目仍在公开暴露该分子：源引用被改成 ``PRIVATE``
    或软删除后，已发出的授权立即失效，不需要等后台任务或人工撤销。
    """
    permissions = tuple(required_permissions) or (PERMISSION_TYPE_READ,)
    now = utcnow()
    conditions: list[Any] = [
        ProjectDataGrant.target_project_id == target_project_id,
        ProjectDataGrant.resource_type == resource_type,
        ProjectDataGrant.resource_id == resource_id,
        ProjectDataGrant.status == GRANT_STATUS_ACTIVE,
        ProjectDataGrant.permission_type.in_(permissions),
        or_(
            ProjectDataGrant.expires_at.is_(None),
            ProjectDataGrant.expires_at > now,
        ),
    ]
    if resource_type == RESOURCE_TYPE_COMPOUND:
        conditions.append(
            source_compound_exposure_condition(
                source_project_id=ProjectDataGrant.source_project_id,
                compound_id=ProjectDataGrant.resource_id,
                correlate=(ProjectDataGrant,),
            )
        )
    grant_id = await db.scalar(
        select(ProjectDataGrant.grant_id).where(*conditions).limit(1)
    )
    return grant_id is not None


# ---------------------------------------------------------------------------
# Compound project refs
# ---------------------------------------------------------------------------


def _private_ref_condition(user: Any) -> Any | None:
    """非管理员只能看到自己的 ``PRIVATE`` 引用。"""
    if is_admin(user):
        return None
    return or_(
        CompoundProjectRef.visibility != VISIBILITY_PRIVATE,
        CompoundProjectRef.owner_user_id == _user_id(user),
    )


def _require_ref_not_foreign_private(
    record: CompoundProjectRef, *, user: User
) -> None:
    """别人的 ``PRIVATE`` 引用对外一律按不存在处理。

    项目 owner 虽然有写权限，也不能通过更新 / 删除的返回体读到别人登记的
    私有标签与备注，所以这里比 :func:`_require_ref_write_access` 更严格：
    先按「不存在」回 404，再谈权限。
    """
    if is_admin(user):
        return
    if record.visibility == VISIBILITY_PRIVATE and str(
        record.owner_user_id
    ) != _user_id(user):
        raise NotFoundException("化合物项目引用不存在")


def _reset_ref_for_revival(
    record: CompoundProjectRef,
    *,
    owner_user_id: str,
    source_type: str | None,
    source_id: str | None,
    created_by: str | None,
) -> None:
    """复活软删除引用时彻底重置上一轮登记的私有元数据。

    引用行可能由另一位用户以 ``PRIVATE`` 登记并写过标签 / 备注；复活时若保留
    这些字段，等于把上一轮的私有信息转交给本次登记人。``source_*`` 同样重置
    为本次登记的值（没给就是 ``None``），不继承旧来源。
    """
    record.deleted_at = None
    record.owner_user_id = owner_user_id
    record.visibility = VISIBILITY_PROJECT
    record.tags = None
    record.note = None
    record.source_type = source_type
    record.source_id = source_id
    record.created_by = created_by or owner_user_id


async def upsert_compound_project_ref(
    db: AsyncSession,
    *,
    project_id: str,
    compound_id: str,
    owner_user_id: str,
    source_type: str | None = None,
    source_id: str | None = None,
    created_by: str | None = None,
    savepoint: bool = True,
) -> tuple[CompoundProjectRef, bool]:
    """把化合物登记进项目空间，返回 ``(record, created)``。

    唯一约束 ``(project_id, compound_id)`` 是并发兜底：先查后插，flush 撞唯一
    键时用 ``SAVEPOINT`` 只回滚这一小段，再回读对手写入的行——绝不能
    ``db.rollback()`` 把外层请求已写好的分子 / 候选物 / 版本行一起回滚。

    ``savepoint=False`` 供批量导入使用：调用方已把整行包在 SAVEPOINT 里，
    再套一层会让 5 万行导入多维护 5 万个保存点；冲突仍由外层 SAVEPOINT 兜底。
    软删除的引用被重新登记时复活原行（保持 ``(project_id, compound_id)``
    唯一），所有者更新为本次登记人。
    """
    normalized_owner = str(owner_user_id)
    existing = await db.scalar(
        select(CompoundProjectRef).where(
            CompoundProjectRef.project_id == project_id,
            CompoundProjectRef.compound_id == compound_id,
        )
    )
    if existing is not None:
        if existing.deleted_at is None:
            return existing, False
        _reset_ref_for_revival(
            existing,
            owner_user_id=normalized_owner,
            source_type=source_type,
            source_id=source_id,
            created_by=created_by,
        )
        await db.flush()
        return existing, True

    record = CompoundProjectRef(
        ref_id=generate_compound_project_ref_id(),
        project_id=project_id,
        compound_id=compound_id,
        owner_user_id=normalized_owner,
        source_type=source_type,
        source_id=source_id,
        created_by=created_by or normalized_owner,
    )
    if not savepoint:
        db.add(record)
        await db.flush()
        return record, True

    try:
        async with db.begin_nested():
            db.add(record)
            await db.flush()
    except IntegrityError as exc:
        _expunge_if_present(db, record)
        if not is_unique_violation_error(exc):
            raise
        existing = await db.scalar(
            select(CompoundProjectRef).where(
                CompoundProjectRef.project_id == project_id,
                CompoundProjectRef.compound_id == compound_id,
            )
        )
        if existing is None:
            raise ConflictException("化合物项目引用并发写入冲突，请重试") from exc
        if existing.deleted_at is not None:
            _reset_ref_for_revival(
                existing,
                owner_user_id=normalized_owner,
                source_type=source_type,
                source_id=source_id,
                created_by=created_by,
            )
            await db.flush()
            return existing, True
        return existing, False
    return record, True


async def list_compound_refs(
    db: AsyncSession,
    *,
    project_id: str,
    user: User,
    page: int = 1,
    page_size: int = 20,
    visibility: str | None = None,
    include_deleted: bool = False,
) -> tuple[list[CompoundProjectRef], int]:
    await load_project_membership(
        db, project_id=project_id, user_id=_user_id(user)
    )
    if visibility is not None and visibility not in COMPOUND_REF_VISIBILITIES:
        raise ValidationException(f"不支持的可见范围: {visibility}")

    conditions: list[Any] = [CompoundProjectRef.project_id == project_id]
    if not include_deleted:
        conditions.append(CompoundProjectRef.deleted_at.is_(None))
    if visibility is not None:
        conditions.append(CompoundProjectRef.visibility == visibility)
    private_condition = _private_ref_condition(user)
    if private_condition is not None:
        conditions.append(private_condition)

    total = await db.scalar(
        select(func.count())
        .select_from(CompoundProjectRef)
        .where(*conditions)
    )
    result = await db.execute(
        select(CompoundProjectRef)
        .where(*conditions)
        .order_by(
            CompoundProjectRef.created_at.desc(),
            CompoundProjectRef.ref_id.desc(),
        )
        .offset((page - 1) * page_size)
        .limit(page_size)
    )
    return list(result.scalars().all()), int(total or 0)


async def load_compound_ref(
    db: AsyncSession, *, project_id: str, ref_id: str
) -> CompoundProjectRef:
    record = await db.scalar(
        select(CompoundProjectRef).where(
            CompoundProjectRef.ref_id == ref_id,
            CompoundProjectRef.project_id == project_id,
            CompoundProjectRef.deleted_at.is_(None),
        )
    )
    if record is None:
        raise NotFoundException("化合物项目引用不存在")
    return record


def _require_ref_write_access(
    record: CompoundProjectRef,
    *,
    user: User,
    membership: ProjectMember | None,
) -> None:
    """引用所有者或项目 owner 可写；平台管理员旁路。"""
    if is_admin(user):
        return
    if str(record.owner_user_id) == _user_id(user):
        return
    if membership is not None and membership.role == "owner":
        return
    raise ForbiddenException("没有修改此化合物引用的权限")


async def update_compound_ref(
    db: AsyncSession,
    *,
    project_id: str,
    ref_id: str,
    data: CompoundProjectRefUpdate,
    user: User,
) -> CompoundProjectRef:
    _, membership = await load_project_membership(
        db, project_id=project_id, user_id=_user_id(user)
    )
    async with db.begin_nested():
        await _lock_projects(db, {project_id})
        record = await load_compound_ref(db, project_id=project_id, ref_id=ref_id)
        _require_ref_not_foreign_private(record, user=user)
        _require_ref_write_access(record, user=user, membership=membership)
        updates = data.model_dump(exclude_unset=True)
        for field, value in updates.items():
            setattr(record, field, value)
        await db.flush()
    return record


async def soft_delete_compound_ref(
    db: AsyncSession,
    *,
    project_id: str,
    ref_id: str,
    user: User,
) -> CompoundProjectRef:
    _, membership = await load_project_membership(
        db, project_id=project_id, user_id=_user_id(user)
    )
    async with db.begin_nested():
        await _lock_projects(db, {project_id})
        record = await load_compound_ref(db, project_id=project_id, ref_id=ref_id)
        _require_ref_not_foreign_private(record, user=user)
        _require_ref_write_access(record, user=user, membership=membership)
        record.deleted_at = utcnow()
        await db.flush()
    return record


async def project_compound_visibility_conditions(
    db: AsyncSession,
    *,
    project_id: str,
    user: User,
) -> list[Any]:
    """项目化合物列表的可见性条件（供 ``compounds`` API 拼进 WHERE）。

    可见集合 = 任一项目成员的「候选物引用」∪ 项目空间引用（``PRIVATE`` 仅
    引用所有者可见）∪ 目标项目收到的有效 ``COMPOUND`` 授权。三者用相关
    ``EXISTS`` 表达并集，避免在可能为 CLOB 的列上做 ``SELECT DISTINCT``。
    """
    await load_project_membership(
        db, project_id=project_id, user_id=_user_id(user)
    )
    now = utcnow()

    candidate_conditions: list[Any] = [
        Candidate.project_id == project_id,
        Candidate.compound_id == Compound.id,
    ]
    if not is_admin(user):
        # 候选物引用不能绕过别人登记的 PRIVATE 引用：引用改成私有后，本地
        # 项目列表对其他人（含项目 owner）立即隐藏，直到引用所有者改回。
        foreign_private_ref = exists(
            select(CompoundProjectRef.ref_id)
            .where(
                CompoundProjectRef.project_id == project_id,
                CompoundProjectRef.compound_id == Compound.id,
                CompoundProjectRef.deleted_at.is_(None),
                CompoundProjectRef.visibility == VISIBILITY_PRIVATE,
                CompoundProjectRef.owner_user_id != _user_id(user),
            )
            .correlate(Compound)
        )
        candidate_conditions.append(~foreign_private_ref)
    candidate_exists = exists(
        select(Candidate.id)
        .where(*candidate_conditions)
        .correlate(Compound)
    )
    ref_conditions = [
        CompoundProjectRef.project_id == project_id,
        CompoundProjectRef.compound_id == Compound.id,
        CompoundProjectRef.deleted_at.is_(None),
    ]
    private_condition = _private_ref_condition(user)
    if private_condition is not None:
        ref_conditions.append(private_condition)
    ref_exists = exists(
        select(CompoundProjectRef.ref_id)
        .where(*ref_conditions)
        .correlate(Compound)
    )
    grant_exists = exists(
        select(ProjectDataGrant.grant_id)
        .where(
            ProjectDataGrant.target_project_id == project_id,
            ProjectDataGrant.resource_type == RESOURCE_TYPE_COMPOUND,
            ProjectDataGrant.resource_id == Compound.id,
            ProjectDataGrant.status == GRANT_STATUS_ACTIVE,
            ProjectDataGrant.permission_type.in_(_GRANT_READ_PERMISSIONS),
            or_(
                ProjectDataGrant.expires_at.is_(None),
                ProjectDataGrant.expires_at > now,
            ),
            source_compound_exposure_condition(
                source_project_id=ProjectDataGrant.source_project_id,
                compound_id=Compound.id,
                correlate=(ProjectDataGrant, Compound),
            ),
        )
        .correlate(Compound)
    )
    return [or_(candidate_exists, ref_exists, grant_exists)]


__all__ = [
    "GRANT_DIRECTIONS",
    "WRITE_ROLES",
    "READ_ROLES",
    "effective_status",
    "create_data_grant",
    "list_data_grants",
    "revoke_data_grant",
    "has_active_grant",
    "source_compound_exposure_condition",
    "upsert_compound_project_ref",
    "list_compound_refs",
    "load_compound_ref",
    "update_compound_ref",
    "soft_delete_compound_ref",
    "project_compound_visibility_conditions",
    "serialize_grant",
    "serialize_compound_ref",
]
