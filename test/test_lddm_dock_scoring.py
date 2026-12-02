"""Dock-only geometry checks, optional scorers, and finalize artifacts."""
from __future__ import annotations

import csv
import importlib.util
import json
import shutil
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

LDDM_DIR = Path(__file__).resolve().parents[1] / "deploy/model-images/k8s/lddm"


def load_module(name):
    spec = importlib.util.spec_from_file_location(name, LDDM_DIR / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def chem():
    pytest.importorskip("rdkit")
    from rdkit import Chem

    return Chem


@pytest.fixture
def scoring(chem):
    return load_module("lddm_dock_scoring")


def embedded(chem, smiles):
    from rdkit.Chem import AllChem

    mol = chem.AddHs(chem.MolFromSmiles(smiles))
    assert AllChem.EmbedMolecule(mol, randomSeed=17) == 0
    return mol


def translated(chem, mol, dx):
    pose = chem.Mol(mol)
    conf = pose.GetConformer()
    for idx, (x, y, z) in enumerate(conf.GetPositions()):
        conf.SetAtomPosition(idx, (x + dx, y, z))
    return pose


def write_pdb(path, *atoms):
    with path.open("w", encoding="ascii") as handle:
        for idx, (element, x, y, z) in enumerate(atoms, 1):
            handle.write(
                f"ATOM  {idx:5d} {element:>4} ALA A{idx:4d}    "
                f"{x:8.3f}{y:8.3f}{z:8.3f}{1:6.2f}{20:6.2f}          {element:>2}\n"
            )
        handle.write("END\n")
    return path


def write_pdb_records(path, *records):
    """Write PDB records with an explicit record name and residue name."""
    with path.open("w", encoding="ascii") as handle:
        for idx, (record, resname, element, x, y, z) in enumerate(records, 1):
            resname_field = f"{resname:<4}" if len(resname) == 4 else f"{resname:>3} "
            handle.write(
                f"{record:<6}{idx:5d} {element:>4} {resname_field}A{idx:4d}    "
                f"{x:8.3f}{y:8.3f}{z:8.3f}{1:6.2f}{20:6.2f}          {element:>2}\n"
            )
        handle.write("END\n")
    return path


def write_sdf(chem, path, *molecules):
    with chem.SDWriter(str(path)) as writer:
        for molecule in molecules:
            writer.write(molecule)
    return path


@pytest.fixture
def inputs(chem, tmp_path):
    ligand = embedded(chem, "CCO")
    protein = write_pdb(tmp_path / "protein.pdb", ("C", 0, 0, 0))
    sdf = write_sdf(chem, tmp_path / "ligand.sdf", ligand)
    return protein, sdf, ligand


def test_stereo_retained_and_3d_inverted(chem, scoring):
    ligand = embedded(chem, "N[C@@](C)(O)F")
    inverted = chem.Mol(ligand)
    conf = inverted.GetConformer()
    first, second = conf.GetAtomPosition(0), conf.GetAtomPosition(2)
    conf.SetAtomPosition(0, second)
    conf.SetAtomPosition(2, first)
    # Tags were copied, but the 3D configurations differ.
    assert scoring.check_stereo_preserved(ligand, chem.RemoveHs(ligand))
    assert not scoring.check_stereo_preserved(ligand, inverted)


def test_input_stereo_is_derived_from_3d_without_chiral_tags(chem, scoring, tmp_path):
    ligand = embedded(chem, "N[C@@](C)(O)F")
    chem.RemoveStereochemistry(ligand)
    assert all(
        atom.GetChiralTag() == chem.ChiralType.CHI_UNSPECIFIED
        for atom in ligand.GetAtoms()
    )
    sdf = write_sdf(chem, tmp_path / "ligand.sdf", ligand)
    protein = write_pdb(tmp_path / "protein.pdb", ("C", 100, 0, 0))

    inverted = chem.Mol(ligand)
    conf = inverted.GetConformer()
    first, second = conf.GetAtomPosition(0), conf.GetAtomPosition(2)
    conf.SetAtomPosition(0, second)
    conf.SetAtomPosition(2, first)

    summary = scoring.score_docked_poses(
        protein, sdf, [ligand, inverted], prefer_backend="geometry_only",
    )

    by_index = {row.mol_index: row for row in summary.scores}
    assert by_index[1].stereo_preserved is True
    assert by_index[2].stereo_preserved is False
    assert summary.stereo_preserved_count == 1


def test_clashes_count_all_heavy_pairs_and_exclude_threshold(chem, scoring, tmp_path):
    ligand = embedded(chem, "CC")
    conf = ligand.GetConformer()
    conf.SetAtomPosition(0, (0, 0, 0))
    conf.SetAtomPosition(1, (3, 0, 0))
    conf.SetAtomPosition(2, (0, 0, 10))  # ligand H on a receptor heavy atom
    receptor = write_pdb(
        tmp_path / "receptor.pdb", ("C", 1.5, 0, 0), ("C", 0, 2, 0),
        ("H", 0, 0, 0), ("N", 0, 0, 10),
    )
    assert scoring.count_steric_clashes(receptor, ligand) == 2
    assert scoring.count_steric_clashes(receptor, ligand, cutoff_angstrom=1.5) == 0


def test_crystallographic_waters_and_salts_do_not_count_as_clashes(chem, scoring, tmp_path):
    ligand = embedded(chem, "CC")
    conf = ligand.GetConformer()
    conf.SetAtomPosition(0, (0, 0, 0))
    conf.SetAtomPosition(1, (3, 0, 0))
    hetero = (
        ("HETATM", "HOH", "O", 0, 0, 0),
        ("HETATM", "TIP3", "O", 3, 0, 0),
        ("HETATM", "SO4", "S", 0, 0, 0),
        ("HETATM", "NA", "NA", 3, 0, 0),
        ("HETATM", "CL", "CL", 1.5, 0, 0),
    )

    clean = write_pdb_records(
        tmp_path / "clean.pdb",
        ("ATOM", "ALA", "N", 10, 0, 0),
        *hetero,
    )
    assert scoring.count_steric_clashes(clean, ligand) == 0

    overlapping = write_pdb_records(
        tmp_path / "overlapping.pdb",
        ("ATOM", "ALA", "C", 0, 0, 0),
        *hetero,
    )
    assert scoring.count_steric_clashes(overlapping, ligand) == 1


def test_fixed_atoms_rmsd_is_not_aligned(chem, scoring):
    ligand = embedded(chem, "CCO")
    pose = translated(chem, chem.RemoveHs(ligand), 3)
    pose.GetConformer().SetAtomPosition(0, (99.0, 0.0, 0.0))
    assert scoring.compute_fixed_atoms_rmsd(ligand, pose, [0]) == pytest.approx(3)
    assert scoring.compute_fixed_atoms_rmsd(ligand, pose, []) is None
    assert scoring.compute_fixed_atoms_rmsd(ligand, pose, [0, 1, 2]) is None


def test_geometry_only_fallback_ranks_by_stereo_clashes_and_rmsd(chem, scoring, inputs, monkeypatch):
    protein, sdf, ligand = inputs
    poses = [embedded(chem, "CCN"), ligand, translated(chem, ligand, 20), translated(chem, ligand, 10)]
    poses[0] = translated(chem, poses[0], 5)  # no clashes, but different isomeric SMILES
    monkeypatch.setattr(shutil, "which", lambda _: None)
    monkeypatch.setitem(sys.modules, "vina", None)
    summary = scoring.score_docked_poses(protein, sdf, poses, atoms_to_dock=[0])
    assert summary.scoring_backend == "geometry_only"
    assert summary.stereo_preserved_count == summary.clash_free_count == 3
    assert summary.scored_pose_count == 0
    assert [row.mol_index for row in summary.scores] == [4, 3, 2, 1]
    assert poses[3].GetIntProp("lddm_rank") == 1
    assert poses[3].GetProp("vina_affinity") == ""


def test_gnina_preferred_and_ranks_by_quality_then_cnn(chem, scoring, inputs, monkeypatch):
    protein, sdf, ligand = inputs
    poses = [ligand, translated(chem, ligand, 20), translated(chem, ligand, 10)]
    monkeypatch.setattr(shutil, "which", lambda name: name if name == "gnina" else None)
    calls = iter([
        "minimizedAffinity: -10\nCNNscore: 0.99\nCNNaffinity: 8",
        "minimizedAffinity: -8\nCNNscore: 0.2\nCNNaffinity: 6",
        "Affinity: -6\nCNNscore: 0.8\nCNNaffinity: 7",
    ])

    def mock_run(command):
        assert command[0] == "gnina" and "--score_only" in command
        assert Path(command[command.index("--ligand") + 1]).is_file()
        return next(calls)

    monkeypatch.setattr(scoring, "_run", mock_run)
    monkeypatch.setattr(scoring, "_vina_scorer", lambda *_: pytest.fail("GNINA already scored all poses"))
    summary = scoring.score_docked_poses(protein, sdf, poses)
    assert summary.scoring_backend == "gnina"
    assert summary.scored_pose_count == 3
    assert [row.mol_index for row in summary.scores] == [3, 2, 1]
    best = summary.scores[0]
    assert (best.vina_affinity, best.cnn_score, best.cnn_affinity) == (-6, 0.8, 7)


def test_gnina_failure_falls_back_to_vina_and_ranks_by_affinity(chem, scoring, inputs, monkeypatch):
    protein, sdf, ligand = inputs
    receptor_pdbqt = protein.with_suffix(".pdbqt")
    receptor_pdbqt.write_text("receptor", encoding="ascii")
    poses = [translated(chem, ligand, 10), translated(chem, ligand, 20)]
    monkeypatch.setattr(shutil, "which", lambda name: name if name in {"gnina", "obabel"} else None)
    energies = iter([-5.5, -7.25])

    class MockVina:
        def __init__(self, *, sf_name, cpu, verbosity):
            assert sf_name == "vina"

        def set_receptor(self, path):
            assert Path(path) == receptor_pdbqt

        def set_ligand_from_file(self, path):
            assert Path(path).read_text(encoding="ascii") == "pose"

        def compute_vina_maps(self, *, center, box_size):
            assert center[0] > 5
            assert all(size >= 8 for size in box_size)

        def score(self):
            return [next(energies)]

    def mock_run(command):
        if command[0] == "gnina":
            raise subprocess.CalledProcessError(1, command)
        assert command[0] == "obabel"
        Path(command[command.index("-O") + 1]).write_text("pose", encoding="ascii")
        return ""

    monkeypatch.setitem(sys.modules, "vina", SimpleNamespace(Vina=MockVina))
    monkeypatch.setattr(scoring, "_run", mock_run)
    summary = scoring.score_docked_poses(protein, sdf, poses)
    assert summary.scoring_backend == "vina"
    assert [row.vina_affinity for row in summary.scores] == [-7.25, -5.5]
    assert [row.mol_index for row in summary.scores] == [2, 1]
    assert all(row.cnn_score is None for row in summary.scores)


def test_prepare_and_finalize_dock_export_ranked_artifacts(chem, inputs, tmp_path, monkeypatch):
    protein, sdf, ligand = inputs
    platform = load_module("lddm_platform")
    output = tmp_path / "out"
    work = tmp_path / "work"
    work.mkdir()
    checkpoint = tmp_path / "lddm.ckpt"
    checkpoint.touch()
    params = tmp_path / "params.json"
    params.write_text(json.dumps({
        "input_files": {"protein_pdb": protein.name, "fragment_sdf": sdf.name},
        "params": {"generation_mode": "dock", "checkpoint": str(checkpoint),
                   "center_x": 0, "center_y": 0, "center_z": 0, "atoms_to_dock": [0]},
    }), encoding="utf-8")
    metadata, raw = work / "metadata.json", work / "poses.sdf"
    monkeypatch.setattr(sys, "argv", [
        "lddm_platform.py", "prepare", "--task-id", "dock", "--input-dir", str(tmp_path),
        "--output-dir", str(output), "--params-json", str(params), "--work-dir", str(work),
        "--device", "cpu", "--env-out", str(work / "env.sh"), "--metadata-out", str(metadata),
        "--sdf-out", str(raw),
    ])
    assert platform.main() == 0
    prepared = json.loads(metadata.read_text(encoding="utf-8"))
    assert Path(prepared["protein_pdb"]) == protein
    assert Path(prepared["fragment_ligand"]) == sdf

    # Insert an unsanitizable record to exercise raw SDF record-number mapping.
    invalid = chem.MolFromSmiles("C(F)(F)(F)(F)F", sanitize=False)
    write_sdf(chem, raw, ligand, invalid, translated(chem, ligand, 20))
    monkeypatch.setattr(shutil, "which", lambda _: None)
    monkeypatch.setitem(sys.modules, "vina", None)
    monkeypatch.setattr(sys, "argv", [
        "lddm_platform.py", "finalize", "--task-id", "dock", "--output-dir", str(output),
        "--sdf-path", str(raw), "--metadata-json", str(metadata), "--start-ts", "0",
    ])
    assert platform.main() == 0
    result = json.loads((output / "result.json").read_text(encoding="utf-8"))
    assert result["success"]
    assert result["outputs"]["dock_scores_file"] == "artifacts/dock_scores.csv"
    metrics = result["metrics"]
    assert metrics["scoring_backend"] == "geometry_only"
    assert metrics["stereo_preserved_count"] == 2
    assert metrics["clash_free_count"] == 1
    with (output / result["outputs"]["dock_scores_file"]).open(encoding="utf-8") as handle:
        rows = list(csv.DictReader(handle))
    assert [(row["rank"], row["mol_index"], row["clash_count"]) for row in rows] == [
        ("1", "3", "0"), ("2", "1", str(rows[1]["clash_count"])),
    ]
    assert int(rows[1]["clash_count"]) > 0
    assert float(rows[0]["fixed_atoms_rmsd"]) == pytest.approx(20, abs=1e-3)
    ranked = list(chem.SDMolSupplier(str(output / result["outputs"]["combined_sdf"])))
    assert [mol.GetIntProp("lddm_rank") for mol in ranked] == [1, 2]
    assert [mol.GetProp("clash_count") for mol in ranked] == [row["clash_count"] for row in rows]
    assert ranked[0].GetConformer().GetAtomPosition(0).x > 10
