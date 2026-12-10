"""Standardize uploaded molecule files into table + 2D/3D structure artifacts.

Uploads are deliberately parsed at ingestion rather than at every consumer. The
original bytes stay untouched; derived standard artifacts carry the normalized table,
an explicit 3D SDF (preserved when the source already had coordinates), a 2D SDF for
viewers, and a run report that lists every skipped record.
"""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Sequence

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.chemistry.ligand_preparation import (
    LigandPreparationResult,
    prepare_ligand_library,
    prepared_ligand_2d_sdf_content,
    prepared_ligand_sdf_content,
    prepared_molecule_table_csv,
    preparation_report,
)
from app.common.exceptions import ValidationException
from app.files.file_records import delete_stored_content
from app.files.writer import store_file_bytes
from app.models.artifacts import Artifact, ArtifactLineage, ArtifactVersion
from app.models.files import File as FileModel, FileSourceType
from app.models.projects import Project
from app.models.users import User
from app.schemas.ligand_preparation import LigandPreparationOptions
from app.services.artifact_identity import resolve_identity_full
from app.services.artifact_writer import (
    attach_version_files,
    upsert_artifact,
    upsert_version,
)

MAX_SYNCHRONOUS_MOLECULES = 50
SDF_CONTENT_TYPE = "chemical/x-mdl-sdfile"
CSV_CONTENT_TYPE = "text/csv"
JSON_CONTENT_TYPE = "application/json"

_STRUCTURE_SUFFIXES = {".sdf", ".sd", ".mol", ".mol2", ".pdb"}
_TABLE_SUFFIXES = {".csv", ".tsv", ".smi", ".txt", ".json"}


@dataclass(frozen=True)
class StandardizationFiles:
    """Serializable summary returned to the upload caller."""

    status: str
    source_artifact_id: str
    source_filename: str
    source_format: str
    input_count: int
    output_count: int
    valid_count: int
    skipped_count: int
    rejected_count: int
    rejection_reasons: dict[str, int]
    table_artifact_id: str | None = None
    ligand_artifact_id: str | None = None
    report_artifact_id: str | None = None
    warnings: tuple[str, ...] = ()
    error: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "source_artifact_id": self.source_artifact_id,
            "source_filename": self.source_filename,
            "source_format": self.source_format,
            "input_count": self.input_count,
            "output_count": self.output_count,
            "valid_count": self.valid_count,
            "skipped_count": self.skipped_count,
            "rejected_count": self.rejected_count,
            "rejection_reasons": dict(self.rejection_reasons),
            "table_artifact_id": self.table_artifact_id,
            "ligand_artifact_id": self.ligand_artifact_id,
            "report_artifact_id": self.report_artifact_id,
            "warnings": list(self.warnings),
            "error": self.error,
        }


def is_standardizable_upload(standard_type: str | None, filename: str) -> bool:
    """Only molecule uploads are normalized; protein structures keep their path."""
    if not standard_type:
        return False
    suffix = Path(filename).suffix.lower()
    if standard_type == "ligand_structure":
        return suffix in _STRUCTURE_SUFFIXES
    if standard_type == "molecule_table":
        return suffix in _TABLE_SUFFIXES
    return False


def _standardization_options() -> LigandPreparationOptions:
    return LigandPreparationOptions(
        remove_explicit_hydrogens=True,
        # A two-fragment ligand is a valid linker input; LargestFragmentChooser would
        # silently turn it into one fragment and break LDDM fragment linking.
        remove_disconnected_fragments=False,
        normalize_structure=True,
        reionize=True,
        neutralize=True,
        # Ingestion should not discard PAINS or size outliers; report them instead.
        remove_pains=False,
        remove_duplicates=True,
        generate_3d=True,
        preserve_existing_3d=True,
        drop_3d_failures=False,
        forcefield="uff",
        conformer_seed=20260930,
    )


async def standardize_uploaded_molecule_artifact(
    db: AsyncSession,
    *,
    project: Project,
    user: User,
    artifact: Artifact,
    content: bytes,
    filename: str,
) -> dict[str, Any] | None:
    """Create normalized table/ligand/report artifacts for one upload.

    Returns ``None`` when the upload is not a molecule file. Raises
    :class:`ValidationException` for unreadable or oversized inputs; the caller keeps
    the original upload and exposes the error to the user.
    """
    if not is_standardizable_upload(artifact.standard_type, filename):
        return None

    source_version = await db.get(ArtifactVersion, artifact.latest_version_id)
    if source_version is None:
        raise ValidationException("上传文件版本不存在，无法标准化")

    suffix = Path(filename).suffix.lower() or ".sdf"
    source_format = suffix.lstrip(".")
    stem = Path(artifact.name).stem or "molecule"
    source_task_id = f"upload:{artifact.id}"
    options = _standardization_options()

    try:
        with _temporary_source(content, suffix) as source_path:
            result = await asyncio.to_thread(
                prepare_ligand_library,
                source_path,
                options,
                max_records=MAX_SYNCHRONOUS_MOLECULES,
            )
            table_content = prepared_molecule_table_csv(result) if result.records else b""
            three_d_content = (
                prepared_ligand_sdf_content(result, require_3d=True)
                if result.records
                else b""
            )
            two_d_content = (
                prepared_ligand_2d_sdf_content(result) if result.records else b""
            )

        report = preparation_report(
            result,
            source_task_id=source_task_id,
            source_filename=artifact.name,
            source_format=source_format,
        )
        status = (
            "succeeded"
            if result.records and not result.rejected_records
            else ("partial" if result.records else "failed")
        )
        report["status"] = status
        error_message = (
            "没有可解析的分子，请检查文件格式和记录内容" if status == "failed" else None
        )
        report["error"] = error_message
        warnings = _standardization_warnings(result)
        report["warnings"] = warnings
        report_content = _json_bytes(report)

        table_artifact_id: str | None = None
        ligand_artifact_id: str | None = None

        if result.records:
            table_metadata = _table_metadata(
                artifact=artifact,
                result=result,
                source_format=source_format,
                source_task_id=source_task_id,
            )
            table_artifact_id, _ = await _persist_standard_artifact(
                db,
                project=project,
                user=user,
                source_version_id=str(source_version.id),
                source_artifact_id=str(artifact.id),
                standard_type="molecule_table",
                name=f"{stem} · normalized molecules",
                files=[
                    (
                        "table_file",
                        f"{stem}.normalized.csv",
                        table_content,
                        CSV_CONTENT_TYPE,
                        True,
                    ),
                    (
                        "metadata_json",
                        f"{stem}.table.metadata.json",
                        _json_bytes(table_metadata),
                        JSON_CONTENT_TYPE,
                        False,
                    ),
                ],
                summary=table_metadata,
                metrics=dict(result.stats),
            )

            ligand_metadata = _ligand_metadata(
                artifact=artifact,
                result=result,
                source_format=source_format,
            )
            ligand_files = _ligand_files(
                artifact=artifact,
                content=content,
                source_version=source_version,
                source_format=source_format,
                stem=stem,
                three_d_content=three_d_content,
                two_d_content=two_d_content,
                metadata=ligand_metadata,
            )
            ligand_artifact_id, _ = await _persist_standard_artifact(
                db,
                project=project,
                user=user,
                source_version_id=str(source_version.id),
                source_artifact_id=str(artifact.id),
                standard_type="ligand_structure",
                name=f"{stem} · normalized ligands",
                files=ligand_files,
                summary=ligand_metadata,
                metrics=dict(result.stats),
            )

        report_artifact_id, _ = await _persist_standard_artifact(
            db,
            project=project,
            user=user,
            source_version_id=str(source_version.id),
            source_artifact_id=str(artifact.id),
            standard_type="run_report",
            name=f"{stem} · standardization report",
            files=[
                (
                    "report_json",
                    f"{stem}.standardization.json",
                    report_content,
                    JSON_CONTENT_TYPE,
                    True,
                )
            ],
            summary=report,
            metrics=dict(result.stats),
        )

        await db.commit()
        return StandardizationFiles(
            status=status,
            source_artifact_id=str(artifact.id),
            source_filename=artifact.name,
            source_format=source_format,
            input_count=result.stats["input_count"],
            output_count=result.stats["output_count"],
            valid_count=result.stats["output_count"],
            skipped_count=result.stats["input_count"] - result.stats["output_count"],
            rejected_count=len(result.rejected_records),
            rejection_reasons=report["rejection_reasons"],
            table_artifact_id=table_artifact_id,
            ligand_artifact_id=ligand_artifact_id,
            report_artifact_id=report_artifact_id,
            warnings=tuple(warnings),
            error=error_message,
        ).as_dict()
    except Exception:
        # ``create_artifact`` already committed the original upload; only undo the
        # derived rows from this function. Physical blobs written by a failed
        # ``_persist_standard_artifact`` are cleaned up there.
        await db.rollback()
        raise


class _temporary_source:
    """Write upload bytes to a suffix-preserving temp file for RDKit readers."""

    def __init__(self, content: bytes, suffix: str) -> None:
        self._content = content
        self._suffix = suffix
        self._tmpdir: Any = None
        self.path: Path | None = None

    def __enter__(self) -> Path:
        import tempfile

        self._tmpdir = tempfile.TemporaryDirectory(prefix="aidd-standardize-")
        self.path = Path(self._tmpdir.name) / f"source{self._suffix}"
        self.path.write_bytes(self._content)
        return self.path

    def __exit__(self, exc_type, exc, tb) -> None:
        if self._tmpdir is not None:
            self._tmpdir.cleanup()


def _standardization_warnings(result: LigandPreparationResult) -> list[str]:
    warnings: list[str] = []
    if result.stats.get("no_3d_count"):
        warnings.append(
            f"{result.stats['no_3d_count']} 个分子没有 3D 构象，已保留为 2D"
        )
    if result.stats.get("filtered_by_duplicate"):
        warnings.append(
            f"{result.stats['filtered_by_duplicate']} 个重复分子已跳过（保留首条）"
        )
    # ``drop_3d_failures=False`` is the normalization default, so
    # ``filtered_by_3d_failure`` stays zero here. 3D failures are reported through
    # ``no_3d_count`` instead of a dead branch.
    return warnings


def _table_metadata(
    *,
    artifact: Artifact,
    result: LigandPreparationResult,
    source_format: str,
    source_task_id: str,
) -> dict[str, Any]:
    return {
        "molecule_id_field": "molecule_id",
        "source_task_id": source_task_id,
        "source_artifact_id": str(artifact.id),
        "source_filename": artifact.name,
        "source_format": source_format,
        "input_count": result.stats["input_count"],
        "row_count": result.stats["output_count"],
        "valid_molecule_count": result.stats["output_count"],
        "skipped_count": result.stats["input_count"] - result.stats["output_count"],
        "rejected_count": len(result.rejected_records),
        "backend_name": result.backend_name,
        "backend_version": result.backend_version,
    }


def _ligand_metadata(
    *,
    artifact: Artifact,
    result: LigandPreparationResult,
    source_format: str,
) -> dict[str, Any]:
    single_record = result.records[0] if result.stats["output_count"] == 1 else None
    # ``ligand_structure@1`` is single-ligand by contract. A multi-molecule upload
    # still needs one container for its 3D SDF, so it uses the documented
    # ``library:<artifact_id>`` form; a single molecule gets its real name/id.
    ligand_id = (
        (single_record.name or "mol_1")
        if single_record is not None
        else f"library:{artifact.id}"
    )
    metadata: dict[str, Any] = {
        "ligand_id": ligand_id,
        "source_database": "manual",
        "source_id": str(artifact.id),
        "source_filename": artifact.name,
        "source_format": source_format,
        "molecule_count": result.stats["output_count"],
        "generated_3d_count": result.stats["generated_3d_count"],
        "preserved_3d_count": result.stats["preserved_3d_count"],
    }
    if single_record is not None:
        metadata["canonical_smiles"] = single_record.canonical_smiles
        metadata["molecular_weight"] = f"{single_record.molecular_weight:.4f}"
    generated = result.stats["generated_3d_count"]
    preserved = result.stats["preserved_3d_count"]
    if generated:
        # Mixed inputs count as generated: at least one conformer was embedded
        # here, and ``preserved_3d_count`` records the rest.
        metadata["structure_3d_source"] = "rdkit_generated_3d"
    elif preserved:
        metadata["structure_3d_source"] = "pubchem_3d"
    else:
        metadata["structure_3d_source"] = "2d_only"
    return metadata


def _ligand_files(
    *,
    artifact: Artifact,
    content: bytes,
    source_version: ArtifactVersion,
    source_format: str,
    stem: str,
    three_d_content: bytes,
    two_d_content: bytes,
    metadata: dict[str, Any],
) -> list[tuple[str, str, bytes, str | None, bool]]:
    files: list[tuple[str, str, bytes, str | None, bool]] = []
    if source_format in {"sdf", "sd", "mol", "mol2", "pdb"}:
        files.append(
            (
                "structure_file",
                artifact.name,
                content,
                source_version.content_type,
                True,
            )
        )
    else:
        primary = three_d_content or two_d_content
        files.append(
            (
                "structure_file",
                f"{stem}.sdf",
                primary,
                SDF_CONTENT_TYPE,
                True,
            )
        )
    if three_d_content:
        files.append(
            (
                "structure_3d_sdf",
                f"{stem}.3d.sdf",
                three_d_content,
                SDF_CONTENT_TYPE,
                False,
            )
        )
    if two_d_content:
        files.append(
            (
                "structure_2d_sdf",
                f"{stem}.2d.sdf",
                two_d_content,
                SDF_CONTENT_TYPE,
                False,
            )
        )
    files.append(
        (
            "metadata_json",
            f"{stem}.ligand.metadata.json",
            _json_bytes(metadata),
            JSON_CONTENT_TYPE,
            False,
        )
    )
    return files


async def _persist_standard_artifact(
    db: AsyncSession,
    *,
    project: Project,
    user: User,
    source_version_id: str,
    source_artifact_id: str,
    standard_type: str,
    name: str,
    files: Sequence[tuple[str, str, bytes, str | None, bool]],
    summary: dict[str, Any],
    metrics: dict[str, Any],
) -> tuple[str, str | None]:
    resolved_type, semantic_type, resolved_standard, standard_version = (
        resolve_identity_full(
            standard_type,
            standard_type=standard_type,
            standard_version=1,
        )
    )
    artifact, _ = await upsert_artifact(
        db,
        project_id=str(project.id),
        artifact_type=resolved_type,
        semantic_type=semantic_type,
        standard_type=resolved_standard,
        standard_version=standard_version,
        name=name,
        created_by=str(user.id),
        match_name=True,
    )

    stored: list[tuple[str, FileModel, bool]] = []
    try:
        for role, filename, content, content_type, is_primary in files:
            file_record = await store_file_bytes(
                db,
                content=content,
                filename=filename,
                content_type=content_type,
                source_type=FileSourceType.SYSTEM,
                owner_id=str(user.id),
                project_id=str(project.id),
                file_meta={
                    "standardization_source_artifact_id": source_artifact_id,
                    "standardization_role": role,
                },
            )
            stored.append((role, file_record, is_primary))

        primary = next((item for item in stored if item[2]), stored[0])
        version, created = await upsert_version(
            db,
            artifact=artifact,
            filename=primary[1].filename,
            content_type=primary[1].content_type,
            size_bytes=primary[1].size_bytes,
            sha256=primary[1].sha256,
            storage_key=primary[1].storage_path,
            manifest_json={
                "standard_type": standard_type,
                "source_artifact_id": source_artifact_id,
                "roles": [role for role, _, _ in stored],
            },
            summary_json=summary,
            metrics_json=metrics,
            validation_status="passed",
            created_by=str(user.id),
            source=None,
        )
        if created:
            await attach_version_files(
                db,
                version=version,
                files=[(role, file_record.id, is_primary) for role, file_record, is_primary in stored],
            )
        else:
            # Content dedup reused an existing version; drop the blobs we just wrote.
            # 这些 File 行是本次刚创建、未被 attach 到任何版本的冗余副本，删除安全。
            for _, file_record, _ in stored:
                await delete_stored_content(file_record)
                await db.delete(file_record)
        await _add_lineage(
            db,
            project_id=str(project.id),
            input_version_id=source_version_id,
            output_version_id=str(version.id),
            user_id=str(user.id),
        )
        return str(artifact.id), str(version.id)
    except Exception:
        # 异常路径未提交任何版本/引用；清理本次新写入的对象字节即可。
        for _, file_record, _ in stored:
            await delete_stored_content(file_record)
        raise


async def _add_lineage(
    db: AsyncSession,
    *,
    project_id: str,
    input_version_id: str,
    output_version_id: str,
    user_id: str,
) -> None:
    if input_version_id == output_version_id:
        return
    existing = await db.scalar(
        select(ArtifactLineage.id).where(
            ArtifactLineage.input_version_id == input_version_id,
            ArtifactLineage.output_version_id == output_version_id,
        )
    )
    if existing is not None:
        return
    db.add(
        ArtifactLineage(
            project_id=project_id,
            input_version_id=input_version_id,
            output_version_id=output_version_id,
            created_by=user_id,
            relation_type="derived_from",
        )
    )
    await db.flush()


def _json_bytes(payload: dict[str, Any]) -> bytes:
    return json.dumps(payload, ensure_ascii=False, indent=2, default=str).encode("utf-8")
