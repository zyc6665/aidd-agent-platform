"""Storage-agnostic access to persisted file content."""

from __future__ import annotations

import asyncio
import shutil
import uuid
from pathlib import Path
from typing import Any

from app.files.file_records import file_storage_path
from app.storage.factory import get_storage_backend


def _storage_backend_name(file_record: Any) -> str:
    return str(getattr(file_record, "storage_backend", None) or "local")


def _require_storage_path(file_record: Any) -> str:
    storage_path = getattr(file_record, "storage_path", None)
    if not storage_path:
        raise FileNotFoundError(f"File {getattr(file_record, 'id', '')} has no storage path")
    return str(storage_path)


async def file_exists(file_record: Any) -> bool:
    """Check whether a persisted file is available in its configured backend."""
    try:
        storage_path = _require_storage_path(file_record)
    except FileNotFoundError:
        return False

    if _storage_backend_name(file_record) == "minio":
        return await get_storage_backend("minio").exists(storage_path)
    return await asyncio.to_thread(file_storage_path(file_record).is_file)


async def read_file_bytes(file_record: Any) -> bytes:
    """Read persisted file content without exposing backend-specific paths."""
    storage_path = _require_storage_path(file_record)
    if _storage_backend_name(file_record) == "minio":
        return await get_storage_backend("minio").download(storage_path)

    path = file_storage_path(file_record)
    return await asyncio.to_thread(path.read_bytes)


async def ensure_local_file(file_record: Any, destination: Path) -> Path:
    """Make a file available at a local path for a legacy/tool runtime."""
    destination = Path(destination)
    destination.parent.mkdir(parents=True, exist_ok=True)

    if _storage_backend_name(file_record) == "minio":
        # 大轨迹可达数十 GB：按块落盘再原子改名，峰值内存 = 1 个 chunk。
        # 旧实现 read_file_bytes() 会把整个对象读进内存，标准产物输入一多就 OOM。
        # 每次调用使用独立临时文件：并发 materialize 同一目标时共用固定 .part
        # 会互相截断；后完成者原子覆盖目标即可，失败者只清理自己的临时文件。
        storage_path = _require_storage_path(file_record)
        storage = get_storage_backend("minio")
        part = destination.with_name(f"{destination.name}.{uuid.uuid4().hex}.part")
        try:
            with part.open("wb") as handle:
                async for chunk in storage.open_stream(storage_path):
                    if chunk:
                        handle.write(chunk)
            await asyncio.to_thread(part.replace, destination)
        except BaseException:
            part.unlink(missing_ok=True)
            raise
        return destination

    source = file_storage_path(file_record)
    if not await asyncio.to_thread(source.is_file):
        raise FileNotFoundError(source)
    if source != destination:
        await asyncio.to_thread(shutil.copy2, source, destination)
    return destination
