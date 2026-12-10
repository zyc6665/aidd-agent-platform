"""AIDD builtin tool unit tests."""

from __future__ import annotations

import csv
import hashlib
import io
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[1]
BACKEND_ROOT = PROJECT_ROOT / "apps" / "api"
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from app.tools import builtin_tools  # noqa: E402
from app.tools.capabilities import AIDD_TOOL_CAPABILITIES  # noqa: E402
from app.common.exceptions import ValidationException  # noqa: E402
from app.execution.result_parser import parse_standard_result  # noqa: E402
from app.execution.standard_contracts import DeclaredArtifactOutput  # noqa: E402
from app.protein_preparation.engine import OpenSourcePreparationUnavailable  # noqa: E402


def test_sdf_to_smiles_csv_uses_molp_compatible_header() -> None:
    content = builtin_tools._smiles_csv_content(["CCO"]).decode("utf-8")

    assert content == "SMILES,id\nCCO,mol_1\n"


def test_builtin_sdf_conversion_normalizes_missing_header_line() -> None:
    sdf_content = b"""RDKit          3D

  3  2  0  0  0  0            999 V2000
    0.0000    0.0000    0.0000 C   0  0  0  0  0  0  0  0  0  0  0  0
    1.2000    0.0000    0.0000 O   0  0  0  0  0  0  0  0  0  0  0  0
    0.0000    1.1000    0.0000 N   0  0  0  0  0  0  0  0  0  0  0  0
  1  2  1  0
  1  3  1  0
M  END
$$$$
"""

    normalized = builtin_tools._first_sdf_record_bytes(sdf_content)
    lines = normalized.splitlines()
    counts_index = next(index for index, line in enumerate(lines) if b"V2000" in line)

    assert counts_index == 3
    assert normalized.endswith(b"$$$$\n")


def test_convert_sdf_to_smiles_rejects_openbabel_title_only_output(
    tmp_path: Path,
    monkeypatch,
) -> None:
    sdf_path = tmp_path / "ligand.sdf"
    sdf_path.write_text("mock sdf", encoding="utf-8")
    monkeypatch.setattr(
        builtin_tools.subprocess,
        "run",
        lambda *args, **kwargs: SimpleNamespace(returncode=0, stdout="\tRDKit          3D\n", stderr=""),
    )

    with pytest.raises(ValidationException, match="未返回任何 SMILES"):
        builtin_tools.convert_sdf_to_smiles_with_tool(sdf_path)


def test_sdf_to_smiles_csv_builtin_emits_standard_molecule_table(
    tmp_path: Path,
    monkeypatch,
) -> None:
    sdf_path = tmp_path / "ligand.sdf"
    sdf_path.write_text("mock sdf", encoding="utf-8")
    monkeypatch.setattr(builtin_tools, "parse_sdf_smiles", lambda _text: ["CCO"])

    result = builtin_tools._run_sdf_to_smiles_csv_tool(
        {
            "ligand_structure@1": builtin_tools.BuiltinToolFile(
                file_id="ligand-file",
                filename="ligand.sdf",
                path=sdf_path,
                content_type="chemical/x-mdl-sdfile",
            )
        }
    )

    artifacts = {artifact.filename: artifact for artifact in result.artifacts}
    assert "ligand_smiles.csv" in artifacts
    assert "ligand_smiles_metadata.json" in artifacts
    assert artifacts["ligand_smiles.csv"].content.decode("utf-8") == "SMILES,id\nCCO,mol_1\n"
    assert result.standard_result is not None
    molecules = result.standard_result["artifacts"]["molecules"]
    assert molecules["type"] == "molecule_table@1"
    assert set(molecules["files"]) == {"table_file", "metadata_json"}
    assert molecules["metadata"]["molecule_id_field"] == "id"


def test_sdf_to_smiles_csv_builtin_converts_all_ligand_files(
    tmp_path: Path,
    monkeypatch,
) -> None:
    sdf_paths = [tmp_path / "ligand_1.sdf", tmp_path / "ligand_2.sdf"]
    for index, sdf_path in enumerate(sdf_paths, start=1):
        sdf_path.write_text(f"mock sdf {index}", encoding="utf-8")
    monkeypatch.setattr(
        builtin_tools,
        "parse_sdf_smiles",
        lambda content: {"mock sdf 1": ["CCO"], "mock sdf 2": ["CCN"]}[content],
    )

    result = builtin_tools._run_sdf_to_smiles_csv_tool(
        {
            "ligand_structure@1": builtin_tools.BuiltinToolFile(
                file_id="ligand-file-1",
                filename="ligand_1.sdf",
                path=sdf_paths[0],
                content_type="chemical/x-mdl-sdfile",
            ),
            "ligand_structure@1:2": builtin_tools.BuiltinToolFile(
                file_id="ligand-file-2",
                filename="ligand_2.sdf",
                path=sdf_paths[1],
                content_type="chemical/x-mdl-sdfile",
            ),
        }
    )

    table = next(artifact for artifact in result.artifacts if artifact.filename.endswith(".csv"))
    assert table.content.decode("utf-8") == "SMILES,id\nCCO,mol_1\nCCN,mol_2\n"
    assert result.standard_result["artifacts"]["molecules"]["metadata"]["row_count"] == 2


def test_sdf_to_pdb_builtin_emits_standard_ligand_structure(
    tmp_path: Path,
    monkeypatch,
) -> None:
    sdf_path = tmp_path / "ligand.sdf"
    sdf_path.write_text("mock sdf", encoding="utf-8")
    monkeypatch.setattr(
        builtin_tools,
        "convert_sdf_to_pdb_with_tool",
        lambda _path: b"HETATM    1  C   LIG A   1       0.000   0.000   0.000\nEND\n",
    )

    result = builtin_tools._run_sdf_to_pdb_tool(
        {
            "ligand_structure@1": builtin_tools.BuiltinToolFile(
                file_id="ligand-file",
                filename="ligand.sdf",
                path=sdf_path,
                content_type="chemical/x-mdl-sdfile",
            )
        }
    )

    artifacts = {artifact.filename: artifact for artifact in result.artifacts}
    assert "ligand_ligand.pdb" in artifacts
    assert result.standard_result is not None
    ligand = result.standard_result["artifacts"]["ligand"]
    assert ligand["type"] == "ligand_structure@1"
    assert set(ligand["files"]) == {"structure_file"}
    assert ligand["metadata"]["ligand_id"] == "ligand"


def test_ligand_preparation_builtin_emits_parseable_standard_artifacts(
    tmp_path: Path,
) -> None:
    source = tmp_path / "molecules.smi"
    source.write_text("CCO ethanol\nnot-a-smiles broken\n", encoding="utf-8")

    result = builtin_tools._run_ligand_preparation_tool(
        {
            "molecule_table@1": builtin_tools.BuiltinToolFile(
                file_id="molecule-file",
                filename=source.name,
                path=source,
                content_type="chemical/x-daylight-smiles",
            )
        },
        params={"options": {"conformer_seed": 17}},
    )

    artifacts = {artifact.filename: artifact for artifact in result.artifacts}
    assert set(artifacts) == {
        "normalized_molecules.csv",
        "prepared_ligands.sdf",
        "ligand_preparation_report.json",
        "normalized_molecules_metadata.json",
    }
    report = json.loads(artifacts["ligand_preparation_report.json"].content)
    assert report["stats"]["input_count"] == 2
    assert report["stats"]["output_count"] == 1
    assert report["rejected_records"][0]["reason"] == "invalid_smiles"

    sdf_content = artifacts["prepared_ligands.sdf"].content.decode("utf-8")
    assert "$$$$" in sdf_content
    from rdkit import Chem

    supplier = Chem.ForwardSDMolSupplier(io.BytesIO(artifacts["prepared_ligands.sdf"].content))
    prepared_mol = next(molecule for molecule in supplier if molecule is not None)
    assert prepared_mol.GetNumConformers() == 1
    assert prepared_mol.GetConformer().Is3D()

    output_dir = tmp_path / "outputs"
    output_dir.mkdir()
    for artifact in result.artifacts:
        (output_dir / artifact.filename).write_bytes(artifact.content)
    standard_result_path = output_dir / "result.json"
    standard_result_path.write_text(json.dumps(result.standard_result), encoding="utf-8")
    parsed = parse_standard_result(
        result_path=standard_result_path,
        output_dir=output_dir,
        declared_outputs=[
            DeclaredArtifactOutput(name="molecules", type="molecule_table@1"),
            DeclaredArtifactOutput(name="ligands", type="ligand_structure@1"),
            DeclaredArtifactOutput(name="report", type="run_report@1"),
        ],
    )

    assert {artifact.output_name for artifact in parsed.artifacts} == {
        "molecules",
        "ligands",
        "report",
    }
    assert {relation["type"] for relation in parsed.relations} == {"describes", "derived_from"}


def test_rdkit_conformer_builtin_repairs_ligand_structure_input(tmp_path: Path) -> None:
    from rdkit import Chem

    source = tmp_path / "ligand.sdf"
    molecule = Chem.MolFromSmiles("CCO")
    molecule.SetProp("_Name", "ethanol")
    source.write_text(Chem.MolToMolBlock(molecule) + "$$$$\n", encoding="utf-8")

    result = builtin_tools._run_rdkit_conformer_tool(
        {
            "ligand_structure@1": builtin_tools.BuiltinToolFile(
                file_id="ligand-file",
                filename=source.name,
                path=source,
                content_type="chemical/x-mdl-sdfile",
            )
        },
        params={"options": {"conformer_seed": 23}},
    )

    artifacts = {artifact.filename: artifact for artifact in result.artifacts}
    assert set(artifacts) == {"conformers.sdf", "conformer_report.json"}
    supplier = Chem.ForwardSDMolSupplier(io.BytesIO(artifacts["conformers.sdf"].content))
    prepared_mol = next(mol for mol in supplier if mol is not None)
    assert prepared_mol.GetNumConformers() == 1
    assert prepared_mol.GetConformer().Is3D()
    assert result.standard_result["artifacts"]["ligand"]["type"] == "ligand_structure@1"


def test_placeholder_scientific_capabilities_are_not_executable() -> None:
    placeholder_slugs = {
        "builtin-admet-prediction",
        "builtin-toxicity-prediction",
        "builtin-synthetic-accessibility",
        "builtin-molecular-dynamics",
        "builtin-interaction-analysis",
    }

    assert not (placeholder_slugs & set(AIDD_TOOL_CAPABILITIES))


def test_headerless_smiles_table_is_tolerated(tmp_path: Path) -> None:
    """Pocket2Mol 产出的 ``SMILES.txt`` 没有表头，平台自己的工具不该拒绝它。"""
    table = tmp_path / "SMILES.txt"
    table.write_text("CCO\nNC(N)=O\n", encoding="utf-8")

    assert builtin_tools._read_smiles_from_csv(table) == ["CCO", "NC(N)=O"]
    # 行尾带分子名时只取第一列（.smi 的常见写法）。
    normalized = builtin_tools._normalize_smiles_list("CCO ligand-1\nNC(N)=O\n")
    assert normalized.splitlines() == ["smiles", "CCO", "NC(N)=O"]
    # 已有表头的 CSV 必须原样返回，不能被二次加表头。
    csv_text = "molecule_id,SMILES\nx,CCO\n"
    assert builtin_tools._normalize_smiles_list(csv_text) == csv_text


def test_rdkit_properties_builtin_emits_property_table_and_standard_result(
    tmp_path: Path,
    monkeypatch,
) -> None:
    class FakeBackend:
        name = "FakeRDKit"
        version = "0.0-test"

        def molecule_from_smiles(self, smiles: str):
            if smiles == "invalid":
                return None
            return {"smiles": smiles}

        def descriptors(self, molecule):
            smiles = molecule["smiles"]
            return {
                "molecular_weight": float(len(smiles) * 10),
                "logp": 1.5,
                "tpsa": 20.0,
                "hbd": 1,
                "hba": 2,
                "rotatable_bonds": 3,
                "heavy_atoms": len(smiles),
                "qed": 0.7,
                "lipinski_violations": 0,
            }

    monkeypatch.setattr(builtin_tools, "_rdkit_descriptor_backend", lambda: FakeBackend())
    csv_path = tmp_path / "molecules.csv"
    csv_path.write_text(
        "molecule_id,SMILES\nethanol,CCO\nbad,invalid\n",
        encoding="utf-8",
    )

    result = builtin_tools._run_rdkit_properties_tool(
        {
            "smiles_csv": builtin_tools.BuiltinToolFile(
                file_id="file-smiles",
                filename="molecules.csv",
                path=csv_path,
                content_type="text/csv",
            )
        }
    )

    artifacts = {artifact.filename: artifact for artifact in result.artifacts}
    assert "rdkit_properties.csv" in artifacts
    rows = list(csv.DictReader(io.StringIO(artifacts["rdkit_properties.csv"].content.decode("utf-8"))))
    assert rows[0]["molecular_weight"] == "30.0000"
    assert rows[0]["rdkit_status"] == "ok"
    assert rows[1]["rdkit_status"] == "invalid_smiles"
    assert result.standard_result is not None
    assert result.standard_result["result_version"] == "aidd.platform/result"
    properties = result.standard_result["artifacts"]["properties"]
    assert properties["type"] == "molecule_table@1"
    assert properties["metadata"]["valid_molecule_count"] == 1
    assert properties["metadata"]["invalid_molecule_count"] == 1

    output_dir = tmp_path / "output"
    output_dir.mkdir()
    for artifact in result.artifacts:
        (output_dir / artifact.filename).write_bytes(artifact.content)
    (output_dir / "result.json").write_text(
        json.dumps(result.standard_result, ensure_ascii=False),
        encoding="utf-8",
    )
    parsed = parse_standard_result(
        result_path=output_dir / "result.json",
        output_dir=output_dir,
        declared_outputs=[
            DeclaredArtifactOutput(name="properties", type="molecule_table@1"),
            DeclaredArtifactOutput(name="report", type="run_report@1", required=False),
        ],
    )
    assert [artifact.output_name for artifact in parsed.artifacts] == ["properties", "report"]


@pytest.mark.asyncio
async def test_run_builtin_tool_routes_rdkit_properties(monkeypatch, tmp_path: Path) -> None:
    csv_path = tmp_path / "molecules.csv"
    csv_path.write_text("SMILES,id\nCCO,mol_1\n", encoding="utf-8")
    called: dict[str, object] = {}

    def fake_handler(files, params=None):
        called["files"] = files
        called["params"] = params
        return builtin_tools.BuiltinToolResult()

    monkeypatch.setattr(builtin_tools, "_run_rdkit_properties_tool", fake_handler)

    await builtin_tools.run_builtin_tool(
        "builtin-rdkit-properties",
        {
            "smiles_csv": builtin_tools.BuiltinToolFile(
                file_id="file-smiles",
                filename="molecules.csv",
                path=csv_path,
                content_type="text/csv",
            )
        },
        params={"smiles_field": "SMILES"},
    )

    assert "smiles_csv" in called["files"]
    assert called["params"] == {"smiles_field": "SMILES"}


@pytest.mark.asyncio
async def test_run_builtin_tool_routes_protein_preparation(monkeypatch, tmp_path: Path) -> None:
    source = tmp_path / "protein.pdb"
    source.write_text("ATOM      1  N   ALA A   1       0.000   0.000   0.000\nEND\n")
    called: dict[str, object] = {}

    def fake_handler(files, params=None):
        called["files"] = files
        called["params"] = params
        return builtin_tools.BuiltinToolResult()

    monkeypatch.setattr(builtin_tools, "_run_protein_preparation_tool", fake_handler)

    await builtin_tools.run_builtin_tool(
        "builtin-protein-preparation",
        {
            "protein_structure@1": builtin_tools.BuiltinToolFile(
                file_id="protein-file",
                filename="protein.pdb",
                path=source,
                content_type="chemical/x-pdb",
            )
        },
        params={"options": {"ph": 7.0}},
    )

    assert "protein_structure@1" in called["files"]
    assert called["params"] == {"options": {"ph": 7.0}}


def test_builtin_protein_preparation_emits_standard_result_v2(
    tmp_path: Path,
    monkeypatch,
) -> None:
    protein = tmp_path / "protein.pdb"
    protein.write_text(
        "ATOM      1  N   ALA A   1       0.000   0.000   0.000\n"
        "HETATM    2  O   HOH A 101       1.000   1.000   1.000\n"
        "END\n",
        encoding="utf-8",
    )

    def fake_convert(prepared_pdb: Path, receptor_pdbqt: Path, *, rigid: bool):
        assert rigid is True
        assert "HOH" not in prepared_pdb.read_text(encoding="utf-8")
        receptor_pdbqt.write_text("REMARK receptor pdbqt\n", encoding="utf-8")

    # 引擎只在环境里真的有 obabel 时才试图产出 receptor.pdbqt；CI 镜像没装 openbabel，
    # 所以这里要显式伪装「obabel 可用」，否则 fake_convert 根本不会被调用。
    monkeypatch.setattr(
        "app.protein_preparation.engine.shutil.which",
        lambda name: "/usr/bin/obabel" if name == "obabel" else None,
    )
    monkeypatch.setattr(
        "app.protein_preparation.engine.convert_prepared_pdb_to_pdbqt",
        fake_convert,
    )
    monkeypatch.setattr(
        "app.protein_preparation.engine._run_open_source_preparation",
        lambda *args, **kwargs: (_ for _ in ()).throw(
            OpenSourcePreparationUnavailable("test fallback")
        ),
    )

    result = builtin_tools._run_protein_preparation_tool(
        {
            "protein_structure@1": builtin_tools.BuiltinToolFile(
                file_id="file-protein",
                filename="protein.pdb",
                path=protein,
                content_type="chemical/x-pdb",
            )
        },
        params={
            "preparation_profile": "docking_v1",
            "options": {
                "ph": 7.4,
                "remove_water": True,
                "output_formats": ["prepared_pdb", "receptor_pdbqt"],
            },
            "advanced_options": {"chain_selection": ["A"]},
        },
    )

    assert result.standard_result is not None
    assert result.standard_result["result_version"] == "aidd.platform/result"
    prepared = result.standard_result["artifacts"]["prepared_protein"]
    assert prepared["type"] == "protein_structure@1"
    assert prepared["metadata"]["preparation_status"] == "degraded"
    assert prepared["metadata"]["preparation_profile"] == "docking_v1"
    assert prepared["metadata"]["ph"] == 7.4
    assert set(prepared["files"]) == {
        "structure_file",
        "metadata_json",
        "prepared_pdb",
        "receptor_pdbqt",
        "preparation_report_json",
    }
    artifacts_by_filename = {artifact.filename: artifact for artifact in result.artifacts}
    assert set(artifacts_by_filename) == {
        "prepared.pdb",
        "receptor.pdbqt",
        "preparation_report.json",
    }
    assert b"HOH" not in artifacts_by_filename["prepared.pdb"].content
    assert prepared["files"]["prepared_pdb"]["sha256"] == hashlib.sha256(
        artifacts_by_filename["prepared.pdb"].content
    ).hexdigest()
    assert prepared["files"]["preparation_report_json"]["sha256"] == hashlib.sha256(
        artifacts_by_filename["preparation_report.json"].content
    ).hexdigest()


def test_vina_receptor_pdbqt_conversion_uses_rigid_openbabel_option(
    tmp_path: Path,
    monkeypatch,
) -> None:
    source = tmp_path / "protein.pdb"
    target = tmp_path / "protein.pdbqt"
    source.write_text("ATOM      1  N   ALA A   1       0.000   0.000   0.000\nEND\n")
    commands: list[list[str]] = []

    monkeypatch.setattr(builtin_tools.shutil, "which", lambda name: f"/usr/bin/{name}")

    def fake_run(argv, **kwargs):
        commands.append(list(argv))
        target.write_text("REMARK receptor\n")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(builtin_tools.subprocess, "run", fake_run)

    builtin_tools._convert_pdb_to_pdbqt(source, target, rigid=True)

    assert "-xr" in commands[0]


def test_vina_ligand_pdbqt_conversion_keeps_torsion_tree(
    tmp_path: Path,
    monkeypatch,
) -> None:
    source = tmp_path / "ligand.pdb"
    target = tmp_path / "ligand.pdbqt"
    source.write_text("HETATM    1  C1  LIG A   1       0.000   0.000   0.000\nEND\n")
    commands: list[list[str]] = []

    monkeypatch.setattr(builtin_tools.shutil, "which", lambda name: f"/usr/bin/{name}")

    def fake_run(argv, **kwargs):
        commands.append(list(argv))
        target.write_text("ROOT\nENDROOT\n")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(builtin_tools.subprocess, "run", fake_run)

    builtin_tools._convert_pdb_to_pdbqt(source, target, rigid=False)

    assert "-xr" not in commands[0]


def test_vina_ligand_models_are_split_for_batch_ranking(tmp_path: Path) -> None:
    ligand = tmp_path / "ligands.pdb"
    ligand.write_text(
        "\n".join(
            [
                "MODEL        1",
                "HETATM    1  C1  LIG A   1       1.000   2.000   3.000",
                "ENDMDL",
                "MODEL        2",
                "HETATM    1  C1  LIG A   1       4.000   5.000   6.000",
                "ENDMDL",
                "END",
            ]
        )
        + "\n"
    )

    split_paths = builtin_tools._split_ligand_pdb_models(ligand, tmp_path)

    assert [path.name for path in split_paths] == ["ligand_1.pdb", "ligand_2.pdb"]
    assert "MODEL" not in split_paths[0].read_text()
    assert "ENDMDL" not in split_paths[0].read_text()
    assert "1.000   2.000   3.000" in split_paths[0].read_text()
    assert "4.000   5.000   6.000" in split_paths[1].read_text()


# ==========================================================================
# 新增：数据库查询 / ADMET / 毒性 / SA / MD / interaction 工具测试
# ==========================================================================


class TestReadSmilesFromCsv:
    def test_returns_smiles_list(self, tmp_path: Path):
        csv_path = tmp_path / "smiles.csv"
        csv_path.write_text("SMILES,id\nCCO,mol_1\nCC(=O)Oc1ccccc1C(=O)O,mol_2\n")
        result = builtin_tools._read_smiles_from_csv(csv_path)
        assert result == ["CCO", "CC(=O)Oc1ccccc1C(=O)O"]

    def test_handles_empty_csv(self, tmp_path: Path):
        csv_path = tmp_path / "empty.csv"
        csv_path.write_text("SMILES,id\n")
        result = builtin_tools._read_smiles_from_csv(csv_path)
        assert result == []

    def test_handles_lowercase_column(self, tmp_path: Path):
        csv_path = tmp_path / "smiles.csv"
        csv_path.write_text("smiles,id\nCCO,mol_1\n")
        result = builtin_tools._read_smiles_from_csv(csv_path)
        assert result == ["CCO"]


class TestDictsToCsvBytes:
    def test_empty_list(self):
        assert builtin_tools._dicts_to_csv_bytes([]) == b""

    def test_converts_records(self):
        records = [{"a": 1, "b": 2}, {"a": 3, "b": 4}]
        result = builtin_tools._dicts_to_csv_bytes(records).decode("utf-8")
        lines = result.strip().split("\n")
        assert lines[0] == "a,b"
        assert len(lines) == 3


class TestAdmetPredictionBuiltinTool:
    def test_produces_csv_report(self, tmp_path: Path):
        csv_path = tmp_path / "smiles.csv"
        csv_path.write_text("SMILES,id\nCCO,mol_1\nCC(=O)Oc1ccccc1C(=O)O,mol_2\n")

        result = builtin_tools._run_admet_prediction_tool({
            "smiles_csv": builtin_tools.BuiltinToolFile(
                file_id="f1", filename="smiles.csv", path=csv_path,
            )
        })

        assert len(result.artifacts) == 1
        artifact = result.artifacts[0]
        assert artifact.semantic_type == "admet_report"
        assert artifact.content_type == "text/csv"

        reader = csv.DictReader(io.StringIO(artifact.content.decode("utf-8")))
        rows = list(reader)
        assert len(rows) == 2
        assert rows[0]["smiles"] == "CCO"
        assert rows[0]["prediction_status"] == "unconfigured"
        assert rows[0]["endpoint_ref"] == "unknown"
        assert rows[0]["unit_or_label"] == "unknown"
        assert rows[0]["model_version"] == "unknown"
        assert rows[0]["evidence_level"] == "engineering_smoke_only"
        assert rows[0]["applicability_domain_status"] == "unknown"
        assert rows[0]["value"] == ""
        assert "configure a real ADMET endpoint" in rows[0]["note"]


class TestToxicityPredictionBuiltinTool:
    def test_produces_csv_report(self, tmp_path: Path):
        csv_path = tmp_path / "smiles.csv"
        csv_path.write_text("SMILES,id\nCCO,mol_1\n")

        result = builtin_tools._run_toxicity_prediction_tool({
            "smiles_csv": builtin_tools.BuiltinToolFile(
                file_id="f1", filename="smiles.csv", path=csv_path,
            )
        })

        assert len(result.artifacts) == 1
        assert result.artifacts[0].semantic_type == "toxicity_report"


class TestSyntheticAccessibilityBuiltinTool:
    def test_produces_csv_report(self, tmp_path: Path):
        csv_path = tmp_path / "smiles.csv"
        csv_path.write_text("SMILES,id\nCCO,mol_1\n")

        result = builtin_tools._run_synthetic_accessibility_tool({
            "smiles_csv": builtin_tools.BuiltinToolFile(
                file_id="f1", filename="smiles.csv", path=csv_path,
            )
        })

        assert len(result.artifacts) == 1
        assert result.artifacts[0].semantic_type == "synthetic_accessibility"


class TestMolecularDynamicsBuiltinTool:
    def test_requires_protein_and_ligand(self, tmp_path: Path):
        with pytest.raises(ValidationException, match="protein_pdb"):
            builtin_tools._run_molecular_dynamics_tool({
                "ligand_pdb": builtin_tools.BuiltinToolFile(
                    file_id="f1", filename="ligand.pdb",
                    path=tmp_path / "ligand.pdb",
                )
            })

    def test_produces_structured_output(self, tmp_path: Path):
        protein = tmp_path / "protein.pdb"
        protein.write_text("")
        ligand = tmp_path / "ligand.pdb"
        ligand.write_text("")

        result = builtin_tools._run_molecular_dynamics_tool({
            "protein_pdb": builtin_tools.BuiltinToolFile(
                file_id="f1", filename="protein.pdb", path=protein,
            ),
            "ligand_pdb": builtin_tools.BuiltinToolFile(
                file_id="f2", filename="ligand.pdb", path=ligand,
            ),
        })

        assert len(result.outputs) == 1
        assert result.outputs[0].semantic_type == "molecular_dynamics_trajectory"


class TestInteractionAnalysisBuiltinTool:
    def test_produces_json_report(self, tmp_path: Path):
        protein = tmp_path / "protein.pdb"
        protein.write_text("")
        ligand = tmp_path / "ligand.pdb"
        ligand.write_text("")

        result = builtin_tools._run_interaction_analysis_tool({
            "protein_pdb": builtin_tools.BuiltinToolFile(
                file_id="f1", filename="protein.pdb", path=protein,
            ),
            "ligand_pdb": builtin_tools.BuiltinToolFile(
                file_id="f2", filename="ligand.pdb", path=ligand,
            ),
        })

        assert len(result.artifacts) == 1
        assert result.artifacts[0].semantic_type == "interaction_report"
        assert result.artifacts[0].content_type == "application/json"
        data = json.loads(result.artifacts[0].content)
        assert "interactions" in data


class TestRunBuiltinToolDispatch:
    def test_registry_covers_all_virtual_capabilities(self):
        """确保所有注册的虚拟工具都有分发处理。"""
        from app.tools.capabilities import AIDD_TOOL_CAPABILITIES

        virtual_slugs = {
            slug for slug, cap in AIDD_TOOL_CAPABILITIES.items() if cap.virtual
        }
        for slug in virtual_slugs:
            assert slug in builtin_tools._BUILTIN_TOOL_REGISTRY, (
                f"虚拟工具 {slug} 缺少 builtin handler 注册"
            )

    @pytest.mark.asyncio
    async def test_placeholder_tools_fail_with_engine_gap(self, tmp_path: Path):
        csv_path = tmp_path / "smiles.csv"
        csv_path.write_text("SMILES,id\nCCO,mol_1\n")
        files = {
            "smiles_csv": builtin_tools.BuiltinToolFile(
                file_id="f1", filename="smiles.csv", path=csv_path,
            )
        }

        for slug in (
            "builtin-admet-prediction",
            "builtin-toxicity-prediction",
            "builtin-synthetic-accessibility",
            "builtin-molecular-dynamics",
            "builtin-interaction-analysis",
        ):
            with pytest.raises(ValidationException, match="尚未接入真实执行引擎"):
                await builtin_tools.run_builtin_tool(slug, files)

    @pytest.mark.asyncio
    async def test_unknown_tool_raises(self):
        with pytest.raises(ValidationException, match="未知内置智能体工具"):
            await builtin_tools.run_builtin_tool("builtin-unknown-tool", {})

    def test_offline_database_tools_are_not_registered(self):
        """交付线禁止公网数据库查询，相关内置工具必须整体退场。"""
        for slug in (
            "builtin-fetch-pdb",
            "builtin-fetch-ligand",
            "builtin-query-chembl",
            "builtin-query-pubchem",
            "builtin-query-pdbbind",
        ):
            assert slug not in builtin_tools._BUILTIN_TOOL_REGISTRY
