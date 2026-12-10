"""Response projection helpers for typed Artifacts."""

from __future__ import annotations

from urllib.parse import quote
from typing import Any

from sqlalchemy import inspect

from app.files.file_records import is_file_usable
from app.models.artifacts import Artifact, ArtifactVersionFile


def artifact_data(
    artifact: Artifact,
    *,
    include_versions: bool = False,
) -> dict[str, Any]:
    data = {
        "id": artifact.id,
        "project_id": artifact.project_id,
        "artifact_type": artifact.artifact_type,
        "semantic_type": artifact.semantic_type,
        "standard_type": artifact.standard_type,
        "standard_version": artifact.standard_version,
        "name": artifact.name,
        "description": artifact.description,
        "latest_version": version_data(
            artifact.latest_version,
            artifact_id=artifact.id,
        ),
        "deduplicated": bool(getattr(artifact, "deduplicated", False)),
        "created_at": artifact.created_at,
        "updated_at": artifact.updated_at,
    }
    if include_versions:
        data["versions"] = [
            version_data(version, artifact_id=artifact.id)
            for version in artifact.versions
        ]
    return data


def version_data(
    version: Any,
    *,
    artifact_id: str | None = None,
) -> dict[str, Any]:
    return {
        "id": version.id,
        "version": version.version,
        "filename": version.filename,
        "content_type": version.content_type,
        "size_bytes": version.size_bytes,
        "sha256": version.sha256,
        "status": version.status,
        "manifest_json": version.manifest_json,
        # 标准化/工具写入的轻量摘要（分子数、行数、拒绝原因等）。列表页不需要
        # 打开 JSON 角色文件就能显示「库里有几个分子」。
        "summary_json": getattr(version, "summary_json", None),
        "expires_at": version.expires_at,
        "created_at": version.created_at,
        # 版本级来源：哪次执行（task）产出了这一版、以及该任务的哪一次尝试（重试/重放
        # 会产生新的 attempt）。用 getattr 兜底，兼容测试里以 SimpleNamespace 构造的
        # 轻量版本对象；真实 ORM 实例恒有这两列。
        "source_task_id": getattr(version, "source_task_id", None),
        "source_attempt_id": getattr(version, "source_attempt_id", None),
        "files": _version_files_data(artifact_id=artifact_id, version=version)
        if artifact_id
        else [],
    }


def matches_delivery_metadata(
    artifact: Artifact,
    *,
    model_name: str | None,
    model_version: str | None,
    evidence_level: str | None,
    endpoint_ref: str | None,
    applicability_domain_status: str | None,
) -> bool:
    artifact_model_name = _artifact_metadata_value(artifact, "model_name")
    if model_name and artifact_model_name != model_name:
        return False

    artifact_model_version = _artifact_metadata_value(
        artifact,
        "model_version",
    )
    if (
        model_version
        and artifact_model_version != model_version
    ):
        return False

    artifact_evidence_level = _artifact_metadata_value(
        artifact,
        "evidence_level",
    )
    if (
        evidence_level
        and artifact_evidence_level != evidence_level
    ):
        return False

    artifact_endpoint_ref = _artifact_metadata_value(artifact, "endpoint_ref")
    if endpoint_ref and artifact_endpoint_ref != endpoint_ref:
        return False

    artifact_domain_status = _artifact_metadata_value(
        artifact,
        "applicability_domain_status",
    )
    if (
        applicability_domain_status
        and artifact_domain_status != applicability_domain_status
    ):
        return False
    return True


def content_disposition(filename: str) -> str:
    """构造安全的 ``Content-Disposition`` 头（attachment）。

    P2 硬化：原始文件名可能含 ``CR``/``LF`` 等控制字符（响应头注入）或引号，
    直接拼进头部会让攻击者注入额外的响应头或拆分响应。这里先把控制字符剔除，
    再用 RFC 5987 的 ``filename*=UTF-8''...`` 携带清洗后的原始文件名（中文等
    非 ASCII 名可无损还原），ASCII 回退名去掉引号与反斜杠以免破坏头部语法。
    """
    original = filename or ""
    # 仅保留可打印字符：剔除 CR/LF/NUL 及其它 C0/C1 控制字符，杜绝头注入。
    sanitized = "".join(ch for ch in original if ch >= " " and ch != "\x7f")
    # ASCII 回退：引号/反斜杠会破坏 ``filename=`` 的语法，非 ASCII 直接丢弃。
    ascii_fallback = sanitized.replace('"', "").replace("\\", "")
    ascii_fallback = ascii_fallback.encode("ascii", "ignore").decode("ascii").strip()
    if not ascii_fallback:
        ascii_fallback = "download"
    return (
        f"attachment; filename=\"{ascii_fallback}\"; "
        f"filename*=UTF-8''{quote(sanitized)}"
    )


def _version_file_data(
    *,
    artifact_id: str,
    version_id: str,
    file_link: ArtifactVersionFile,
) -> dict[str, Any]:
    file_record = file_link.file
    return {
        "id": file_link.id,
        "role": file_link.role,
        "file_id": file_link.file_id,
        "is_primary": file_link.is_primary,
        "sort_order": file_link.sort_order,
        "filename": file_record.filename if file_record else None,
        "content_type": file_record.content_type if file_record else None,
        "size_bytes": file_record.size_bytes if file_record else None,
        "sha256": file_record.sha256 if file_record else None,
        "download_url": (
            f"/api/v1/artifacts/{artifact_id}/versions/{version_id}"
            f"/files/{quote(file_link.role, safe='')}/download"
        ),
    }


def _version_files_data(
    *,
    artifact_id: str | None,
    version: Any,
) -> list[dict]:
    if not artifact_id or "files" in inspect(version).unloaded:
        return []
    return [
        _version_file_data(
            artifact_id=artifact_id,
            version_id=version.id,
            file_link=file_link,
        )
        for file_link in version.files
        if file_link.file is not None and is_file_usable(file_link.file)
    ]


def _artifact_metadata_value(artifact: Artifact, key: str) -> str | None:
    manifest = artifact.latest_version.manifest_json
    if not isinstance(manifest, dict):
        return None
    metadata = manifest.get("metadata")
    if not isinstance(metadata, dict):
        return None
    value = metadata.get(key)
    if value is None:
        return None
    return str(value)
