"""RDKit ligand preparation behavior tests."""

from __future__ import annotations

from pathlib import Path

import pytest

from app.chemistry.ligand_preparation import prepare_ligand_library
from app.schemas.ligand_preparation import LigandPreparationOptions


def test_ligand_preparation_normalizes_filters_and_deduplicates(tmp_path: Path) -> None:
    source = tmp_path / "molecules.smi"
    source.write_text(
        "CCO ethanol\n"
        "C[NH+](C)C.Cl dimethylammonium\n"
        "C[NH+](C)C.Cl duplicate\n"
        "not-a-smiles broken\n",
        encoding="utf-8",
    )

    result = prepare_ligand_library(
        source,
        LigandPreparationOptions(
            min_molecular_weight=50,
            max_molecular_weight=80,
            remove_pains=True,
            remove_duplicates=True,
            generate_3d=True,
        ),
    )

    assert [record.name for record in result.records] == ["dimethylammonium"]
    assert result.records[0].canonical_smiles == "CN(C)C"
    assert result.records[0].inchi_key
    assert result.records[0].has_3d is True
    assert result.stats == {
        "input_count": 4,
        "valid_count": 3,
        "output_count": 1,
        "invalid_count": 1,
        "filtered_by_molecular_weight": 1,
        "filtered_by_pains": 0,
        "filtered_by_duplicate": 1,
        "filtered_by_3d_failure": 0,
        "filtered_by_inchikey_failure": 0,
        "generated_3d_count": 1,
        "preserved_3d_count": 0,
        "no_3d_count": 0,
    }


def test_ligand_preparation_drops_molecules_without_inchikey_or_3d(
    tmp_path: Path,
    monkeypatch,
) -> None:
    source = tmp_path / "molecules.txt"
    source.write_text("CCO ethanol\n", encoding="utf-8")

    monkeypatch.setattr(
        "app.chemistry.ligand_preparation._molecule_inchi_key",
        lambda _molecule: "",
    )

    result = prepare_ligand_library(source, LigandPreparationOptions())

    assert result.records == ()
    assert result.stats["filtered_by_inchikey_failure"] == 1


def test_ligand_preparation_skips_smiles_reader_failures_and_continues(
    tmp_path: Path,
    monkeypatch,
) -> None:
    from app.chemistry.ligand_preparation import _RDKitBackend

    source = tmp_path / "molecules.smi"
    source.write_text("CCO reader-failure\nCCN valid\n", encoding="utf-8")
    original_reader = _RDKitBackend.molecule_from_smiles

    def read_molecule(backend, smiles: str):
        if smiles == "CCO":
            raise ValueError("molecule parse failed")
        return original_reader(backend, smiles)

    monkeypatch.setattr(_RDKitBackend, "molecule_from_smiles", read_molecule)

    result = prepare_ligand_library(
        source,
        LigandPreparationOptions(generate_3d=False),
    )

    assert [record.name for record in result.records] == ["valid"]
    assert result.stats["invalid_count"] == 1
    assert result.rejected_records[0]["reason"] == "molecule_read_failed"


def test_ligand_preparation_counts_inchikey_exceptions_as_key_failures(
    tmp_path: Path,
    monkeypatch,
) -> None:
    source = tmp_path / "molecules.smi"
    source.write_text("CCO ethanol\n", encoding="utf-8")

    def fail_inchikey(_molecule):
        raise RuntimeError("InChI backend failed")

    monkeypatch.setattr(
        "app.chemistry.ligand_preparation._molecule_inchi_key",
        fail_inchikey,
    )

    result = prepare_ligand_library(source, LigandPreparationOptions())

    assert result.records == ()
    assert result.stats["filtered_by_inchikey_failure"] == 1
    assert result.stats["invalid_count"] == 0
    assert result.rejected_records[0]["reason"] == "inchikey_failed"


def test_ligand_preparation_skips_3d_generation_exceptions_and_continues(
    tmp_path: Path,
    monkeypatch,
) -> None:
    from app.chemistry.ligand_preparation import _RDKitBackend

    source = tmp_path / "molecules.smi"
    source.write_text("CCO failed\nCCCC valid\n", encoding="utf-8")
    original_generator = _RDKitBackend.generate_3d

    def generate_conformer(backend, molecule, options):
        if molecule.GetNumHeavyAtoms() == 3:
            raise RuntimeError("conformer generation failed")
        return original_generator(backend, molecule, options)

    monkeypatch.setattr(_RDKitBackend, "generate_3d", generate_conformer)

    result = prepare_ligand_library(source, LigandPreparationOptions())

    assert [record.name for record in result.records] == ["valid"]
    assert result.stats["filtered_by_3d_failure"] == 1
    assert result.rejected_records[0]["reason"] == "3d_generation_failed"


def _sdf_block(smiles: str, name: str, *, three_d: bool) -> str:
    from rdkit import Chem
    from rdkit.Chem import AllChem

    molecule = Chem.MolFromSmiles(smiles)
    assert molecule is not None
    molecule = Chem.AddHs(molecule)
    if three_d:
        assert AllChem.EmbedMolecule(molecule, randomSeed=7) == 0
    else:
        AllChem.Compute2DCoords(molecule)
    molecule = Chem.RemoveHs(molecule)
    molecule.SetProp("_Name", name)
    return Chem.MolToMolBlock(molecule) + "$$$$\n"


def test_ligand_preparation_reads_multirecord_sdf_and_reports_bad_records(
    tmp_path: Path,
) -> None:
    source = tmp_path / "library.sdf"
    source.write_text(
        _sdf_block("CCO", "ethanol", three_d=True)
        + _sdf_block("CCN", "ethylamine", three_d=False)
        + "this is not a mol block\n$$$$\n",
        encoding="utf-8",
    )

    result = prepare_ligand_library(
        source,
        LigandPreparationOptions(
            remove_pains=False,
            generate_3d=True,
            preserve_existing_3d=True,
        ),
        max_records=200,
    )

    assert result.stats["input_count"] == 3
    assert result.stats["output_count"] == 2
    assert result.stats["invalid_count"] == 1
    assert result.stats["preserved_3d_count"] == 1
    assert result.stats["generated_3d_count"] == 1
    assert result.rejected_records[0]["reason"] == "sdf_record_parse_failed"
    assert {record.name for record in result.records} == {"ethanol", "ethylamine"}


def test_ligand_preparation_preserves_disconnected_linker_fragments(
    tmp_path: Path,
) -> None:
    source = tmp_path / "linker.sdf"
    source.write_text(
        _sdf_block("c1ccccc1.C1CCNCC1", "two-fragments", three_d=False),
        encoding="utf-8",
    )

    result = prepare_ligand_library(
        source,
        LigandPreparationOptions(
            remove_disconnected_fragments=False,
            remove_pains=False,
            generate_3d=False,
            drop_3d_failures=False,
        ),
    )

    assert len(result.records) == 1
    assert "." in result.records[0].canonical_smiles
    assert result.records[0].has_3d is False


def test_ligand_preparation_rejects_uploads_over_sync_limit(tmp_path: Path) -> None:
    from app.common.exceptions import ValidationException

    source = tmp_path / "many.smi"
    source.write_text("CCO\nCCN\nCCC\n", encoding="utf-8")

    with pytest.raises(
        ValidationException,
        match="单次最多处理 2 个分子，当前文件包含 3 个",
    ):
        prepare_ligand_library(
            source,
            LigandPreparationOptions(generate_3d=False),
            max_records=2,
        )


def test_prepared_molecule_table_csv_has_smiles_and_3d_flag(tmp_path: Path) -> None:
    from app.chemistry.ligand_preparation import prepared_molecule_table_csv

    source = tmp_path / "molecules.smi"
    source.write_text("CCO ethanol\n", encoding="utf-8")
    result = prepare_ligand_library(
        source,
        LigandPreparationOptions(generate_3d=False, drop_3d_failures=False),
    )

    text = prepared_molecule_table_csv(result).decode("utf-8")
    header, row = text.splitlines()[:2]
    assert header.split(",")[:5] == [
        "molecule_id",
        "name",
        "source_index",
        "source_format",
        "smiles",
    ]
    assert "canonical_smiles" in header
    assert header.split(",")[-2:] == ["sdf_index_3d", "sdf_index_2d"]
    assert ",ethanol," in row
    assert ",false" in row


def test_ligand_preparation_keeps_2d_molecule_when_3d_embedding_fails(
    tmp_path: Path,
) -> None:
    from unittest.mock import patch

    from app.chemistry import ligand_preparation as module

    source = tmp_path / "salts.smi"
    source.write_text("CCO\nCCN\n", encoding="utf-8")

    def _fail_3d(self, molecule, options) -> bool:  # noqa: ANN001
        return False

    with patch.object(module._RDKitBackend, "generate_3d", _fail_3d):
        result = prepare_ligand_library(
            source,
            LigandPreparationOptions(
                remove_disconnected_fragments=False,
                remove_pains=False,
                generate_3d=True,
                drop_3d_failures=False,
            ),
        )

    assert len(result.records) == 2
    assert all(not record.has_3d for record in result.records)
    assert result.stats["no_3d_count"] == 2


def test_prepared_molecule_table_csv_tracks_sdf_record_indices() -> None:
    from app.chemistry.ligand_preparation import (
        LigandPreparationResult,
        PreparedLigandRecord,
        prepared_molecule_table_csv,
    )

    def _record(index: int, *, has_3d: bool) -> PreparedLigandRecord:
        return PreparedLigandRecord(
            source_index=index,
            name=f"mol_{index}",
            input_smiles="CCO",
            canonical_smiles="CCO",
            inchi_key=f"key-{index}",
            molecular_weight=46.07,
            formal_charge=0,
            heavy_atoms=3,
            has_3d=has_3d,
            molecule=None,
        )

    result = LigandPreparationResult(
        records=(
            _record(1, has_3d=True),
            _record(2, has_3d=False),
            _record(3, has_3d=True),
        ),
        stats={},
        backend_name="rdkit",
        backend_version="test",
    )

    rows = prepared_molecule_table_csv(result).decode("utf-8").splitlines()
    import csv
    import io

    parsed = list(csv.DictReader(io.StringIO("\n".join(rows))))
    assert [row["sdf_index_3d"] for row in parsed] == ["1", "", "2"]
    assert [row["sdf_index_2d"] for row in parsed] == ["1", "2", "3"]


def test_ligand_preparation_preserves_linker_and_salt_fragments(tmp_path: Path) -> None:
    from rdkit import Chem

    linker = Chem.MolFromSmiles("c1ccccc1.c1ccncc1")
    salt = Chem.MolFromSmiles("C[NH+](C)C.Cl")
    assert linker is not None and salt is not None
    source = tmp_path / "fragments.sdf"
    source.write_text(
        Chem.MolToMolBlock(linker) + "$$$$\n" + Chem.MolToMolBlock(salt) + "$$$$\n",
        encoding="utf-8",
    )

    result = prepare_ligand_library(
        source,
        LigandPreparationOptions(
            remove_disconnected_fragments=False,
            remove_pains=False,
            generate_3d=False,
        ),
    )

    assert len(result.records) == 2
    assert "." in result.records[0].canonical_smiles
    assert result.records[0].heavy_atoms == 12
    assert "." in result.records[1].canonical_smiles
