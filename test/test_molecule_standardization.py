"""Upload-standardization service tests."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest
import pytest_asyncio
from sqlalchemy import select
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
    User,
)
from app.models.users import UserRole, UserStatus
from app.services.artifacts import create_artifact
from app.services.molecule_standardization import (
    is_standardizable_upload,
    standardize_uploaded_molecule_artifact,
)


@pytest_asyncio.fixture
async def standard_db() -> AsyncSession:
    engine = create_async_engine(
        "sqlite+aiosqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    factory = async_sessionmaker(engine, expire_on_commit=False, autoflush=False)
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    async with factory() as session:
        yield session
    await engine.dispose()


async def _seed_project(db: AsyncSession) -> tuple[User, Project]:
    user = User(
        email="molecule-standardization@example.com",
        password_hash="hashed",
        role=UserRole.USER.value,
        status=UserStatus.ACTIVE.value,
    )
    organization = Organization(name="Standardization Lab", slug="standardization-lab")
    db.add_all([user, organization])
    await db.flush()
    project = Project(
        organization_id=organization.id,
        created_by=user.id,
        name="Standardization",
        status="active",
    )
    db.add(project)
    await db.commit()
    return user, project


def _sdf_block(smiles: str, name: str, *, three_d: bool) -> str:
    from rdkit import Chem
    from rdkit.Chem import AllChem

    molecule = Chem.MolFromSmiles(smiles)
    assert molecule is not None
    molecule = Chem.AddHs(molecule)
    if three_d:
        assert AllChem.EmbedMolecule(molecule, randomSeed=11) == 0
    else:
        AllChem.Compute2DCoords(molecule)
    molecule = Chem.RemoveHs(molecule)
    molecule.SetProp("_Name", name)
    return Chem.MolToMolBlock(molecule) + "$$$$\n"


def test_is_standardizable_upload_only_accepts_molecule_types() -> None:
    assert is_standardizable_upload("ligand_structure", "library.sdf") is True
    assert is_standardizable_upload("ligand_structure", "protein.pdb") is True
    assert is_standardizable_upload("molecule_table", "compounds.csv") is True
    assert is_standardizable_upload("protein_structure", "protein.pdb") is False
    assert is_standardizable_upload("ligand_structure", "notes.txt") is False


@pytest.mark.asyncio
async def test_standardize_uploaded_sdf_creates_table_ligand_and_report(
    standard_db: AsyncSession,
) -> None:
    user, project = await _seed_project(standard_db)
    content = (
        _sdf_block("CCO", "ethanol", three_d=True)
        + _sdf_block("CCN", "ethylamine", three_d=False)
        + "not a mol block\n$$$$\n"
    ).encode("utf-8")
    artifact = await create_artifact(
        standard_db,
        project=project,
        user=user,
        filename="library.sdf",
        content=content,
        content_type="chemical/x-mdl-sdfile",
        artifact_type="ligand_structure",
        semantic_type="ligand_structure",
        standard_type="ligand_structure",
        standard_version=1,
    )

    summary = await standardize_uploaded_molecule_artifact(
        standard_db,
        project=project,
        user=user,
        artifact=artifact,
        content=content,
        filename="library.sdf",
    )

    assert summary is not None
    assert summary["status"] == "partial"
    assert summary["input_count"] == 3
    assert summary["output_count"] == 2
    assert summary["valid_count"] == 2
    assert summary["rejected_count"] == 1
    assert summary["rejection_reasons"] == {"sdf_record_parse_failed": 1}
    assert summary["table_artifact_id"]
    assert summary["ligand_artifact_id"]
    assert summary["report_artifact_id"]

    artifacts = (
        await standard_db.execute(
            select(Artifact).order_by(Artifact.standard_type, Artifact.name)
        )
    ).scalars().all()
    assert {artifact.standard_type for artifact in artifacts} == {
        "ligand_structure",
        "molecule_table",
        "run_report",
    }

    table = next(item for item in artifacts if item.standard_type == "molecule_table")
    table_version = (
        await standard_db.execute(
            select(ArtifactVersion)
            .options(selectinload(ArtifactVersion.files))
            .where(ArtifactVersion.artifact_id == table.id)
        )
    ).scalar_one()
    assert {file.role for file in table_version.files} == {
        "table_file",
        "metadata_json",
    }
    ligand = next(item for item in artifacts if item.standard_type == "ligand_structure")
    ligand_version = (
        await standard_db.execute(
            select(ArtifactVersion)
            .options(selectinload(ArtifactVersion.files))
            .where(ArtifactVersion.artifact_id == ligand.id)
        )
    ).scalar_one()
    ligand_roles = {file.role for file in ligand_version.files}
    assert {"structure_file", "structure_3d_sdf", "structure_2d_sdf", "metadata_json"} <= ligand_roles

    report = next(item for item in artifacts if item.standard_type == "run_report")
    report_version = (
        await standard_db.execute(
            select(ArtifactVersion).where(ArtifactVersion.artifact_id == report.id)
        )
    ).scalar_one()
    report_payload = report_version.summary_json
    assert isinstance(report_payload, dict)
    assert report_payload["status"] == "partial"
    assert report_payload["rejected_records"][0]["reason"] == "sdf_record_parse_failed"

    lineage_count = len(
        (
            await standard_db.execute(
                select(ArtifactLineage).where(
                    ArtifactLineage.input_version_id == artifact.latest_version_id
                )
            )
        ).scalars().all()
    )
    assert lineage_count == 3


@pytest.mark.asyncio
async def test_standardize_all_invalid_records_reports_failure_without_derived_files(
    standard_db: AsyncSession,
) -> None:
    user, project = await _seed_project(standard_db)
    content = b"not a mol block\n$$$$\n"
    artifact = await create_artifact(
        standard_db,
        project=project,
        user=user,
        filename="broken.sdf",
        content=content,
        content_type="chemical/x-mdl-sdfile",
        artifact_type="ligand_structure",
        semantic_type="ligand_structure",
        standard_type="ligand_structure",
        standard_version=1,
    )

    summary = await standardize_uploaded_molecule_artifact(
        standard_db,
        project=project,
        user=user,
        artifact=artifact,
        content=content,
        filename="broken.sdf",
    )

    assert summary is not None
    assert summary["status"] == "failed"
    assert summary["error"]
    assert summary["output_count"] == 0
    assert summary["table_artifact_id"] is None
    assert summary["ligand_artifact_id"] is None
    assert summary["report_artifact_id"]


def test_ligand_metadata_marks_mixed_and_preserved_3d_sources() -> None:
    from types import SimpleNamespace

    from app.services.molecule_standardization import _ligand_metadata

    artifact = SimpleNamespace(id="source-1", name="library.sdf")
    record = SimpleNamespace(name="mol-a", canonical_smiles="C", molecular_weight=16.0)

    mixed = _ligand_metadata(
        artifact=artifact,
        result=SimpleNamespace(
            stats={
                "output_count": 2,
                "generated_3d_count": 1,
                "preserved_3d_count": 1,
            },
            records=[record, record],
        ),
        source_format="sdf",
    )
    assert mixed["ligand_id"] == "library:source-1"
    assert mixed["structure_3d_source"] == "rdkit_generated_3d"

    single = _ligand_metadata(
        artifact=artifact,
        result=SimpleNamespace(
            stats={
                "output_count": 1,
                "generated_3d_count": 0,
                "preserved_3d_count": 1,
            },
            records=[record],
        ),
        source_format="sdf",
    )
    assert single["ligand_id"] == "mol-a"
    assert single["structure_3d_source"] == "pubchem_3d"


def test_standardization_warnings_ignore_dead_3d_failure_branch() -> None:
    from types import SimpleNamespace

    from app.services.molecule_standardization import _standardization_warnings

    warnings = _standardization_warnings(
        SimpleNamespace(
            stats={
                "no_3d_count": 2,
                "filtered_by_duplicate": 0,
                "filtered_by_3d_failure": 5,
            }
        )
    )

    assert warnings == ["2 个分子没有 3D 构象，已保留为 2D"]
