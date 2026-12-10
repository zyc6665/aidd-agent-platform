# apps/api/app/api/v1/files.py
"""文件管理API（本地存储版本）"""

import hashlib
import logging
import re
from pathlib import Path
from urllib.parse import quote
from fastapi import APIRouter, Depends, Form, HTTPException, UploadFile, File, Query, status
from fastapi.responses import FileResponse, StreamingResponse
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, func, case, or_
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import joinedload
from typing import Optional, List
from datetime import timedelta

from app.common.time import utcnow
from app.database.session import get_db
from app.models.users import User
from app.models.files import File as FileModel, FileSourceType
from app.models.projects import ProjectMember
from app.models.statistics import FileStatistics
from app.auth.dependencies import get_current_user, get_current_user_optional
from app.schemas.files import (
    FileResponse as FileSchema,
    FileUploadResponse,
    FileDownloadUrl,
)
from app.common.responses import paginated_response, success_response
from app.common.exceptions import (
    ConflictException,
    ForbiddenException,
    NotFoundException,
    PayloadTooLargeException,
    ValidationException,
)
from app.chemistry.conversion import convert_sdf_to_pdb_with_toolkit as _convert_sdf_to_pdb_with_toolkit
from app.config import settings
from app.logging.audit import AuditAction, AuditResult, get_audit_logger
from app.services.artifact_responses import content_disposition
from app.files.remote_access_tokens import (
    RemoteFileAccessTokenError,
    create_browser_file_access_token,
    validate_browser_file_access_token,
    validate_remote_file_access_token,
)
from app.files.file_records import (
    delete_stored_content,
    file_storage_path,
    is_file_usable,
    open_stored_stream,
)
from app.files.lifecycle_manager import collect_file_reference_sources
from app.files.upload_staging import stream_upload, validate_upload_content
from app.files.writer import store_file_bytes, store_file_path
from app.services.artifact_file_list import list_user_artifact_files
from app.services.rbac import require_project_write
from app.storage.factory import get_storage_backend

router = APIRouter()
logger = logging.getLogger(__name__)


def _audit_file_download(
    *,
    file: FileModel,
    current_user: Optional[User],
    remote_token_claims: Optional[dict],
) -> None:
    actor_id = current_user.id if current_user else "remote-token"
    get_audit_logger().log_file_operation(
        user_id=actor_id,
        action=AuditAction.FILE_DOWNLOAD,
        file_id=file.id,
        file_name=file.filename,
        result=AuditResult.SUCCESS,
        file_size=file.size_bytes,
        project_id=file.project_id,
        remote_token=remote_token_claims is not None,
    )


def _audit_file_download_denied(
    *,
    file: FileModel,
    current_user: Optional[User],
    remote_token: bool,
    reason: str,
) -> None:
    actor_id = current_user.id if current_user else "anonymous"
    get_audit_logger().log_file_operation(
        user_id=actor_id,
        action=AuditAction.FILE_DOWNLOAD,
        file_id=file.id,
        file_name=file.filename,
        result=AuditResult.DENIED,
        file_size=file.size_bytes,
        project_id=file.project_id,
        remote_token=remote_token,
        reason=reason,
    )


def _safe_converted_pdb_filename(filename: str | None) -> str:
    """根据上传文件名生成安全的 PDB 文件名。"""
    raw_name = Path(filename or "ligand.sdf").name
    stem = Path(raw_name).stem or "ligand"
    safe_stem = re.sub(r"[^A-Za-z0-9_.-]+", "_", stem).strip("._") or "ligand"
    return f"{safe_stem}.pdb"


@router.post("/upload", response_model=dict)
async def upload_file(
    file: UploadFile = File(...),
    is_public: bool = False,
    expires_hours: Optional[int] = None,
    project_id: Optional[str] = Form(None),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    """上传文件"""
    normalized_project_id = project_id.strip() if project_id and project_id.strip() else None
    if normalized_project_id is not None:
        # 项目写权限走统一 RBAC（editor/owner，admin 旁路）。非成员与项目不存在
        # 对外统一为 403，避免泄露项目是否存在；admin 仍按 404 区分。
        try:
            await require_project_write(
                db, project_id=normalized_project_id, user=current_user
            )
        except HTTPException as exc:
            if current_user.role == "admin":
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND, detail="项目不存在"
                ) from exc
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="无权向该项目上传文件",
            ) from exc
    max_size = settings.MAX_FILE_SIZE_MB * 1024 * 1024
    filename = Path(file.filename or "upload").name
    staged_path, file_size, sha256, header = await stream_upload(
        file,
        max_size=max_size,
    )

    try:
        validate_upload_content(filename, header)

        if normalized_project_id is not None:
            scope_filters = (FileModel.project_id == normalized_project_id,)
        else:
            scope_filters = (FileModel.project_id.is_(None), FileModel.owner_id == current_user.id)
        result = await db.execute(
            select(FileModel).where(
                FileModel.sha256 == sha256,
                *scope_filters,
                FileModel.deleted_at.is_(None),
                or_(FileModel.is_corrupted.is_(False), FileModel.is_corrupted.is_(None)),
                (FileModel.expires_at.is_(None)) |
                (FileModel.expires_at > utcnow()),
            ).order_by(
                case(
                    (FileModel.source_type == FileSourceType.UPLOAD.value, 0),
                    else_=1,
                ),
                FileModel.created_at.desc(),
                FileModel.updated_at.desc(),
                FileModel.id.desc(),
            ).limit(1)
        )
        existing_file = result.scalar_one_or_none()

        if existing_file:
            return success_response(
                data=FileUploadResponse(
                    id=existing_file.id,
                    filename=existing_file.filename,
                    size_bytes=existing_file.size_bytes,
                    content_type=existing_file.content_type,
                    sha256=existing_file.sha256
                ).model_dump(),
                message="文件已存在（去重）"
            )

        expires_at = utcnow() + timedelta(hours=expires_hours) if expires_hours else None
        file_record = await store_file_path(
            db,
            source_path=staged_path,
            filename=filename,
            content_type=file.content_type,
            source_type=FileSourceType.UPLOAD,
            owner_id=current_user.id,
            project_id=normalized_project_id,
            size_bytes=file_size,
            sha256=sha256,
            is_public=is_public,
            expires_at=expires_at,
        )

        await db.commit()
        await db.refresh(file_record)

        return success_response(
            data=FileUploadResponse(
                id=file_record.id,
                filename=file_record.filename,
                size_bytes=file_record.size_bytes,
                content_type=file_record.content_type,
                sha256=file_record.sha256
            ).model_dump(),
            message="上传成功"
        )
    finally:
        staged_path.unlink(missing_ok=True)


@router.get("", response_model=dict)
async def list_files(
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    source_type: Optional[str] = None,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    """获取文件列表"""
    query = select(FileModel).options(
        joinedload(FileModel.statistics)
    ).where(FileModel.owner_id == current_user.id)

    if source_type:
        query = query.where(FileModel.source_type == source_type)

    # 仅展示仍可使用的文件
    query = query.where(
        FileModel.deleted_at.is_(None),
        or_(FileModel.is_corrupted.is_(False), FileModel.is_corrupted.is_(None)),
        (FileModel.expires_at.is_(None)) |
        (FileModel.expires_at > utcnow())
    )

    # 计算总数
    count_query = select(func.count()).select_from(query.subquery())
    total_result = await db.execute(count_query)
    total = total_result.scalar()

    # 分页
    query = query.offset((page - 1) * page_size).limit(page_size)
    query = query.order_by(FileModel.created_at.desc())

    result = await db.execute(query)
    files = result.scalars().all()

    return paginated_response(
        items=[FileSchema.model_validate(f).model_dump() for f in files],
        total=total,
        page=page,
        page_size=page_size,
    )


@router.get("/artifacts", response_model=dict)
async def list_artifact_files(
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    search: Optional[str] = None,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """获取当前用户可复用的工具输出文件。"""
    result = await list_user_artifact_files(
        db,
        user_id=current_user.id,
        page=page,
        page_size=page_size,
        search=search,
    )
    return paginated_response(
        items=result.items,
        total=result.total,
        page=page,
        page_size=page_size,
    )


@router.post("/convert/sdf-to-pdb", response_model=dict)
async def convert_sdf_to_pdb(
    file: UploadFile = File(...),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """上传 SDF 并转换为 ligand PDB 文件。"""
    # P2 硬化：边读边累计，超过上限立即 413，避免先把整段文件读入内存再判断大小
    # （原实现 ``await file.read()`` 无上限地把请求体全部驻留内存，构成内存 DoS）。
    max_size = settings.MAX_FILE_SIZE_MB * 1024 * 1024
    chunks: list[bytes] = []
    total = 0
    while True:
        chunk = await file.read(1024 * 1024)
        if not chunk:
            break
        total += len(chunk)
        if total > max_size:
            raise PayloadTooLargeException(
                f"文件大小超过限制 ({settings.MAX_FILE_SIZE_MB}MB)"
            )
        chunks.append(chunk)
    file_content = b"".join(chunks)

    lower_name = (file.filename or "").lower()
    lower_type = (file.content_type or "").lower()
    if not lower_name.endswith(".sdf") and lower_type not in {
        "chemical/x-mdl-sdfile",
        "chemical/x-sdf",
        "application/sdf",
        "application/octet-stream",
    }:
        raise ValidationException("请上传 SDF 文件")

    pdb_text, converter = _convert_sdf_to_pdb_with_toolkit(file_content)
    output_filename = _safe_converted_pdb_filename(file.filename)
    output_content = pdb_text.encode("utf-8")
    sha256 = hashlib.sha256(output_content).hexdigest()
    file_record = await store_file_bytes(
        db,
        content=output_content,
        filename=output_filename,
        content_type="chemical/x-pdb",
        source_type=FileSourceType.UPLOAD,
        owner_id=current_user.id,
        sha256=sha256,
        file_meta={
            "original_name": output_filename,
            "converted_from": file.filename,
            "conversion": "sdf-to-pdb",
            "converter": converter,
        },
    )

    await db.commit()
    await db.refresh(file_record)

    return success_response(
        data=FileUploadResponse(
            id=file_record.id,
            filename=file_record.filename,
            size_bytes=file_record.size_bytes,
            content_type=file_record.content_type,
            sha256=file_record.sha256,
        ).model_dump(),
        message="SDF 已转换为 PDB"
    )


@router.get("/{file_id}", response_model=dict)
async def get_file_info(
    file_id: str,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    """获取文件信息"""
    result = await db.execute(
        select(FileModel).options(
            joinedload(FileModel.statistics)
        ).where(FileModel.id == file_id)
    )
    file = result.scalar_one_or_none()

    if not file:
        raise NotFoundException("文件不存在")

    # 权限检查
    if not await _user_can_access_file_record(db, file, current_user):
        raise ForbiddenException("无权访问此文件")

    if not is_file_usable(file):
        raise NotFoundException("文件不存在")

    return success_response(data=FileSchema.model_validate(file).model_dump())


async def _project_member_exists(
    db: AsyncSession, project_id: str, user_id: str
) -> bool:
    """判断用户是否为指定项目的成员（任意角色）。"""
    membership = await db.scalar(
        select(ProjectMember.id).where(
            ProjectMember.project_id == project_id,
            ProjectMember.user_id == user_id,
        )
    )
    return membership is not None


async def _user_can_access_file_record(
    db: AsyncSession, file: FileModel, user: User | None
) -> bool:
    """项目感知的文件读取/下载鉴权（单一权威入口）。

    - 公开文件：任何人可读（含匿名）。
    - admin：始终可读。
    - 项目文件（project_id 非空）：仅项目成员（任意角色）可读；owner 但已被移出
      项目的用户不再可读（broken access control 修复点）。
    - 非项目文件：保持 owner / admin 语义。
    """
    if file.is_public:
        return True
    if user is None:
        return False
    if user.role == "admin":
        return True
    if file.project_id:
        return await _project_member_exists(db, file.project_id, user.id)
    return file.owner_id == user.id


async def _user_can_manage_file_record(
    db: AsyncSession, file: FileModel, user: User | None
) -> bool:
    """项目感知的文件管理（删除）鉴权。

    - 匿名不可管理（即使是公开文件）。
    - admin：始终可管理。
    - 项目文件：仅项目写角色（editor/owner）可管理；viewer 只读，owner 但已非
      成员的不能删除。
    - 非项目文件：保持 owner / admin 语义。
    """
    if user is None:
        return False
    if user.role == "admin":
        return True
    if file.project_id:
        try:
            await require_project_write(
                db, project_id=file.project_id, user=user
            )
        except HTTPException:
            return False
        return True
    return file.owner_id == user.id


async def _user_can_access_download_file(
    db: AsyncSession, file: FileModel, user: User | None
) -> bool:
    """下载入口的项目感知鉴权，复用统一的文件读取规则。"""
    return await _user_can_access_file_record(db, file, user)


@router.get("/{file_id}/download")
async def download_file(
    file_id: str,
    token: Optional[str] = Query(default=None),
    current_user: Optional[User] = Depends(get_current_user_optional),
    db: AsyncSession = Depends(get_db)
):
    """下载文件（公开文件支持匿名访问）"""
    result = await db.execute(
        select(FileModel).options(
            joinedload(FileModel.statistics)
        ).where(FileModel.id == file_id)
    )
    file = result.scalar_one_or_none()

    if not file:
        raise NotFoundException("文件不存在")

    remote_token_claims = None
    browser_token_used = False
    if token:
        try:
            remote_token_claims = validate_remote_file_access_token(token, file_id=file_id)
        except RemoteFileAccessTokenError:
            try:
                # 浏览器下载令牌绑定具体用户，兑换时必须与当前请求者一致。
                if current_user is None:
                    raise RemoteFileAccessTokenError("浏览器文件下载令牌需要登录用户")
                remote_token_claims = validate_browser_file_access_token(
                    token, file_id=file_id, user_id=str(current_user.id)
                )
                browser_token_used = True
            except RemoteFileAccessTokenError as exc:
                _audit_file_download_denied(
                    file=file,
                    current_user=current_user,
                    remote_token=True,
                    reason="invalid_remote_token",
                )
                raise ForbiddenException(str(exc)) from exc

    # 权限检查：公开文件允许匿名访问。远程任务令牌由签发侧担保任务与文件的绑定，
    # 保持可用；浏览器下载令牌只用于证明 file_id 绑定与用户身份，仍需按当前身份
    # 做授权（项目文件认项目成员），不能因令牌有效就跳过项目成员校验。
    token_grants_access = remote_token_claims is not None and not browser_token_used
    if not file.is_public and not token_grants_access:
        if not current_user:
            _audit_file_download_denied(
                file=file,
                current_user=None,
                remote_token=False,
                reason="authentication_required",
            )
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="需要登录才能访问此文件"
            )
        if not await _user_can_access_download_file(db, file, current_user):
            _audit_file_download_denied(
                file=file,
                current_user=current_user,
                remote_token=browser_token_used,
                reason="forbidden",
            )
            raise ForbiddenException("无权下载此文件")

    if not is_file_usable(file):
        _audit_file_download_denied(
            file=file,
            current_user=current_user,
            remote_token=remote_token_claims is not None,
            reason="unusable",
        )
        raise NotFoundException("文件不存在")

    if file.storage_backend == "minio":
        storage = get_storage_backend("minio")
        # 以对象实际大小为准：数据库里的 size_bytes 可能落后于对象（重传或修复后），
        # 写错 Content-Length 会让客户端按旧长度截断或一直等待。
        stored = await storage.get_info(file.storage_path)
        if stored is None:
            raise NotFoundException("文件已被删除")
        # 轨迹/大产物可达数十 GB：按块转发，不能整文件读入内存。
        headers = {
            "Content-Disposition": content_disposition(file.filename),
            "Content-Length": str(stored.size),
        }
        response = StreamingResponse(
            open_stored_stream(file, storage),
            media_type=file.content_type,
            headers=headers,
        )
    else:
        file_path = file_storage_path(file)
        if not file_path.exists():
            raise NotFoundException("文件已被删除")
        response = FileResponse(
            path=str(file_path),
            filename=file.filename,
            media_type=file.content_type,
        )

    # 更新下载计数（通过statistics表）
    if not file.statistics:
        file.statistics = FileStatistics(file_id=file.id)
        db.add(file.statistics)
    # 处理None值
    if file.statistics.download_count is None:
        file.statistics.download_count = 0
    file.statistics.download_count += 1
    file.statistics.last_downloaded_at = utcnow()
    await db.commit()
    _audit_file_download(
        file=file,
        current_user=current_user,
        remote_token_claims=remote_token_claims,
    )

    return response


@router.get("/{file_id}/download-url", response_model=dict)
async def get_download_url(
    file_id: str,
    expires_in: int = Query(3600, ge=60, le=86400),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    """获取文件下载URL（本地存储直接返回下载接口）"""
    result = await db.execute(
        select(FileModel).options(
            joinedload(FileModel.statistics)
        ).where(FileModel.id == file_id)
    )
    file = result.scalar_one_or_none()

    if not file:
        raise NotFoundException("文件不存在")

    # 权限检查：与下载保持一致，项目文件必须校验项目成员（admin/public 例外），
    # 被移出项目的 owner 不能再凭 owner_id 取得下载 URL。
    if not await _user_can_access_file_record(db, file, current_user):
        raise ForbiddenException("无权访问此文件")
    if not is_file_usable(file):
        raise NotFoundException("文件不存在")

    token = create_browser_file_access_token(
        file_id=file_id,
        user_id=current_user.id,
        expires_in_seconds=expires_in,
    )
    download_url = f"/api/v1/files/{file_id}/download?token={quote(token)}"

    return success_response(
        data=FileDownloadUrl(
            url=download_url,
            expires_in=expires_in
        ).model_dump()
    )


# 引用判定会对每个 file_id 生成一个 ``OR ... LIKE``，id 越多 SQL 越长、绑定参数
# 越多；单次批删也按同样粒度封顶，避免超长语句。
MAX_BATCH_DELETE_FILES = 500


async def _referenced_sources(
    db: AsyncSession, files: List[FileModel]
) -> dict[str, List[str]]:
    """批量查询文件仍被哪些产物/任务引用（按 500 条分批，避免超长 SQL）。"""
    if not files:
        return {}
    file_ids = [str(file.id) for file in files]
    sources: dict[str, List[str]] = {}
    for start in range(0, len(file_ids), MAX_BATCH_DELETE_FILES):
        chunk = file_ids[start : start + MAX_BATCH_DELETE_FILES]
        chunk_sources = await collect_file_reference_sources(db, chunk)
        sources.update(
            {
                file_id: labels
                for file_id, labels in chunk_sources.items()
                if labels
            }
        )
    return sources


async def _delete_statistics_row(db: AsyncSession, file: FileModel) -> None:
    """先删 FileStatistics 再删 files 行。

    ``File.statistics`` 关系没有 ``cascade``，而 ``FileStatistics.file_id`` 既是
    主键又是外键；直接 ``db.delete(file)`` 会让 SQLAlchemy 尝试把子行外键置
    NULL，主键不允许为空而抛 AssertionError。这里显式删掉子行并 flush（让子行
    删除先落到数据库，便于调试时看清执行顺序），再卸载父对象上可能已加载的
    ``statistics`` 关系——反向验证表明 ``expire`` 必不可少：父行删除时会重新
    查询关系，只有卸载后才会发现已无子行可置空。
    （根治的 cascade 改动在 models/，属红区 Q-01b。）
    """
    statistics = await db.get(FileStatistics, file.id)
    if statistics is not None:
        await db.delete(statistics)
        await db.flush()
    db.expire(file, ["statistics"])


def _reference_conflict(file_id: str, labels: List[str], *, phase: str) -> ConflictException:
    """构造引用守卫的 409： ``phase`` 区分首次检查后并发写入的引用来源。"""
    return ConflictException(
        "文件仍被产物或任务引用，无法删除",
        detail={
            "file_id": file_id,
            "reference_sources": labels,
            "detected_at": phase,
        },
    )


async def _lock_file_row(
    db: AsyncSession, file_id: str, *, soft_deleted_only: bool = False
) -> Optional[FileModel]:
    """在同一事务里锁定 ``files`` 行，返回最新对象。

    ``FOR UPDATE`` 在 PostgreSQL 上会阻塞针对本行的 ``FOR KEY SHARE``（新增
    ``ArtifactVersionFile`` 外键时自动获取），因此从复查到删除提交之间不会再
    插入新的外键引用。SQLite 不支持行级锁，会忽略该子句；调用方的复查仍然生效。
    """
    statement = select(FileModel).where(FileModel.id == file_id)
    if soft_deleted_only:
        statement = statement.where(FileModel.deleted_at.is_not(None))
    result = await db.execute(statement.with_for_update())
    return result.scalar_one_or_none()


async def _lock_soft_deleted_file(
    db: AsyncSession, file_id: str
) -> Optional[FileModel]:
    """锁定已软删的 ``files`` 行（硬删阶段的入口）。"""
    return await _lock_file_row(db, file_id, soft_deleted_only=True)


async def _purge_soft_deleted_file(db: AsyncSession, file_id: str) -> str:
    """在行锁内复查引用，再清对象并硬删单个已软删文件。

    顺序固定为 **加锁 → 复查 → 删对象 → 删行**：复查命中时对象字节尚未动过，
    返回 409 与「文件仍被引用」的事实一致；一旦开始删对象就不可恢复，因此不会
    在删对象之后再复查并抛错。行锁一直持有到硬删提交，阻塞新增外键引用。

    返回 ``deleted`` / ``missing`` / ``storage_failed`` / ``row_failed``；
    引用在初检之后才出现时抛 :class:`ConflictException`，由调用方按场景处理。
    无论哪条失败路径，之前已提交的 ``deleted_at`` 都会保留，生命周期任务可重试。
    """
    file_record = await _lock_soft_deleted_file(db, file_id)
    if file_record is None:
        await db.rollback()
        return "missing"

    sources = await _referenced_sources(db, [file_record])
    labels = sources.get(str(file_record.id)) or []
    if labels:
        await db.rollback()
        raise _reference_conflict(file_id, labels, phase="before_object_delete")

    try:
        await delete_stored_content(file_record)
    except Exception as exc:  # noqa: BLE001 - 对象清理失败不阻塞用户删除
        await db.rollback()
        logger.error(
            "删除文件对象失败，保留软删记录待生命周期任务重试: file_id=%s 错误=%s",
            file_id,
            exc,
        )
        return "storage_failed"

    try:
        await _delete_statistics_row(db, file_record)
        await db.delete(file_record)
        await db.commit()
    except IntegrityError as exc:
        # 复查之后仍可能被外键引用抢先插入；此时绝不能把 500 或悬空引用抛给用户。
        # 回滚只丢掉本事务的硬删尝试，先前提交的软删状态原样保留。
        await db.rollback()
        logger.warning(
            "硬删文件遇到外键约束，保留软删记录: file_id=%s 错误=%s", file_id, exc
        )
        raise ConflictException(
            "文件在删除过程中被引用，已保留软删状态",
            detail={"file_id": file_id, "reason": "foreign_key_reference"},
        ) from exc
    except Exception as exc:  # noqa: BLE001 - 行删除失败时对象已清，保留软删待重试
        await db.rollback()
        logger.error(
            "删除文件行失败，保留软删记录: file_id=%s 错误=%s", file_id, exc
        )
        return "row_failed"

    return "deleted"


async def _purge_file_record(db: AsyncSession, file: FileModel) -> None:
    """按「加锁复查 → 软删落库 → 清对象 → 硬删行」的顺序删除单个文件。

    复查必须在软删提交之前：列表/下载都过滤 ``deleted_at IS NULL``，若先提交
    软删再返回 409，用户会看到「无法删除」但文件已不可见。这里在行锁内复查，
    命中时直接 rollback，``deleted_at`` 保持 NULL，零状态变更。

    复查通过后才提交软删（对象字节一旦删掉就不可恢复，软删必须先落库）。
    随后的硬删阶段复用 :func:`_purge_soft_deleted_file`：重新加锁、复查，
    并只在确认无人引用时清对象、删行。对象清理或行删除失败只记日志并保留
    软删行，接口仍按成功返回。
    """
    file_id = str(file.id)
    locked = await _lock_file_row(db, file_id)
    if locked is None:
        await db.rollback()
        raise NotFoundException("文件不存在")

    sources = await _referenced_sources(db, [locked])
    labels = sources.get(file_id) or []
    if labels:
        await db.rollback()
        raise _reference_conflict(file_id, labels, phase="before_soft_delete")

    locked.deleted_at = utcnow()
    await db.commit()

    await _purge_soft_deleted_file(db, file_id)


@router.delete("/{file_id}", response_model=dict)
async def delete_file(
    file_id: str,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    """删除文件"""
    result = await db.execute(
        select(FileModel).where(
            FileModel.id == file_id,
            FileModel.deleted_at.is_(None),
        )
    )
    file = result.scalar_one_or_none()

    if not file:
        raise NotFoundException("文件不存在")

    # 权限检查：项目文件需要项目成员（或 admin）才可删除；非项目文件保持 owner/admin。
    if not await _user_can_manage_file_record(db, file, current_user):
        raise ForbiddenException("无权删除此文件")

    # 引用守卫：仍被产物版本或任务输入/输出引用的文件不能物理删除，
    # 否则产物/任务会指向一个已经不存在的 blob。
    sources = await _referenced_sources(db, [file])
    if sources.get(str(file.id)):
        raise ConflictException(
            "文件仍被产物或任务引用，无法删除",
            detail={
                "file_id": str(file.id),
                "reference_sources": sources[str(file.id)],
            },
        )

    await _purge_file_record(db, file)

    return success_response(message="文件删除成功")


@router.post("/batch-delete", response_model=dict)
async def batch_delete_files(
    file_ids: List[str],
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    """批量删除文件"""
    deleted_count = 0
    failed_ids: List[str] = []

    # 上限按请求体原始条数判断：先去重再校验会让「501 个相同 ID」去重成 1 条
    # 绕过限制。超长 SQL / 过多绑定参数的风险来自请求规模，不是去重后的规模。
    if len(file_ids) > MAX_BATCH_DELETE_FILES:
        raise ValidationException(
            f"一次最多删除 {MAX_BATCH_DELETE_FILES} 个文件",
            detail={"max_batch_size": MAX_BATCH_DELETE_FILES},
        )

    unique_ids = list(dict.fromkeys(file_ids))
    if not unique_ids:
        return success_response(
            data={"deleted_count": 0, "failed_ids": []},
            message="成功删除 0 个文件",
        )

    result = await db.execute(
        select(FileModel).where(
            FileModel.id.in_(unique_ids),
            FileModel.deleted_at.is_(None),
        )
    )
    files = list(result.scalars().all())
    files_by_id = {str(file.id): file for file in files}

    eligible: List[FileModel] = []
    for file_id in unique_ids:
        file = files_by_id.get(file_id)
        if file is None:
            failed_ids.append(file_id)
            continue
        # 权限检查：项目文件需要项目成员（或 admin）才可删除。
        if not await _user_can_manage_file_record(db, file, current_user):
            failed_ids.append(file_id)
            continue
        eligible.append(file)

    # 被引用的文件不删，其余照常；被引用者记入 failed_ids，绝不留悬空对象。
    referenced = await _referenced_sources(db, eligible)
    deletable: List[FileModel] = []
    for file in eligible:
        if referenced.get(str(file.id)):
            failed_ids.append(str(file.id))
            continue
        deletable.append(file)

    # 先把整批软删标记一次性落库，再逐条在行锁内复查引用并清对象。
    # 初检之后才出现的引用会让该条记入 failed_ids，但软删状态保留，绝不悬空。
    for file in deletable:
        file.deleted_at = utcnow()
    if deletable:
        await db.commit()

    # 逐条独立提交：某一条失败（引用、统计行、外键等）只进 failed_ids，不能把
    # 其它已经清掉对象的行一起回滚，否则整批只剩软删、对象却已丢失。
    deletable_ids = [str(file.id) for file in deletable]
    deleted_count = 0
    for file_id in deletable_ids:
        try:
            outcome = await _purge_soft_deleted_file(db, file_id)
        except ConflictException as exc:
            failed_ids.append(file_id)
            logger.warning(
                "批量删除时文件被并发引用，保留软删: file_id=%s 错误=%s",
                file_id,
                exc,
            )
            continue
        except Exception as exc:  # noqa: BLE001 - 单条失败隔离，不整批回滚
            await db.rollback()
            failed_ids.append(file_id)
            logger.error("批量删除文件行失败: file_id=%s 错误=%s", file_id, exc)
            continue

        if outcome in {"deleted", "missing"}:
            # ``missing``：并发请求已删掉该行，对象已清或本就不在，按成功计。
            deleted_count += 1
        else:
            failed_ids.append(file_id)

    return success_response(
        data={
            "deleted_count": deleted_count,
            "failed_ids": failed_ids
        },
        message=f"成功删除 {deleted_count} 个文件"
    )
