"""Stage task input files into the object store used by Kubernetes Jobs."""

from __future__ import annotations

import asyncio
import hashlib
import re
import tempfile
from collections.abc import AsyncIterator, Mapping
from pathlib import Path
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import selectinload

from app.execution.contracts import ExecutionInput
from app.models.artifacts import ArtifactVersion
from app.models.files import File as FileModel
from app.files.storage_path import safe_storage_filename


class KubernetesInputStagingError(ValueError):
    """Raised when a task input cannot be safely staged for a Kubernetes Job."""


async def stage_kubernetes_inputs(
    db: Any,
    *,
    task: Any,
    attempt_id: str,
    storage: Any,
    prefix: str = "inputs",
) -> list[ExecutionInput]:
    """Upload verified task files and return immutable object-store descriptors."""
    task_inputs = getattr(task, "inputs", None)
    file_ids = list(getattr(task_inputs, "file_ids", None) or [])
    extra_data = getattr(task, "extra_data", None)
    extra_data = extra_data if isinstance(extra_data, Mapping) else {}
    slot_by_file_id = _reverse_mapping(extra_data.get("standard_input_uploads"))
    version_by_slot = extra_data.get("input_bindings")
    version_by_slot = dict(version_by_slot) if isinstance(version_by_slot, Mapping) else {}
    materialized_bindings = extra_data.get("materialized_standard_input_bindings")
    if isinstance(materialized_bindings, Mapping):
        version_by_slot.update(materialized_bindings)

    binding_by_file_id, bound_file_ids = await _load_standard_input_bindings(
        db,
        version_by_slot=version_by_slot,
    )
    for file_id, binding in binding_by_file_id.items():
        slot_by_file_id.setdefault(file_id, binding["slot"])
    file_ids.extend(bound_file_ids)
    file_ids = list(dict.fromkeys(str(file_id) for file_id in file_ids))
    if not file_ids:
        return []

    normalized_prefix = _safe_key(prefix)
    result = await db.execute(select(FileModel).where(FileModel.id.in_(file_ids)))
    records = {str(record.id): record for record in result.scalars().all()}
    missing = [file_id for file_id in file_ids if file_id not in records]
    if missing:
        raise KubernetesInputStagingError(
            "Kubernetes task inputs were not found: " + ", ".join(missing)
        )

    inputs: list[ExecutionInput] = []
    seen_file_ids: set[str] = set()
    # 轨迹输入可达数十 GB：先按块落到本地临时文件（顺带算 sha256），再流式上传，
    # 峰值内存 = 1 个 chunk。旧实现 download() → bytes → upload(bytes) 会整文件入内存。
    with tempfile.TemporaryDirectory(prefix="aidd-k8s-inputs-") as staging_dir:
        for index, file_id in enumerate(file_ids):
            normalized_file_id = str(file_id)
            if normalized_file_id in seen_file_ids:
                continue
            seen_file_ids.add(normalized_file_id)
            record = records[normalized_file_id]
            staged_path = Path(staging_dir) / f"input-{index}.bin"
            try:
                actual_sha, size_bytes = await _stage_input(
                    storage,
                    record,
                    destination=staged_path,
                )
                expected_sha = str(record.sha256 or "").lower()
                if actual_sha != expected_sha:
                    raise KubernetesInputStagingError(
                        f"Kubernetes input checksum mismatch for file {normalized_file_id}"
                    )

                slot_name = slot_by_file_id.get(normalized_file_id)
                input_name = _safe_segment(slot_name or f"file-{index}")
                filename = _input_filename(str(record.filename or "file"), normalized_file_id)
                binding = binding_by_file_id.get(normalized_file_id, {})
                object_key = "/".join(
                    (
                        normalized_prefix,
                        _safe_segment(str(task.id)),
                        _safe_segment(attempt_id),
                        input_name,
                        _safe_segment(filename),
                    )
                )
                with staged_path.open("rb") as handle:
                    await storage.upload_stream(
                        handle,
                        object_key,
                        size_bytes,
                        getattr(record, "content_type", None),
                    )
                inputs.append(
                    ExecutionInput(
                        artifact_version_id=str(version_by_slot.get(slot_name) or normalized_file_id),
                        name=input_name,
                        uri=object_key,
                        sha256=actual_sha,
                        role=binding.get("role"),
                        artifact_type=binding.get("artifact_type"),
                        content_type=getattr(record, "content_type", None),
                        metadata=binding.get("metadata"),
                    )
                )
            finally:
                # 每个输入上传/校验完立即删除；否则数十 GB 的临时文件会
                # 一直堆到整批输入处理结束。
                staged_path.unlink(missing_ok=True)
    return inputs


async def _load_standard_input_bindings(
    db: Any,
    *,
    version_by_slot: Mapping[str, Any],
) -> tuple[dict[str, dict[str, Any]], list[str]]:
    version_to_slot = {
        str(version_id): str(slot)
        for slot, version_id in version_by_slot.items()
        if slot and version_id
    }
    if not version_to_slot:
        return {}, []

    result = await db.execute(
        select(ArtifactVersion)
        .options(
            selectinload(ArtifactVersion.artifact),
            selectinload(ArtifactVersion.files),
        )
        .where(ArtifactVersion.id.in_(list(version_to_slot)))
    )
    bindings: dict[str, dict[str, Any]] = {}
    file_ids: list[str] = []
    for version in result.scalars().all():
        version_id = str(version.id)
        slot = version_to_slot.get(version_id)
        if slot is None:
            continue
        manifest = version.manifest_json if isinstance(version.manifest_json, Mapping) else {}
        artifact = getattr(version, "artifact", None)
        artifact_type = _artifact_type(artifact, manifest)
        metadata = manifest.get("metadata")
        metadata = dict(metadata) if isinstance(metadata, Mapping) else {}
        for link in getattr(version, "files", []) or []:
            file_id = str(getattr(link, "file_id", ""))
            role = str(getattr(link, "role", "") or "")
            if not file_id or not role or not artifact_type:
                continue
            file_ids.append(file_id)
            bindings[file_id] = {
                "slot": slot,
                "role": role,
                "artifact_type": artifact_type,
                "metadata": metadata,
            }
    return bindings, file_ids


def _artifact_type(artifact: Any, manifest: Mapping[str, Any]) -> str | None:
    standard_type = getattr(artifact, "standard_type", None)
    standard_version = getattr(artifact, "standard_version", None)
    if standard_type and standard_version:
        return f"{standard_type}@{standard_version}"
    manifest_type = manifest.get("type")
    return str(manifest_type) if manifest_type else None


_INPUT_CHUNK_BYTES = 1024 * 1024


async def _stage_input(
    storage: Any,
    record: Any,
    *,
    destination: Path,
) -> tuple[str, int]:
    """Copy one input into ``destination`` while hashing it, one chunk at a time."""
    digest = hashlib.sha256()
    size = 0
    path = str(record.storage_path)
    destination.parent.mkdir(parents=True, exist_ok=True)
    try:
        with destination.open("wb") as handle:
            async for chunk in _open_input_chunks(storage, record):
                if not chunk:
                    continue
                digest.update(chunk)
                size += len(chunk)
                handle.write(chunk)
    except KubernetesInputStagingError:
        raise
    except Exception as exc:
        raise KubernetesInputStagingError(f"failed to read Kubernetes input: {path}") from exc
    return digest.hexdigest(), size


async def _open_input_chunks(storage: Any, record: Any) -> AsyncIterator[bytes]:
    path = str(record.storage_path)
    if getattr(record, "storage_backend", None) == "local":
        try:
            handle = Path(path).open("rb")
        except OSError as exc:
            raise KubernetesInputStagingError(
                f"failed to read local Kubernetes input: {path}"
            ) from exc
        try:
            while True:
                chunk = await asyncio.to_thread(handle.read, _INPUT_CHUNK_BYTES)
                if not chunk:
                    break
                yield chunk
        finally:
            await asyncio.to_thread(handle.close)
        return
    async for chunk in storage.open_stream(path, chunk_size=_INPUT_CHUNK_BYTES):
        yield chunk


def _reverse_mapping(value: object) -> dict[str, str]:
    if not isinstance(value, Mapping):
        return {}
    return {
        str(file_id): str(slot_name)
        for slot_name, file_id in value.items()
        if slot_name and file_id
    }


def _safe_key(value: str) -> str:
    parts = str(value).strip("/").split("/")
    if not parts or any(not part for part in parts):
        raise KubernetesInputStagingError("Kubernetes input prefix is empty")
    return "/".join(_safe_segment(part) for part in parts)


def _safe_segment(value: str) -> str:
    if not re.fullmatch(r"[A-Za-z0-9_.-]+", value) or value in {".", ".."}:
        raise KubernetesInputStagingError(f"unsafe Kubernetes input path segment: {value}")
    return value


_UNSAFE_FILENAME_CHARS = re.compile(r"[^A-Za-z0-9_.-]+")
_MAX_INPUT_FILENAME = 96


def _input_filename(filename: str, file_id: str) -> str:
    """Return an ASCII-safe file name for the staged object key.

    Object keys are also path segments inside the Job, so a candidate set named
    "Pocket2Mol 生成集" (exported as ``Pocket2Mol 生成集.csv``) used to fail the
    whole task with "unsafe Kubernetes input path segment". Rejecting a task
    because a user typed Chinese in a name is not acceptable, so the name is
    normalized instead: keep the extension, transliterate the rest to
    ``[A-Za-z0-9_.-]`` and prefix the file id (sanitizing collapses distinct
    names, and two files can share one slot directory).
    """
    base = safe_storage_filename(str(filename or "file"))
    stem, dot, extension = base.rpartition(".")
    if dot and re.fullmatch(r"[A-Za-z0-9]{1,12}", extension):
        suffix = "." + extension.lower()
        stem = stem or "file"
    else:
        suffix = ""
        stem = base
    if re.fullmatch(r"[A-Za-z0-9_.-]+", stem) and stem not in {".", ".."}:
        return stem[: max(_MAX_INPUT_FILENAME - len(suffix), 1)] + suffix
    cleaned = _UNSAFE_FILENAME_CHARS.sub("_", stem).strip("._-") or "file"
    prefix = re.sub(r"[^A-Za-z0-9]", "", str(file_id))[:8] or "file"
    room = max(_MAX_INPUT_FILENAME - len(suffix) - len(prefix) - 1, 1)
    return f"{prefix}-{cleaned[:room]}{suffix}"
