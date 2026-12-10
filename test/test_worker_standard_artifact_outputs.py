"""Worker standard result.v2 Artifact persistence tests."""

from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path

import pytest
import pytest_asyncio
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import selectinload
from sqlalchemy.pool import StaticPool


PROJECT_ROOT = Path(__file__).resolve().parents[1]
BACKEND_ROOT = PROJECT_ROOT / "apps" / "api"
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from app.database.base import Base
from app.models import (  # noqa: F401
    Artifact,
    ArtifactLineage,
    ArtifactVersion,
    ArtifactVersionFile,
    File,
    Organization,
    Project,
    Task,
    TaskInput,
    TaskOutput,
    Tool,
    ToolVersion,
    User,
)
from app.models.artifacts import ArtifactVersion as ArtifactVersionModel
from app.models.artifacts import ArtifactVersionFile as ArtifactVersionFileModel
from app.models.files import File as FileModel
from app.models.files import FileSourceType
from app.models.projects import Organization as OrganizationModel
from app.models.projects import Project as ProjectModel
from app.models.tasks import Task as TaskModel
from app.models.tasks import TaskInput as TaskInputModel
from app.models.tasks import TaskOutput as TaskOutputModel
from app.models.tasks import TaskStatus
from app.models.tools import Tool as ToolModel
from app.models.tools import ToolStatus
from app.models.tools import ToolVersion as ToolVersionModel
from app.execution.result_parser import (
    ParsedStandardArtifact,
    ParsedStandardFile,
    ParsedStandardResult,
)
from app.services.standard_artifacts import create_artifact_versions_from_parsed_result
from app.tasks.executors.errors import TaskExecutionError
from app.models.users import User as UserModel
from app.models.users import UserRole, UserStatus
from app.worker import tasks as worker_tasks


@pytest_asyncio.fixture
async def worker_standard_db_factory():
    engine = create_async_engine(
        "sqlite+aiosqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    factory = async_sessionmaker(engine, expire_on_commit=False, autoflush=False)
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    yield factory
    await engine.dispose()


def _v2_manifest() -> dict:
    slug = "worker-standard-tool"
    return {
        "api_version": "aidd.platform/tool-package",
        "kind": "ToolPackage",
        "metadata": {
            "slug": slug,
            "name": "Worker Standard Tool",
            "version": "1.0.0",
        },
        "artifacts": {
            "inputs": [{"name": "protein", "type": "protein_structure@1"}],
            "outputs": [
                {"name": "pocket", "type": "binding_pocket@1"},
                {"name": "report", "type": "run_report@1", "required": False},
            ],
        },
        "parameters_schema": {"type": "object"},
        "runtime": {
            "python": "3.10",
            "executor_support": ["ssh_docker_exec"],
            "selection_policy": "test runtime fixture",
            "artifacts": {
                "primary": {
                    "kind": "container",
                    "image": f"registry.example/aidd/{slug}:1.0.0",
                    "image_digest": "sha256:test",
                },
                "fallback": {
                    "kind": "conda_pack",
                    "uri": f"artifacts://model-envs/{slug}/1.0.0/conda-env.tar.gz",
                    "sha256": "test",
                },
            },
            "weights": {
                "manifest_uri": f"artifacts://model-weights/{slug}/1.0.0/weights.json",
                "manifest_sha256": "test",
            },
            "cache_policy": {
                "key_fields": ["metadata.slug", "metadata.version"],
                "mutable_host_paths_forbidden": True,
            },
        },
        "variants": [
            {
                "name": "cpu",
                "accelerator": "cpu",
                "executor_types": ["cli"],
                "entrypoint": ["/app/runner/entrypoint.sh"],
            }
        ],
    }


async def _seed_task(
    db: AsyncSession,
    *,
    tool_config: dict,
    project_required: bool = True,
) -> tuple[TaskModel, ToolVersionModel]:
    user = UserModel(
        email=f"worker-standard-{hash(str(tool_config))}@example.com",
        password_hash="hashed",
        role=UserRole.USER.value,
        status=UserStatus.ACTIVE.value,
    )
    organization = OrganizationModel(name="Worker Standard Lab", slug=f"lab-{abs(hash(str(tool_config)))}")
    db.add_all([user, organization])
    await db.flush()
    project = ProjectModel(
        organization_id=organization.id,
        created_by=user.id,
        name="Worker standard artifacts",
        status="active",
    )
    db.add(project)
    await db.flush()
    tool = ToolModel(
        owner_id=user.id,
        name="Worker Standard Tool",
        slug=f"worker-standard-tool-{abs(hash(str(tool_config)))}",
        status=ToolStatus.PUBLISHED.value,
    )
    db.add(tool)
    await db.flush()
    version = ToolVersionModel(tool_id=tool.id, version="1.0.0", config=tool_config)
    db.add(version)
    await db.flush()
    tool.current_version_id = version.id
    task = TaskModel(
        user_id=user.id,
        tool_id=tool.id,
        tool_version_id=version.id,
        status=TaskStatus.PENDING.value,
        extra_data={"project_id": project.id} if project_required else {},
    )
    db.add(task)
    await db.flush()
    db.add(TaskInputModel(task_id=task.id, params={}, file_ids=[]))
    await db.commit()
    return task, version


async def _seed_output_file(
    db: AsyncSession,
    *,
    task: TaskModel,
    tmp_path: Path,
    relative_path: str,
    content: bytes,
    content_type: str | None = None,
) -> FileModel:
    storage_path = tmp_path / "collected" / relative_path
    storage_path.parent.mkdir(parents=True, exist_ok=True)
    storage_path.write_bytes(content)
    digest = hashlib.sha256(content).hexdigest()
    file_record = FileModel(
        project_id=task.extra_data["project_id"],
        owner_id=task.user_id,
        filename=relative_path.replace("/", "__"),
        content_type=content_type
        or ("application/json" if relative_path.endswith(".json") else "chemical/x-pdb"),
        size_bytes=len(content),
        sha256=digest,
        storage_path=str(storage_path),
        source_type=FileSourceType.TOOL_OUTPUT.value,
        file_meta={"relative_path": relative_path},
    )
    db.add(file_record)
    await db.flush()
    return file_record


@pytest.mark.asyncio
async def test_standard_artifact_persistence_preserves_roles_for_shared_file_records(
    worker_standard_db_factory,
    tmp_path: Path,
):
    async with worker_standard_db_factory() as db:
        task, _version = await _seed_task(
            db,
            tool_config={"type": "python_script"},
        )
        output_path = tmp_path / "prepared.pdb"
        output_path.write_text("ATOM\nEND\n", encoding="utf-8")
        content = output_path.read_bytes()
        digest = hashlib.sha256(content).hexdigest()
        file_record = await _seed_output_file(
            db,
            task=task,
            tmp_path=tmp_path,
            relative_path="prepared.pdb",
            content=content,
            content_type="chemical/x-pdb",
        )
        parsed_result = ParsedStandardResult(
            artifacts=[
                ParsedStandardArtifact(
                    output_name="prepared_protein",
                    type="protein_structure@1",
                    name="Prepared protein",
                    files={
                        "structure_file": ParsedStandardFile(
                            role="structure_file",
                            path=output_path,
                            relative_path="prepared.pdb",
                            sha256=digest,
                            content_type="chemical/x-pdb",
                        ),
                        "prepared_pdb": ParsedStandardFile(
                            role="prepared_pdb",
                            path=output_path,
                            relative_path="prepared.pdb",
                            sha256=digest,
                            content_type="chemical/x-pdb",
                        ),
                    },
                )
            ],
            relations=[],
            summary={},
            metrics={},
        )

        def resolve_file(_artifact, _role, _parsed_file):
            return file_record

        persistence_result = await create_artifact_versions_from_parsed_result(
            db,
            task=task,
            parsed_result=parsed_result,
            file_record_resolver=resolve_file,
        )
        await db.commit()

        version_id = persistence_result.artifact_version_ids_by_ref["prepared_protein"]
        roles = (
            (
                await db.execute(
                    select(ArtifactVersionFileModel)
                    .where(ArtifactVersionFileModel.artifact_version_id == version_id)
                    .order_by(ArtifactVersionFileModel.sort_order)
                )
            )
            .scalars()
            .all()
        )

    assert [item.role for item in roles] == ["structure_file", "prepared_pdb"]


def _molecule_table_manifest(
    *,
    slug: str,
    output_name: str,
) -> dict:
    return {
        "api_version": "aidd.platform/tool-package",
        "kind": "ToolPackage",
        "metadata": {"slug": slug, "name": slug, "version": "1.0.0"},
        "artifacts": {
            "inputs": [{"name": "molecules", "type": "molecule_table@1"}],
            "outputs": [
                {"name": output_name, "type": "molecule_table@1", "cardinality": "one"},
                {"name": "report", "type": "run_report@1", "required": False},
            ],
        },
        "parameters_schema": {"type": "object"},
        "runtime": {
            "python": "3.10",
            "executor_support": ["ssh_docker_exec"],
            "selection_policy": "test runtime fixture",
            "artifacts": {
                "primary": {"kind": "container", "image": "example/image", "image_digest": "sha256:test"},
                "fallback": {"kind": "conda_pack", "uri": "artifacts://env", "sha256": "test"},
            },
            "weights": {"manifest_uri": "artifacts://weights", "manifest_sha256": "test"},
            "cache_policy": {"key_fields": ["metadata.slug"], "mutable_host_paths_forbidden": True},
        },
        "variants": [
            {
                "name": "cpu",
                "accelerator": "cpu",
                "executor_types": ["cli"],
                "entrypoint": ["/app/run.sh"],
            }
        ],
    }


async def _disable_notifications(monkeypatch: pytest.MonkeyPatch) -> None:
    async def noop(*args, **kwargs):
        return None

    async def passthrough(_db, _task, _tool_version, output_result):
        return output_result

    monkeypatch.setattr(worker_tasks, "notify_task_status", noop)
    monkeypatch.setattr(worker_tasks, "notify_task_log", noop)
    monkeypatch.setattr(worker_tasks, "notify_task_progress", noop)
    monkeypatch.setattr(worker_tasks, "notify_task_complete", noop)
    monkeypatch.setattr(worker_tasks, "notify_task_error", noop)
    monkeypatch.setattr(
        "app.tasks.molecule_scoring.append_molecule_scoring_artifacts",
        passthrough,
    )


@pytest.mark.asyncio
async def test_worker_persists_standard_result_v2_as_artifact_versions(
    worker_standard_db_factory,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
):
    await _disable_notifications(monkeypatch)
    monkeypatch.setattr("app.database.session.async_session_factory", worker_standard_db_factory)

    async with worker_standard_db_factory() as db:
        task, version = await _seed_task(
            db,
            tool_config={"type": "python_script", "tool_package_manifest": _v2_manifest()},
        )
        residue = await _seed_output_file(
            db,
            task=task,
            tmp_path=tmp_path,
            relative_path="artifacts/pocket/residue.pdb",
            content=b"residue",
        )
        atom = await _seed_output_file(
            db,
            task=task,
            tmp_path=tmp_path,
            relative_path="artifacts/pocket/atom.pdb",
            content=b"atom",
        )
        metadata = await _seed_output_file(
            db,
            task=task,
            tmp_path=tmp_path,
            relative_path="artifacts/pocket/metadata.json",
            content=b"{}",
        )
        file_ids = [residue.id, atom.id, metadata.id]
        await db.commit()
        result_payload = {
            "result_version": "aidd.platform/result",
            "artifacts": {
                "pocket": {
                    "name": "Top pocket",
                    "type": "binding_pocket@1",
                    "files": {
                        "residue_pocket_pdb": {
                            "path": "artifacts/pocket/residue.pdb",
                            "sha256": residue.sha256,
                        },
                        "atom_pocket_pdb": {
                            "path": "artifacts/pocket/atom.pdb",
                            "sha256": atom.sha256,
                        },
                        "pocket_metadata_json": {
                            "path": "artifacts/pocket/metadata.json",
                            "sha256": metadata.sha256,
                        },
                    },
                }
            },
        }
        task_id = task.id
        version_id = version.id

    async def fake_execute(self):
        return {"success": True, "result": result_payload, "output_file_ids": file_ids}

    monkeypatch.setattr("app.tasks.executor.TaskExecutor.execute", fake_execute)

    result = await worker_tasks._execute_tool_task_impl(str(task_id), str(version_id))

    async with worker_standard_db_factory() as db:
        task_record = (
            await db.execute(select(TaskModel).where(TaskModel.id == task_id))
        ).scalar_one()
        task_output = (
            await db.execute(select(TaskOutputModel).where(TaskOutputModel.task_id == task_id))
        ).scalar_one()
        artifact_count = await db.scalar(select(func.count(ArtifactVersionModel.id)))
        artifact_version_id = task_output.result["standard_artifacts"][
            "artifact_version_ids_by_ref"
        ]["pocket"]
        version_record = (
            await db.execute(
                select(ArtifactVersionModel)
                .options(selectinload(ArtifactVersionModel.files))
                .where(ArtifactVersionModel.id == artifact_version_id)
            )
        ).scalar_one()

    assert result["result"]["result_version"] == "aidd.platform/result"
    assert task_record.progress == 100.0
    assert task_record.progress_message == "任务执行成功"
    assert task_output.file_ids == file_ids
    assert artifact_count == 1
    assert version_record.manifest_json["type"] == "binding_pocket@1"
    assert {file.role for file in version_record.files} == {
        "residue_pocket_pdb",
        "atom_pocket_pdb",
        "pocket_metadata_json",
    }


def expect_molp_pc_scientific_metadata(
    *,
    source_task_id: str,
    row_count: int,
    property_columns: list[str],
) -> dict:
    return {
        "molecule_id_field": "SMILES",
        "source_task_id": source_task_id,
        "source_input_ref": "input:molecules",
        "row_count": row_count,
        "property_column_count": len(property_columns),
        "property_columns": property_columns,
        "model_name": "MolP-PC",
        "model_version": "1.0.0",
        "runtime_ref": "container:example/image@sha256:test",
        "weights_ref": "artifacts://weights#sha256:test",
        "endpoint_ref": "local_runtime:molp-pc-property-prediction@1.0.0",
        "evidence_level": "engineering_smoke_only",
        "applicability_domain_status": "unknown",
        "unit_or_label_policy": "per_endpoint_definition_or_unknown",
        "model_card_ref": "example/MolP-PC/tool-package/docs/model-card.md",
        "verification_record_ref": "example/MolP-PC/tool-package/docs/verification-record.md",
    }


def expect_molp_pc_report_metadata(*, source_task_id: str) -> dict:
    return {
        "source_task_id": source_task_id,
        "model_card_ref": "example/MolP-PC/tool-package/docs/model-card.md",
        "verification_record_ref": "example/MolP-PC/tool-package/docs/verification-record.md",
        "evidence_level": "engineering_smoke_only",
    }


@pytest.mark.asyncio
async def test_worker_rejects_invalid_standard_result_without_persisting_artifacts(
    worker_standard_db_factory,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
):
    await _disable_notifications(monkeypatch)
    monkeypatch.setattr("app.database.session.async_session_factory", worker_standard_db_factory)

    async with worker_standard_db_factory() as db:
        task, version = await _seed_task(
            db,
            tool_config={"type": "python_script", "tool_package_manifest": _v2_manifest()},
        )
        residue = await _seed_output_file(
            db,
            task=task,
            tmp_path=tmp_path,
            relative_path="artifacts/pocket/residue.pdb",
            content=b"residue",
        )
        atom = await _seed_output_file(
            db,
            task=task,
            tmp_path=tmp_path,
            relative_path="artifacts/pocket/atom.pdb",
            content=b"atom",
        )
        metadata = await _seed_output_file(
            db,
            task=task,
            tmp_path=tmp_path,
            relative_path="artifacts/pocket/metadata.json",
            content=b"{}",
        )
        file_ids = [residue.id, atom.id, metadata.id]
        task_id = task.id
        version_id = version.id
        await db.commit()

    async def fake_execute(self):
        return {
            "success": True,
            "result": {
                "result_version": "aidd.platform/result",
                "artifacts": {
                    "pocket": {
                        "name": "Top pocket",
                        "type": "binding_pocket@1",
                        "files": {
                            "residue_pocket_pdb": {
                                "path": "artifacts/pocket/residue.pdb",
                                "sha256": residue.sha256,
                            },
                            "atom_pocket_pdb": {
                                "path": "artifacts/pocket/atom.pdb",
                                "sha256": atom.sha256,
                            },
                            "pocket_metadata_json": {
                                "path": "artifacts/pocket/metadata.json",
                                "sha256": metadata.sha256,
                            },
                        },
                    }
                },
                "relations": [{"from": "missing", "to": "pocket", "type": "describes"}],
            },
            "output_file_ids": file_ids,
        }

    monkeypatch.setattr("app.tasks.executor.TaskExecutor.execute", fake_execute)

    with pytest.raises(Exception, match="Relation references unknown artifact"):
        await worker_tasks._execute_tool_task_impl(str(task_id), str(version_id))

    async with worker_standard_db_factory() as db:
        task_record = (
            await db.execute(select(TaskModel).where(TaskModel.id == task_id))
        ).scalar_one()
        task_output = (
            await db.execute(select(TaskOutputModel).where(TaskOutputModel.task_id == task_id))
        ).scalar_one_or_none()
        artifact_count = await db.scalar(select(func.count(ArtifactVersionModel.id)))

    assert task_record.status == TaskStatus.FAILURE.value
    assert task_record.error_message is not None
    assert "Relation references unknown artifact" in task_record.error_message
    assert task_output is None
    assert artifact_count == 0


@pytest.mark.asyncio
async def test_worker_persists_task_execution_failure_diagnostics(
    worker_standard_db_factory,
    monkeypatch: pytest.MonkeyPatch,
):
    await _disable_notifications(monkeypatch)
    monkeypatch.setattr("app.database.session.async_session_factory", worker_standard_db_factory)

    async with worker_standard_db_factory() as db:
        task, version = await _seed_task(db, tool_config={"type": "python_script"})
        task_id = task.id
        version_id = version.id

    async def fake_execute(self):
        raise TaskExecutionError(
            "Python script failed with code 2",
            details={"stdout": "loading model", "stderr": "missing weights"},
        )

    monkeypatch.setattr("app.tasks.executor.TaskExecutor.execute", fake_execute)

    with pytest.raises(TaskExecutionError, match="Python script failed"):
        await worker_tasks._execute_tool_task_impl(str(task_id), str(version_id))

    async with worker_standard_db_factory() as db:
        task_record = (
            await db.execute(select(TaskModel).where(TaskModel.id == task_id))
        ).scalar_one()
        task_output = (
            await db.execute(select(TaskOutputModel).where(TaskOutputModel.task_id == task_id))
        ).scalar_one()

    assert task_record.status == TaskStatus.FAILURE.value
    assert task_output.result == {
        "success": False,
        "error": "Python script failed with code 2",
        "details": {"stdout": "loading model", "stderr": "missing weights"},
        "stdout": "loading model",
        "stderr": "missing weights",
    }


@pytest.mark.asyncio
async def test_worker_standardizes_legacy_lvpocket_outputs(
    worker_standard_db_factory,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
):
    await _disable_notifications(monkeypatch)
    monkeypatch.setattr("app.database.session.async_session_factory", worker_standard_db_factory)

    async with worker_standard_db_factory() as db:
        task, version = await _seed_task(
            db,
            tool_config={
                "type": "ssh_job",
                "artifacts": {
                    "outputs": [
                        {"name": "pocket", "type": "binding_pocket@1", "cardinality": "one"},
                    ]
                },
            },
        )
        residue = await _seed_output_file(
            db,
            task=task,
            tmp_path=tmp_path,
            relative_path="artifacts/lv_results/input/protein_pocket_residues.pdb",
            content=b"residue",
        )
        atom = await _seed_output_file(
            db,
            task=task,
            tmp_path=tmp_path,
            relative_path="artifacts/lv_results/input/pocket0.pdb",
            content=(
                "ATOM      1  C   LIG A   1      10.000  20.000  30.000  1.00 20.00           C\n"
                "ATOM      2  O   LIG A   1      12.000  24.000  32.000  1.00 20.00           O\n"
                "END\n"
            ).encode(),
        )
        metadata = await _seed_output_file(
            db,
            task=task,
            tmp_path=tmp_path,
            relative_path="artifacts/prediction.json",
            content=b"{}",
        )
        file_ids = [residue.id, atom.id, metadata.id]
        task_id = task.id
        version_id = version.id
        await db.commit()

    async def fake_execute(self):
        return {
            "success": True,
            "result": {
                "success": True,
                "message": "LVpocket pocket prediction completed",
                "outputs": {
                    "pocket_count": 1,
                    "pockets": [
                        {"id": "pocket0", "pdb": "artifacts/lv_results/input/pocket0.pdb"}
                    ],
                    "protein_pocket_residues": {
                        "path": "artifacts/lv_results/input/protein_pocket_residues.pdb",
                        "residue_count": 32,
                        "atom_count": 259,
                    },
                },
                "artifacts": [
                    {"name": "prediction.json", "path": "artifacts/prediction.json"},
                ],
            },
            "output_file_ids": file_ids,
        }

    monkeypatch.setattr("app.tasks.executor.TaskExecutor.execute", fake_execute)

    await worker_tasks._execute_tool_task_impl(str(task_id), str(version_id))

    async with worker_standard_db_factory() as db:
        task_output = (
            await db.execute(select(TaskOutputModel).where(TaskOutputModel.task_id == task_id))
        ).scalar_one()
        artifact_count = await db.scalar(select(func.count(ArtifactVersionModel.id)))
        artifact_version_id = task_output.result["standard_artifacts"][
            "artifact_version_ids_by_ref"
        ]["pocket"]
        version_record = (
            await db.execute(
                select(ArtifactVersionModel)
                .options(selectinload(ArtifactVersionModel.files))
                .where(ArtifactVersionModel.id == artifact_version_id)
            )
        ).scalar_one()

    assert artifact_count == 1
    assert version_record.manifest_json["type"] == "binding_pocket@1"
    assert {file.role for file in version_record.files} == {
        "residue_pocket_pdb",
        "atom_pocket_pdb",
        "pocket_metadata_json",
    }
    assert version_record.manifest_json["metadata"]["center"] == [11.0, 22.0, 31.0]
    assert version_record.manifest_json["metadata"]["bbox"] == {
        "min": [10.0, 20.0, 30.0],
        "max": [12.0, 24.0, 32.0],
    }


@pytest.mark.asyncio
async def test_worker_standardizes_legacy_molp_pc_outputs(
    worker_standard_db_factory,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
):
    await _disable_notifications(monkeypatch)
    monkeypatch.setattr("app.database.session.async_session_factory", worker_standard_db_factory)

    async with worker_standard_db_factory() as db:
        task, version = await _seed_task(
            db,
            tool_config={
                "type": "ssh_job",
                "tool_package_manifest": _molecule_table_manifest(
                    slug="molp-pc-property-prediction",
                    output_name="properties",
                ),
            },
        )
        prediction = await _seed_output_file(
            db,
            task=task,
            tmp_path=tmp_path,
            relative_path="artifacts/cb_data_result.csv",
            content=b"SMILES,F20\nCCO,0.9\n",
            content_type="text/csv",
        )
        file_ids = [prediction.id]
        task_id = task.id
        version_id = version.id
        await db.commit()

    async def fake_execute(self):
        return {
            "success": True,
            "result": {
                "success": True,
                "message": "MolP-PC property prediction completed",
                "outputs": {
                    "task_id": str(task_id),
                    "input_rows": 1,
                    "predicted_rows": 1,
                    "prediction_file": "artifacts/cb_data_result.csv",
                    "device": "cpu",
                },
                "artifacts": [
                    {"name": "cb_data_result.csv", "path": "artifacts/cb_data_result.csv"},
                ],
            },
            "output_file_ids": file_ids,
        }

    monkeypatch.setattr("app.tasks.executor.TaskExecutor.execute", fake_execute)

    await worker_tasks._execute_tool_task_impl(str(task_id), str(version_id))

    async with worker_standard_db_factory() as db:
        task_output = (
            await db.execute(select(TaskOutputModel).where(TaskOutputModel.task_id == task_id))
        ).scalar_one()
        artifact_version_ids = task_output.result["standard_artifacts"][
            "artifact_version_ids_by_ref"
        ]
        version_records = (
            await db.execute(
                select(ArtifactVersionModel)
                .options(selectinload(ArtifactVersionModel.files))
                .where(ArtifactVersionModel.id.in_(artifact_version_ids.values()))
            )
        ).scalars().all()
        version_records_by_id = {record.id: record for record in version_records}
        lineage_count = await db.scalar(select(func.count(ArtifactLineage.id)))

    assert set(artifact_version_ids) == {"properties", "report"}
    version_record = version_records_by_id[artifact_version_ids["properties"]]
    report_record = version_records_by_id[artifact_version_ids["report"]]

    assert version_record.manifest_json["type"] == "molecule_table@1"
    assert version_record.manifest_json["metadata"] == expect_molp_pc_scientific_metadata(
        source_task_id=str(task_id),
        row_count=1,
        property_columns=["F20"],
    )
    assert report_record.manifest_json["type"] == "run_report@1"
    assert report_record.manifest_json["metadata"] == expect_molp_pc_report_metadata(
        source_task_id=str(task_id)
    )
    report_payload = json.loads(Path(report_record.storage_key).read_text(encoding="utf-8"))
    assert report_payload["scientific_interpretation"]["prediction_kind"] == "basic_admet_prediction"
    assert report_payload["scientific_interpretation"]["model_name"] == "MolP-PC"
    assert lineage_count == 1
    assert {file.role for file in version_record.files} == {"table_file", "metadata_json"}
    assert {file.role for file in report_record.files} == {"report_json"}
    assert len(task_output.file_ids) == 3


@pytest.mark.asyncio
async def test_worker_standardizes_legacy_msign_outputs(
    worker_standard_db_factory,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
):
    await _disable_notifications(monkeypatch)
    monkeypatch.setattr("app.database.session.async_session_factory", worker_standard_db_factory)

    async with worker_standard_db_factory() as db:
        task, version = await _seed_task(
            db,
            tool_config={
                "type": "ssh_job",
                "tool_package_manifest": _molecule_table_manifest(
                    slug="msign-affinity-prediction",
                    output_name="affinity",
                ),
            },
        )
        prediction_file = await _seed_output_file(
            db,
            task=task,
            tmp_path=tmp_path,
            relative_path="artifacts/prediction.json",
            content=b"{}",
            content_type="application/json",
        )
        file_ids = [prediction_file.id]
        task_id = task.id
        version_id = version.id
        await db.commit()

    async def fake_execute(self):
        return {
            "success": True,
            "result": {
                "success": True,
                "message": "MSIGN affinity prediction completed",
                "outputs": {
                    "complex_id": "1A2B_generated_001",
                    "prediction": {
                        "predicted_affinity": 8.19,
                        "predicted_ligand_to_pocket": 11.15,
                        "predicted_pocket_to_ligand": 5.22,
                        "scale": "pKa/pKi-like binding affinity score",
                    },
                    "model_name": "full_finetune_model.pt",
                    "distance_angstrom": 5.0,
                    "device": "cpu",
                },
                "artifacts": [
                    {"name": "prediction.json", "path": "artifacts/prediction.json"},
                ],
            },
            "output_file_ids": file_ids,
        }

    monkeypatch.setattr("app.tasks.executor.TaskExecutor.execute", fake_execute)

    await worker_tasks._execute_tool_task_impl(str(task_id), str(version_id))

    async with worker_standard_db_factory() as db:
        task_output = (
            await db.execute(select(TaskOutputModel).where(TaskOutputModel.task_id == task_id))
        ).scalar_one()
        artifact_version_id = task_output.result["standard_artifacts"][
            "artifact_version_ids_by_ref"
        ]["affinity"]
        version_record = (
            await db.execute(
                select(ArtifactVersionModel)
                .options(selectinload(ArtifactVersionModel.files))
                .where(ArtifactVersionModel.id == artifact_version_id)
            )
        ).scalar_one()

    assert version_record.manifest_json["type"] == "molecule_table@1"
    assert {file.role for file in version_record.files} == {"table_file", "metadata_json"}
    assert len(task_output.file_ids) == 3


@pytest.mark.asyncio
async def test_worker_persists_builtin_standard_outputs(
    worker_standard_db_factory,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
):
    await _disable_notifications(monkeypatch)
    monkeypatch.setattr("app.database.session.async_session_factory", worker_standard_db_factory)

    async with worker_standard_db_factory() as db:
        task, version = await _seed_task(
            db,
            tool_config={
                "type": "builtin",
                "builtin_slug": "builtin-protein-preparation",
                "artifacts": {
                    "outputs": [
                        {"name": "pocket", "type": "binding_pocket@1", "cardinality": "one"},
                    ]
                },
            },
        )
        residue = await _seed_output_file(
            db,
            task=task,
            tmp_path=tmp_path,
            relative_path="artifacts/pocket/residue.pdb",
            content=b"residue",
        )
        atom = await _seed_output_file(
            db,
            task=task,
            tmp_path=tmp_path,
            relative_path="artifacts/pocket/atom.pdb",
            content=b"atom",
        )
        metadata = await _seed_output_file(
            db,
            task=task,
            tmp_path=tmp_path,
            relative_path="artifacts/pocket/metadata.json",
            content=b"{}",
        )
        file_ids = [residue.id, atom.id, metadata.id]
        result_payload = {
            "result_version": "aidd.platform/result",
            "artifacts": {
                "pocket": {
                    "name": "Top pocket",
                    "type": "binding_pocket@1",
                    "files": {
                        "residue_pocket_pdb": {
                            "path": "artifacts/pocket/residue.pdb",
                            "sha256": residue.sha256,
                        },
                        "atom_pocket_pdb": {
                            "path": "artifacts/pocket/atom.pdb",
                            "sha256": atom.sha256,
                        },
                        "pocket_metadata_json": {
                            "path": "artifacts/pocket/metadata.json",
                            "sha256": metadata.sha256,
                        },
                    },
                }
            },
        }
        task_id = task.id
        version_id = version.id
        await db.commit()

    async def fake_execute(self):
        return {"success": True, "result": result_payload, "output_file_ids": file_ids}

    monkeypatch.setattr("app.tasks.executor.TaskExecutor.execute", fake_execute)

    await worker_tasks._execute_tool_task_impl(str(task_id), str(version_id))

    async with worker_standard_db_factory() as db:
        task_output = (
            await db.execute(select(TaskOutputModel).where(TaskOutputModel.task_id == task_id))
        ).scalar_one()
        artifact_count = await db.scalar(select(func.count(ArtifactVersionModel.id)))

    assert artifact_count == 1
    assert task_output.result["standard_artifacts"]["artifact_version_ids_by_ref"]["pocket"]


@pytest.mark.asyncio
async def test_worker_keeps_legacy_outputs_when_no_v2_manifest(
    worker_standard_db_factory,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
):
    await _disable_notifications(monkeypatch)
    monkeypatch.setattr("app.database.session.async_session_factory", worker_standard_db_factory)

    async with worker_standard_db_factory() as db:
        task, version = await _seed_task(db, tool_config={"type": "python_script"})
        output_file = await _seed_output_file(
            db,
            task=task,
            tmp_path=tmp_path,
            relative_path="legacy/output.txt",
            content=b"legacy",
        )
        task_id = task.id
        version_id = version.id
        file_id = output_file.id
        await db.commit()

    async def fake_execute(self):
        return {"success": True, "result": {"ok": True}, "output_file_ids": [file_id]}

    monkeypatch.setattr("app.tasks.executor.TaskExecutor.execute", fake_execute)

    await worker_tasks._execute_tool_task_impl(str(task_id), str(version_id))

    async with worker_standard_db_factory() as db:
        task_output = (
            await db.execute(select(TaskOutputModel).where(TaskOutputModel.task_id == task_id))
        ).scalar_one()
        artifact_count = await db.scalar(select(func.count(ArtifactVersionFileModel.id)))

    assert task_output.file_ids == [file_id]
    assert "standard_artifacts" not in task_output.result
    assert artifact_count == 0


