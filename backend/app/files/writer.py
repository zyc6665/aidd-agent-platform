"""统一的本地文件写入模块。"""

from __future__ import annotations

import hashlib
import shutil
import uuid
from collections.abc import Mapping
from datetime import datetime
from pathlib import Path
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.files.storage_path import ensure_storage_dir, get_file_path, safe_storage_filename
from app.models.files import File as FileModel, FileSourceType
from app.config import settings
from app.storage.factory import get_storage_backend


async def store_file_bytes(
    db: AsyncSession,
    *,
    file_id: str | None = None,
    content: bytes,
    filename: str,
    content_type: str | None,
    source_type: str | FileSourceType,
    owner_id: str | None = None,
    project_id: str | None = None,
    file_meta: Mapping[str, Any] | None = None,
    size_bytes: int | None = None,
    sha256: str | None = None,
    is_public: bool = False,
    is_permanent: bool = False,
    expires_at: datetime | None = None,
) -> FileModel:
    """写入本地文件并创建或更新完整的 File 记录。

    显式传入 ``file_id`` 时按 id 先查后写（upsert）：同一 attempt 重投会落到
    同一个确定性 id，若该行已存在（并发同 attempt / 前一次已分事务提交），
    不能再 INSERT 一次让 ``flush`` 抛 ``IntegrityError``——那样异常分支会把
    刚写好的物理文件删掉，连带删掉本来正确的那一份。默认随机 id 时行为不变。
    """
    safe_filename = safe_storage_filename(filename)
    file_id = file_id or str(uuid.uuid4())
    storage_backend = settings.STORAGE_BACKEND
    object_key = f"inputs/files/{file_id}/{safe_filename}"
    storage_path = get_file_path(file_id, safe_filename)
    # 先查再写：existing 决定失败时要不要清理物理文件。已存在的行属于先前
    # 成功写入（可能是另一个事务/另一次并发重投），本次失败不能删它的文件。
    with db.no_autoflush:
        existing = await db.get(FileModel, file_id)

    try:
        if storage_backend == "minio":
            stored = await get_storage_backend("minio").upload(
                content,
                object_key,
                content_type,
            )
            persisted_path = stored.path
        else:
            ensure_storage_dir()
            storage_path.parent.mkdir(parents=True, exist_ok=True)
            storage_path.write_bytes(content)
            persisted_path = str(storage_path)
        file_record = existing if existing is not None else FileModel(id=file_id)
        file_record.project_id = project_id
        file_record.owner_id = owner_id
        file_record.filename = safe_filename
        file_record.content_type = content_type
        file_record.size_bytes = len(content) if size_bytes is None else size_bytes
        file_record.sha256 = sha256 or hashlib.sha256(content).hexdigest()
        file_record.storage_backend = storage_backend
        file_record.storage_path = persisted_path
        file_record.source_type = (
            source_type.value
            if isinstance(source_type, FileSourceType)
            else str(source_type)
        )
        file_record.is_public = is_public
        file_record.is_permanent = is_permanent
        file_record.expires_at = expires_at
        file_record.file_meta = dict(file_meta or {})
        if existing is None:
            db.add(file_record)
        await db.flush()
        return file_record
    except Exception:
        if existing is None:
            if storage_backend == "minio":
                await get_storage_backend("minio").delete(object_key)
            else:
                storage_path.unlink(missing_ok=True)
        raise


async def store_file_path(
    db: AsyncSession,
    *,
    source_path: Path,
    filename: str,
    content_type: str | None,
    source_type: str | FileSourceType,
    owner_id: str | None = None,
    project_id: str | None = None,
    file_meta: Mapping[str, Any] | None = None,
    size_bytes: int | None = None,
    sha256: str | None = None,
    is_public: bool = False,
    is_permanent: bool = False,
    expires_at: datetime | None = None,
) -> FileModel:
    """复制一个已存在文件并创建完整的 File 记录。"""
    source = Path(source_path)
    if not source.is_file():
        raise FileNotFoundError(source)

    if size_bytes is None or sha256 is None:
        digest = hashlib.sha256()
        measured_size = 0
        with source.open("rb") as file_handle:
            while chunk := file_handle.read(1024 * 1024):
                measured_size += len(chunk)
                digest.update(chunk)
        size_bytes = measured_size if size_bytes is None else size_bytes
        sha256 = digest.hexdigest() if sha256 is None else sha256

    safe_filename = safe_storage_filename(filename)
    file_id = str(uuid.uuid4())
    storage_backend = settings.STORAGE_BACKEND
    object_key = f"inputs/files/{file_id}/{safe_filename}"
    storage_path = get_file_path(file_id, safe_filename)

    try:
        if storage_backend == "minio":
            with source.open("rb") as source_stream:
                stored = await get_storage_backend("minio").upload_stream(
                    source_stream,
                    object_key,
                    int(size_bytes),
                    content_type,
                )
            persisted_path = stored.path
        else:
            ensure_storage_dir()
            storage_path.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, storage_path)
            persisted_path = str(storage_path)
        file_record = FileModel(
            id=file_id,
            project_id=project_id,
            owner_id=owner_id,
            filename=safe_filename,
            content_type=content_type,
            size_bytes=size_bytes,
            sha256=sha256,
            storage_backend=storage_backend,
            storage_path=persisted_path,
            source_type=(
                source_type.value
                if isinstance(source_type, FileSourceType)
                else str(source_type)
            ),
            is_public=is_public,
            is_permanent=is_permanent,
            expires_at=expires_at,
            file_meta=dict(file_meta or {}),
        )
        db.add(file_record)
        await db.flush()
        return file_record
    except Exception:
        if storage_backend == "minio":
            await get_storage_backend("minio").delete(object_key)
        else:
            storage_path.unlink(missing_ok=True)
        raise
