"""AIDD agent tool capability registry tests."""

from __future__ import annotations

import sys
from pathlib import Path


PROJECT_ROOT = Path(__file__).resolve().parents[1]
BACKEND_ROOT = PROJECT_ROOT / "apps" / "api"
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from app.tools.capabilities import (  # noqa: E402
    get_capabilities_by_output,
    get_capability,
)


def test_first_wave_capabilities_are_registered() -> None:
    assert get_capability("lvpocket-pocket-prediction").capability == "pocket_prediction"
    assert get_capability("builtin-protein-preparation").capability == "protein_preparation"
    assert get_capability("builtin-sdf-to-smiles-csv").capability == "format_conversion"
    assert get_capability("builtin-sdf-to-pdb").capability == "format_conversion"
    assert get_capability("builtin-vina-docking").capability == "docking_scoring"
    assert get_capability("builtin-rdkit-properties").capability == "property_prediction"
    assert get_capability("molp-pc-property-prediction").capability == "molp-pc-property-prediction"
    assert get_capability("msign-affinity-prediction").capability == "msign-affinity-prediction"


def test_capabilities_advertise_semantic_inputs_and_outputs() -> None:
    lvpocket = get_capability("lvpocket-pocket-prediction")
    assert [item.semantic_type for item in lvpocket.inputs] == ["protein_pdb"]
    assert [item.semantic_type for item in lvpocket.outputs] == ["pocket_pdb"]

    preparation = get_capability("builtin-protein-preparation")
    assert preparation.virtual is True
    assert preparation.stage == "protein_preparation"
    assert [item.semantic_type for item in preparation.inputs] == ["protein_pdb"]
    assert [item.semantic_type for item in preparation.outputs] == ["protein_pdb"]

    conversion = get_capability("builtin-sdf-to-smiles-csv")
    assert conversion.virtual is True
    assert [item.semantic_type for item in conversion.inputs] == ["generated_ligand"]
    assert [item.semantic_type for item in conversion.outputs] == ["smiles_csv"]

    ligand_conversion = get_capability("builtin-sdf-to-pdb")
    assert ligand_conversion.virtual is True
    assert [item.semantic_type for item in ligand_conversion.inputs] == ["generated_ligand"]
    assert [item.semantic_type for item in ligand_conversion.outputs] == ["ligand_pdb"]

    vina = get_capability("builtin-vina-docking")
    assert vina.virtual is True
    assert [item.semantic_type for item in vina.inputs] == ["protein_pdb", "ligand_pdb"]
    assert [item.semantic_type for item in vina.outputs] == ["docking_report", "ranking_csv"]

    rdkit = get_capability("builtin-rdkit-properties")
    assert rdkit.virtual is True
    assert rdkit.stage == "property_prediction"
    assert [item.semantic_type for item in rdkit.inputs] == ["smiles_csv"]
    assert [item.semantic_type for item in rdkit.outputs] == ["property_report"]

    molp = get_capability("molp-pc-property-prediction")
    assert molp.stage == "molp-pc-property-prediction"
    assert [item.semantic_type for item in molp.inputs] == ["molecule_table@1"]
    assert [item.field for item in molp.inputs] == ["smiles_csv"]
    assert [item.semantic_type for item in molp.outputs] == ["molecule_table@1", "run_report@1"]
    assert molp.outputs[1].required is False

    msign = get_capability("msign-affinity-prediction")
    assert msign.stage == "msign-affinity-prediction"
    assert [item.semantic_type for item in msign.inputs] == [
        "protein_structure@1",
        "ligand_structure@1",
        "molecule_table@1",
    ]
    assert [item.field for item in msign.inputs] == ["protein_pdb", "ligand_sdf", "ligand_smiles"]
    assert [item.required for item in msign.inputs] == [True, False, False]
    assert [item.semantic_type for item in msign.outputs] == ["molecule_table@1", "run_report@1"]
    assert msign.outputs[1].required is False


def test_capability_lookup_by_output() -> None:
    capabilities = get_capabilities_by_output("generated_ligand")
    assert capabilities == []

    smiles_capabilities = get_capabilities_by_output("smiles_csv")
    assert [item.tool_slug for item in smiles_capabilities] == [
        "builtin-sdf-to-smiles-csv",
    ]

    ligand_capabilities = get_capabilities_by_output("ligand_pdb")
    assert [item.tool_slug for item in ligand_capabilities] == ["builtin-sdf-to-pdb"]

    # 交付线移除了公网取数工具，protein_structure@1 只剩本地结构预测工具产出。
    assert [item.tool_slug for item in get_capabilities_by_output("protein_structure@1")] == [
        "boltz2-structure-prediction",
    ]

    ligand_artifact_capabilities = get_capabilities_by_output("ligand_structure@1")
    assert [item.tool_slug for item in ligand_artifact_capabilities] == [
        "builtin-ligand-preparation",
        "builtin-rdkit-conformer",
        "autodock-vina-docking",
        "gnina-docking",
        "pocket2mol-pocket-ligand-generation",
        "lddm-pocket-ligand-generation",
    ]

    molecule_table_slugs = [
        item.tool_slug for item in get_capabilities_by_output("molecule_table@1")
    ]
    assert "lddm-pocket-ligand-generation" in molecule_table_slugs

    lddm = get_capability("lddm-pocket-ligand-generation")
    assert [
        (item.semantic_type, item.source, item.path, item.required)
        for item in lddm.outputs
    ] == [
        ("molecule_table@1", "artifact", "molecules", True),
        ("ligand_structure@1", "artifact", "ligands", True),
        ("run_report@1", "artifact", "report", False),
    ]

    docking_capabilities = get_capabilities_by_output("docking_report")
    assert [item.tool_slug for item in docking_capabilities] == ["builtin-vina-docking"]

    ranking_capabilities = get_capabilities_by_output("ranking_csv")
    assert [item.tool_slug for item in ranking_capabilities] == ["builtin-vina-docking"]

    property_capabilities = get_capabilities_by_output("property_report")
    assert [item.tool_slug for item in property_capabilities] == ["builtin-rdkit-properties"]
