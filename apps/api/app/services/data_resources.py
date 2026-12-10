"""Professional data resource catalog service (DATA-04 / H-02 / D-06).

本模块承载资源目录的全部领域用例，API 层只负责 HTTP 语义：

- 资源 CRUD 与软删除（DATA-04-1 / DATA-04-2）；
- 乐观锁更新（``version`` 不匹配 -> 409）；
- ``resource_code`` 唯一冲突 -> 409，靠
  :func:`app.database.errors.is_unique_violation_error` 区分驱动错误
  （PostgreSQL ``23505`` / SQLite ``UNIQUE constraint failed`` / DM8 ``-6602``）；
- 资源与项目/靶点/候选物/化合物/数据集的关联（DATA-04-3、DATA-04-4）；
- 可见性：普通用户可见 ``PLATFORM`` 资源、自己创建的资源，以及被自己所属
  项目引用的 ``PROJECT`` 资源；``PRIVATE`` 资源只有创建人或管理员可见，
  **不会**通过项目关联泄漏给其他成员；平台管理员可见全部。

权限口径：
- 创建：任意已认证用户；
- 修改/软删除：平台管理员或资源创建人；
- 绑定/解绑项目级关联：必须是目标项目的 owner/editor（复用
  :func:`app.services.project_access.require_project_role`）；
- 项目资源列表/项目内关联列表：项目成员即可读（复用
  :func:`app.services.project_access.load_project_membership`）。
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from sqlalchemy import and_, func, or_, select
from sqlalchemy import update as sa_update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.common.exceptions import (
    ConflictException,
    ForbiddenException,
    NotFoundException,
    ValidationException,
)
from app.common.search import LIKE_ESCAPE, like_pattern
from app.common.time import isoformat_utc, utcnow
from app.database.errors import is_unique_violation_error
from app.models.compounds import Candidate, Compound
from app.models.data_resources import (
    REF_TYPE_CANDIDATE,
    REF_TYPE_COMPOUND,
    REF_TYPE_DATASET,
    REF_TYPE_PROJECT,
    REF_TYPE_TARGET,
    RESOURCE_VISIBILITY_PLATFORM,
    RESOURCE_VISIBILITY_PROJECT,
    DataResource,
    DataResourceRef,
    generate_resource_id,
    generate_resource_ref_id,
)
from app.models.projects import Project, ProjectMember
from app.models.targets import Target
from app.models.uploads import Dataset
from app.models.users import User, UserRole
from app.schemas.data_resources import (
    DataResourceCreate,
    DataResourceRefCreate,
    DataResourceUpdate,
)
from app.services.project_access import load_project_membership, require_project_role

WRITE_ROLES = ("owner", "editor")


# ---------------------------------------------------------------------------
# Permission helpers
# ---------------------------------------------------------------------------


def is_admin(user: Any) -> bool:
    """平台管理员判定：只有 ``admin`` 角色可越过资源归属/项目成员限制。"""
    return getattr(user, "role", None) == UserRole.ADMIN.value


def _user_id(user: Any) -> str | None:
    value = getattr(user, "id", None)
    return str(value) if value is not None else None


def _expunge_if_present(db: AsyncSession, instance: Any) -> None:
    """SAVEPOINT 回滚后把失败的 ORM 实例从 session 摘掉。

    ``begin_nested()`` 回滚只撤销库内写入，失败对象可能仍挂在 session 的
    new/pending 集合里；不摘掉它，后续 flush/commit 会把同一条坏数据再插一遍。
    """
    if instance in db:
        db.expunge(instance)


def _visible_condition(user: Any):
    """返回普通用户的资源可见性条件；管理员返回 ``None``（不加限制）。

    规则（DATA-04 可见性口径）：

    - ``PLATFORM``：所有已认证用户可见；
    - ``PROJECT``：仅当资源被调用者所属项目引用时可见；
    - ``PRIVATE``：**只有创建人或管理员可见**，即使资源被管理员绑定到某个
      项目，也不能通过 ``data_resource_ref`` 泄漏给其他项目成员。
    """
    if is_admin(user):
        return None
    user_id = _user_id(user)
    if user_id is None:
        # 没有身份时只能看到平台级资源。
        return DataResource.visibility == RESOURCE_VISIBILITY_PLATFORM

    member_projects = select(ProjectMember.project_id).where(
        ProjectMember.user_id == user_id
    )
    project_shared_resource_ids = select(DataResourceRef.resource_id).where(
        DataResourceRef.project_id.in_(member_projects)
    )
    return or_(
        DataResource.visibility == RESOURCE_VISIBILITY_PLATFORM,
        DataResource.created_by == user_id,
        and_(
            DataResource.visibility == RESOURCE_VISIBILITY_PROJECT,
            DataResource.resource_id.in_(project_shared_resource_ids),
        ),
    )


def require_resource_bindable(resource: DataResource, user: Any) -> None:
    """校验资源能否被绑定到项目（跨项目再分享的收口）。

    - 管理员与资源创建人可绑定任意资源；
    - 普通用户只能绑定 ``PLATFORM`` 资源；``PROJECT`` / ``PRIVATE`` 资源
      只属于其创建人，不能被其他项目成员二次分享到别的项目。
    """
    if is_admin(user):
        return
    if resource.created_by and resource.created_by == _user_id(user):
        return
    if resource.visibility == RESOURCE_VISIBILITY_PLATFORM:
        return
    raise ForbiddenException("没有将该数据资源绑定到项目的权限")


def require_resource_manage(resource: DataResource, user: Any) -> None:
    """修改/删除资源需要管理员或创建人身份。"""
    if is_admin(user):
        return
    if resource.created_by and resource.created_by == _user_id(user):
        return
    raise ForbiddenException("没有修改该数据资源的权限")


async def _require_project_write_access(
    db: AsyncSession, *, project_id: str, user: Any
) -> None:
    await require_project_role(
        db,
        project_id=project_id,
        user=user,
        allowed_roles=WRITE_ROLES,
    )


# ---------------------------------------------------------------------------
# Serialization
# ---------------------------------------------------------------------------


def serialize_resource(
    resource: DataResource, *, refs: Sequence[DataResourceRef] | None = None
) -> dict[str, Any]:
    data = {
        "resource_id": resource.resource_id,
        "resource_code": resource.resource_code,
        "resource_name": resource.resource_name,
        "resource_type": resource.resource_type,
        "source_org": resource.source_org,
        "source_url": resource.source_url,
        "description": resource.description,
        "resource_version": resource.resource_version,
        "update_status": resource.update_status,
        "update_frequency": resource.update_frequency,
        "scope_description": resource.scope_description,
        "usage_restriction": resource.usage_restriction,
        "license_note": resource.license_note,
        "visibility": resource.visibility,
        "status": resource.status,
        "created_at": isoformat_utc(resource.created_at),
        "updated_at": isoformat_utc(resource.updated_at),
        "created_by": resource.created_by,
        "deleted_at": isoformat_utc(resource.deleted_at),
        "version": resource.version,
    }
    if refs is not None:
        data["refs"] = [serialize_ref(ref) for ref in refs]
    return data


def serialize_ref(ref: DataResourceRef) -> dict[str, Any]:
    return {
        "resource_ref_id": ref.resource_ref_id,
        "resource_id": ref.resource_id,
        "ref_type": ref.ref_type,
        "ref_id": ref.ref_id,
        "project_id": ref.project_id,
        "usage_note": ref.usage_note,
        "created_by": ref.created_by,
        "created_at": isoformat_utc(ref.created_at),
    }


# ---------------------------------------------------------------------------
# Loading / access
# ---------------------------------------------------------------------------


async def load_resource(
    db: AsyncSession,
    resource_id: str,
    *,
    user: Any = None,
    include_deleted: bool = False,
    populate_existing: bool = False,
) -> DataResource:
    """按主键加载资源。

    - 默认过滤软删除行（``deleted_at IS NULL``），软删除后对客户端表现为 404；
    - 传 ``user`` 时同时校验可见性：不可见的资源同样返回 404，避免通过
      404/403 差异探测资源是否存在。
    """
    conditions = [DataResource.resource_id == resource_id]
    if not include_deleted:
        conditions.append(DataResource.deleted_at.is_(None))
    if user is not None:
        visible = _visible_condition(user)
        if visible is not None:
            conditions.append(visible)

    statement = select(DataResource).where(*conditions)
    if populate_existing:
        statement = statement.execution_options(populate_existing=True)
    result = await db.execute(statement)
    resource = result.scalar_one_or_none()
    if resource is None:
        raise NotFoundException("数据资源不存在")
    return resource


async def _load_ref(db: AsyncSession, resource_ref_id: str) -> DataResourceRef:
    ref = await db.get(DataResourceRef, resource_ref_id)
    if ref is None:
        raise NotFoundException("数据资源关联不存在")
    return ref


# ---------------------------------------------------------------------------
# Resource CRUD
# ---------------------------------------------------------------------------


async def create_resource(
    db: AsyncSession, *, data: DataResourceCreate, user: User
) -> DataResource:
    """新建资源；``resource_code`` 冲突返回 409。

    插入放在 SAVEPOINT（``begin_nested``）里：唯一约束冲突只回滚这一条插入，
    外层事务保持可用；随后再按 ``resource_code`` 复核冲突行确实存在，避免把
    NOT NULL / CHECK 等无关约束错误误报成 409。
    """
    resource = DataResource(
        resource_id=generate_resource_id(),
        created_by=_user_id(user),
        **data.model_dump(),
    )
    try:
        async with db.begin_nested():
            db.add(resource)
            await db.flush()
    except IntegrityError as exc:
        _expunge_if_present(db, resource)
        if not is_unique_violation_error(exc):
            raise
        existing = await db.scalar(
            select(DataResource.resource_id).where(
                DataResource.resource_code == data.resource_code
            )
        )
        if existing is None:
            raise
        raise ConflictException(
            "资源编码已存在",
            detail={"resource_code": data.resource_code},
        ) from exc
    await db.commit()
    await db.refresh(resource)
    return resource


async def list_resources(
    db: AsyncSession,
    *,
    user: User,
    page: int = 1,
    page_size: int = 20,
    resource_type: str | None = None,
    keyword: str | None = None,
    status: str | None = None,
    update_status: str | None = None,
    visibility: str | None = None,
) -> tuple[list[DataResource], int]:
    conditions: list[Any] = [DataResource.deleted_at.is_(None)]
    visible = _visible_condition(user)
    if visible is not None:
        conditions.append(visible)
    if resource_type:
        conditions.append(DataResource.resource_type == resource_type)
    if status:
        conditions.append(DataResource.status == status)
    if update_status:
        conditions.append(DataResource.update_status == update_status)
    if visibility:
        conditions.append(DataResource.visibility == visibility)
    if keyword:
        pattern = like_pattern(keyword)
        conditions.append(
            or_(
                DataResource.resource_name.ilike(pattern, escape=LIKE_ESCAPE),
                DataResource.resource_code.ilike(pattern, escape=LIKE_ESCAPE),
                DataResource.source_org.ilike(pattern, escape=LIKE_ESCAPE),
                DataResource.description.ilike(pattern, escape=LIKE_ESCAPE),
            )
        )

    total = await db.scalar(
        select(func.count()).select_from(DataResource).where(*conditions)
    )
    result = await db.execute(
        select(DataResource)
        .where(*conditions)
        .order_by(DataResource.created_at.desc(), DataResource.resource_id.desc())
        .offset((page - 1) * page_size)
        .limit(page_size)
    )
    return list(result.scalars().all()), int(total or 0)


async def get_resource(
    db: AsyncSession, *, resource_id: str, user: User
) -> DataResource:
    return await load_resource(db, resource_id, user=user)


async def update_resource(
    db: AsyncSession,
    *,
    resource_id: str,
    data: DataResourceUpdate,
    user: User,
) -> DataResource:
    """乐观锁部分更新。

    ``data.version`` 是客户端读到的版本号；更新语句带 ``WHERE version = :expected``
    做条件更新，避免「先读后写」之间被其他请求插入修改。``rowcount == 0``
    表示版本已被其他请求推进，统一返回 409。
    """
    resource = await load_resource(db, resource_id, user=user)
    require_resource_manage(resource, user)

    expected_version = data.version
    if resource.version != expected_version:
        raise ConflictException(
            "数据资源已被其他用户更新，请刷新后重试",
            detail={"current_version": resource.version},
        )

    payload = data.model_dump(exclude_unset=True, exclude={"version"})
    values = dict(payload)
    values["version"] = expected_version + 1
    values["updated_at"] = utcnow()

    result = await db.execute(
        sa_update(DataResource)
        .where(
            DataResource.resource_id == resource_id,
            DataResource.version == expected_version,
            DataResource.deleted_at.is_(None),
        )
        .values(**values)
        .execution_options(synchronize_session=False)
    )
    if result.rowcount != 1:
        await db.rollback()
        current_version = await db.scalar(
            select(DataResource.version).where(
                DataResource.resource_id == resource_id,
                DataResource.deleted_at.is_(None),
            )
        )
        if current_version is None:
            raise NotFoundException("数据资源不存在")
        raise ConflictException(
            "数据资源已被其他用户更新，请刷新后重试",
            detail={"current_version": int(current_version)},
        )

    await db.commit()
    return await load_resource(
        db, resource_id, user=user, populate_existing=True
    )


async def soft_delete_resource(
    db: AsyncSession, *, resource_id: str, user: User
) -> DataResource:
    """软删除：写 ``deleted_at`` 并推进版本号，不物理删除关联行。"""
    resource = await load_resource(db, resource_id, user=user)
    require_resource_manage(resource, user)
    resource.deleted_at = utcnow()
    resource.version = (resource.version or 1) + 1
    await db.commit()
    return resource


# ---------------------------------------------------------------------------
# Resource refs
# ---------------------------------------------------------------------------


async def _require_ref_target(
    db: AsyncSession, *, data: DataResourceRefCreate, project_id: str
) -> None:
    """校验客户端提交的 ``ref_id`` 真实存在且属于声明项目。

    不能盲信客户端传入的 ``ref_id``/``project_id``：否则可以把资源绑定到
    任意越权对象上，或借 404/409 差异探测其他项目的对象是否存在。

    - ``TARGET`` / ``CANDIDATE`` / ``DATASET``：对象必须存在且
      ``obj.project_id == project_id``；
    - ``COMPOUND``：化合物是平台级去重主表（无 ``project_id``），只校验存在；
      项目归属由前面的 ``require_project_role`` 保证调用者对该项目有写权限；
    - ``PROJECT``：``require_project_role`` 已校验项目存在与访问权限。
    """
    if data.ref_type == REF_TYPE_PROJECT:
        return

    if data.ref_type == REF_TYPE_TARGET:
        target = await db.get(Target, data.ref_id)
        if target is None or target.project_id != project_id:
            raise NotFoundException("关联对象不存在或不属于该项目")
        return

    if data.ref_type == REF_TYPE_CANDIDATE:
        candidate = await db.get(Candidate, data.ref_id)
        if candidate is None or candidate.project_id != project_id:
            raise NotFoundException("关联对象不存在或不属于该项目")
        return

    if data.ref_type == REF_TYPE_DATASET:
        dataset = await db.get(Dataset, data.ref_id)
        if dataset is None or dataset.project_id != project_id:
            raise NotFoundException("关联对象不存在或不属于该项目")
        return

    if data.ref_type == REF_TYPE_COMPOUND:
        compound = await db.get(Compound, data.ref_id)
        if compound is None:
            raise NotFoundException("关联对象不存在")
        return

    raise ValidationException("不支持的关联对象类型")


async def create_ref(
    db: AsyncSession,
    *,
    resource_id: str,
    data: DataResourceRefCreate,
    user: User,
) -> DataResourceRef:
    """绑定资源到项目/靶点/候选物/化合物/数据集。

    资源可见性、可绑定性、项目写权限与关联对象归属全部在 SAVEPOINT 内、
    拿到 ``DataResource`` 行锁之后判定：并发修改 ``visibility`` 不能抢先提交
    一个随后变成越权的绑定。
    """
    project_id = data.project_id
    if data.ref_type == REF_TYPE_PROJECT:
        project_id = data.ref_id
    if not project_id:
        raise ValidationException("非项目级关联必须指定 project_id")

    ref = DataResourceRef(
        resource_ref_id=generate_resource_ref_id(),
        resource_id=resource_id,
        ref_type=data.ref_type,
        ref_id=data.ref_id,
        project_id=project_id,
        usage_note=data.usage_note,
        created_by=_user_id(user),
    )
    try:
        async with db.begin_nested():
            # 锁行后再授权：可见性/可绑定性必须基于锁内读到的最新 visibility，
            # 不能基于锁前的快照；同时顺带复核资源未被并发软删除。
            locked_conditions: list[Any] = [
                DataResource.resource_id == resource_id,
                DataResource.deleted_at.is_(None),
            ]
            visible = _visible_condition(user)
            if visible is not None:
                locked_conditions.append(visible)
            resource = await db.scalar(
                select(DataResource)
                .where(*locked_conditions)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
            if resource is None:
                raise NotFoundException("数据资源不存在")
            require_resource_bindable(resource, user)
            # 与项目删除串行化：``delete_project`` 会在清理 ``data_resource_ref``
            # 之前先锁同一个 ``projects`` 行。顺序固定为「资源行 -> 项目行」，
            # 删除路径只锁项目行、不碰资源行，因此不会形成死锁环。
            if (
                await db.scalar(
                    select(Project.id)
                    .where(Project.id == project_id)
                    .with_for_update()
                )
                is None
            ):
                raise NotFoundException("研究项目不存在")
            await _require_project_write_access(
                db, project_id=project_id, user=user
            )
            await _require_ref_target(db, data=data, project_id=project_id)
            db.add(ref)
            await db.flush()
    except IntegrityError as exc:
        _expunge_if_present(db, ref)
        if not is_unique_violation_error(exc):
            raise
        existing = await db.scalar(
            select(DataResourceRef.resource_ref_id).where(
                DataResourceRef.resource_id == resource_id,
                DataResourceRef.ref_type == data.ref_type,
                DataResourceRef.ref_id == data.ref_id,
            )
        )
        if existing is None:
            raise
        raise ConflictException(
            "该资源已绑定到同一对象",
            detail={
                "resource_id": resource_id,
                "ref_type": data.ref_type,
                "ref_id": data.ref_id,
            },
        ) from exc
    await db.commit()
    await db.refresh(ref)
    return ref


async def list_refs(
    db: AsyncSession,
    *,
    resource_id: str,
    user: User,
    project_id: str | None = None,
) -> list[DataResourceRef]:
    """列出调用者可见的资源关联。

    普通用户只看到「当前仍是项目成员」的项目关联，或不属于任何项目的、
    自己创建的关联；管理员看到全部。撤销项目成员后不能再凭 ``created_by``
    看到该项目的历史关联。
    """
    await load_resource(db, resource_id, user=user)

    if project_id and not is_admin(user):
        # 显式按项目过滤时先校验当前成员身份；非成员/项目不存在统一 404。
        await load_project_membership(
            db, project_id=project_id, user_id=_user_id(user)
        )

    conditions: list[Any] = [DataResourceRef.resource_id == resource_id]
    if project_id:
        conditions.append(DataResourceRef.project_id == project_id)
    if not is_admin(user):
        user_id = _user_id(user)
        member_projects = select(ProjectMember.project_id).where(
            ProjectMember.user_id == user_id
        )
        conditions.append(
            or_(
                DataResourceRef.project_id.in_(member_projects),
                and_(
                    DataResourceRef.project_id.is_(None),
                    DataResourceRef.created_by == user_id,
                ),
            )
        )

    result = await db.execute(
        select(DataResourceRef)
        .where(*conditions)
        .order_by(
            DataResourceRef.created_at.desc(),
            DataResourceRef.resource_ref_id.desc(),
        )
    )
    return list(result.scalars().all())


async def delete_ref(
    db: AsyncSession,
    *,
    resource_id: str,
    resource_ref_id: str,
    user: User,
) -> None:
    """解绑。项目级关联要求项目 owner/editor；无项目归属的关联要求创建人。"""
    await load_resource(db, resource_id, user=user)
    ref = await _load_ref(db, resource_ref_id)
    if ref.resource_id != resource_id:
        raise NotFoundException("数据资源关联不存在")

    if not is_admin(user):
        if ref.project_id:
            await _require_project_write_access(
                db, project_id=ref.project_id, user=user
            )
        elif ref.created_by != _user_id(user):
            raise ForbiddenException("没有删除该数据资源关联的权限")

    await db.delete(ref)
    await db.commit()


# ---------------------------------------------------------------------------
# Project-scoped queries
# ---------------------------------------------------------------------------


async def list_project_resources(
    db: AsyncSession,
    *,
    project_id: str,
    user: User,
    page: int = 1,
    page_size: int = 20,
    resource_type: str | None = None,
    keyword: str | None = None,
    status: str | None = None,
    update_status: str | None = None,
    visibility: str | None = None,
) -> tuple[list[DataResource], int]:
    """列出绑定到指定项目、且调用者是项目成员的资源。

    用 ``EXISTS`` 关联代替 ``SELECT DISTINCT``：达梦 DM8 默认不允许对
    ``CLOB``（``description`` / ``scope_description`` / ``usage_restriction``）
    做 ``DISTINCT``，而 ``EXISTS`` 在 PostgreSQL / DM8 / SQLite 上语义一致。
    """
    await load_project_membership(db, project_id=project_id, user_id=_user_id(user))

    conditions: list[Any] = [DataResource.deleted_at.is_(None)]
    visible = _visible_condition(user)
    if visible is not None:
        # 私有资源只对创建人/管理员可见：即便被管理员绑定到项目，也不能
        # 通过项目资源列表泄漏给其他成员。
        conditions.append(visible)
    if resource_type:
        conditions.append(DataResource.resource_type == resource_type)
    if status:
        conditions.append(DataResource.status == status)
    if update_status:
        conditions.append(DataResource.update_status == update_status)
    if visibility:
        conditions.append(DataResource.visibility == visibility)
    if keyword:
        pattern = like_pattern(keyword)
        conditions.append(
            or_(
                DataResource.resource_name.ilike(pattern, escape=LIKE_ESCAPE),
                DataResource.resource_code.ilike(pattern, escape=LIKE_ESCAPE),
                DataResource.source_org.ilike(pattern, escape=LIKE_ESCAPE),
                DataResource.description.ilike(pattern, escape=LIKE_ESCAPE),
            )
        )

    conditions.append(
        select(DataResourceRef.resource_ref_id)
        .where(
            DataResourceRef.resource_id == DataResource.resource_id,
            DataResourceRef.project_id == project_id,
        )
        .correlate(DataResource)
        .exists()
    )

    total = await db.scalar(
        select(func.count()).select_from(DataResource).where(*conditions)
    )
    result = await db.execute(
        select(DataResource)
        .where(*conditions)
        .order_by(DataResource.created_at.desc(), DataResource.resource_id.desc())
        .offset((page - 1) * page_size)
        .limit(page_size)
    )
    return list(result.scalars().all()), int(total or 0)


__all__ = [
    "WRITE_ROLES",
    "is_admin",
    "require_resource_manage",
    "require_resource_bindable",
    "serialize_resource",
    "serialize_ref",
    "load_resource",
    "create_resource",
    "list_resources",
    "get_resource",
    "update_resource",
    "soft_delete_resource",
    "create_ref",
    "list_refs",
    "delete_ref",
    "list_project_resources",
]
