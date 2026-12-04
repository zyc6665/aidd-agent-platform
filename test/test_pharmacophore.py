"""Shared RDKit feature geometry and runner integration with mocked docking engines."""

import csv
import importlib.util
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest


IMAGES = Path(__file__).resolve().parents[1] / "deploy" / "model-images"


def load_module(path):
    spec = importlib.util.spec_from_file_location(f"test_ref_ph4_{path.stem}", path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


ph4 = load_module(IMAGES / "shared" / "pharmacophore.py")
Chem = pytest.importorskip("rdkit.Chem")
AllChem = pytest.importorskip("rdkit.Chem.AllChem")


@pytest.fixture
def reference():
    mol = Chem.AddHs(Chem.MolFromSmiles("Oc1ccc(CC(C)C)cc1"))
    assert AllChem.EmbedMolecule(mol, randomSeed=8) == 0
    return mol


def translated(mol, shift):
    shifted = Chem.Mol(mol)
    conf = shifted.GetConformer()
    for atom in range(shifted.GetNumAtoms()):
        xyz = conf.GetAtomPosition(atom)
        conf.SetAtomPosition(atom, (xyz.x + shift, xyz.y, xyz.z))
    return shifted


def test_extract_3d_pharmacophore_features(reference):
    features = ph4.extract_3d_pharmacophore_features(reference)
    assert set(family for family, _ in features) == set(ph4.PHARMACOPHORE_FAMILIES)
    assert all(len(xyz) == 3 and all(isinstance(axis, float) for axis in xyz) for _, xyz in features)
    assert ph4.extract_3d_pharmacophore_features(reference, ("Donor",)) == [
        feature for feature in features if feature[0] == "Donor"
    ]
    flat = Chem.MolFromSmiles("CO")
    assert ph4.extract_3d_pharmacophore_features(flat) == []
    AllChem.Compute2DCoords(flat)
    assert ph4.extract_3d_pharmacophore_features(flat) == []


@pytest.mark.parametrize("shift,expected_score", [(0, 1.0), (30, 0.0)])
def test_pose_score(reference, shift, expected_score):
    features = ph4.extract_3d_pharmacophore_features(reference)
    total = len(features)
    matched = int(total * expected_score)
    assert ph4.score_pose_pharmacophore(translated(reference, shift), features) == {
        "matched": matched, "total": total, "score": expected_score, "matched_label": f"{matched}/{total}",
    }


def test_empty_features(reference):
    assert ph4.score_pose_pharmacophore(reference, []) == {
        "matched": 0, "total": 0, "score": 0.0, "matched_label": "",
    }
    features = ph4.extract_3d_pharmacophore_features(reference)
    assert ph4.score_pose_pharmacophore(Chem.MolFromSmiles("[Na+]"), features)["matched"] == 0


def test_tolerance_boundary_and_family(reference):
    donor, (x, y, z) = ph4.extract_3d_pharmacophore_features(reference, ("Donor",))[0]
    features = [(donor, (x + 2.0, y, z)), ("Acceptor", (x + 2.0, y, z))]
    def score(tolerance):
        return ph4.score_pose_pharmacophore(reference, features, tolerance, ("Donor",))

    assert score(2.0)["matched_label"] == "1/2"
    assert score(1.99)["matched_label"] == "0/2"


def test_pose_donor_cannot_match_two_reference_donors(reference):
    [(family, (x, y, z))] = ph4.extract_3d_pharmacophore_features(reference, ("Donor",))
    features = [(family, (x, y, z)), (family, (x + 0.5, y, z))]

    assert ph4.score_pose_pharmacophore(reference, features) == {
        "matched": 1, "total": 2, "score": 0.5, "matched_label": "1/2",
    }


def configure_run(tmp_path, monkeypatch, engine, reference, **parameters):
    runner = load_module(IMAGES / "k8s" / engine / f"{engine}_platform.py")
    inputs = tmp_path / "input"
    inputs.mkdir()
    protein = inputs / "protein.pdb"
    protein.write_text("END\n", encoding="utf-8")
    files = {"protein_pdb": str(protein)}
    if reference is not None:
        path = inputs / "reference.sdf"
        with Chem.SDWriter(str(path)) as writer:
            writer.write(reference)
        files["template_ligand"] = str(path)
    params = tmp_path / "params.json"
    params.write_text(json.dumps({"input_files": files, "params": {
        "center_x": 0, "center_y": 0, "center_z": 0, **parameters,
    }}), encoding="utf-8")
    output = tmp_path / "output"
    monkeypatch.setattr(sys, "argv", [
        runner.__file__, "--input-dir", str(inputs), "--output-dir", str(output), "--params-json", str(params),
    ])
    monkeypatch.setattr(runner, "prepare_receptor", lambda *_: (protein, []))
    return runner, output / "artifacts"


def rows(path):
    with path.open(newline="", encoding="utf-8") as stream:
        return list(csv.DictReader(stream))


def assert_pharmacophore_pass_count(artifacts, enabled):
    report = json.loads((artifacts / "report.json").read_text(encoding="utf-8"))
    result = json.loads((artifacts.parent / "result.json").read_text(encoding="utf-8"))
    for counts in (report["summary"], result["metrics"]):
        if enabled:
            assert counts["pharmacophore_3d_pass_count"] == 1
        else:
            assert "pharmacophore_3d_pass_count" not in counts


@pytest.mark.parametrize("mode", ["dock", "template_dock", "minimize", "score_only"])
@pytest.mark.parametrize("enabled", [False, True])
def test_gnina_scores_and_filters(tmp_path, monkeypatch, reference, mode, enabled):
    runner, artifacts = configure_run(tmp_path, monkeypatch, "gnina", reference, mode=mode,
                                     device="cpu", pharmacophore_filter=enabled, template_mode="shape")
    monkeypatch.setattr(runner, "load_ligands", lambda *_: [("ligand", reference)])
    monkeypatch.setattr(runner, "generate_constrained_conformers", lambda *_, **__: ([reference], None))

    def mock_run(command, _):
        bad, good = translated(reference, 30), Chem.Mol(reference)
        bad.SetProp("minimizedAffinity", "-10")
        good.SetProp("minimizedAffinity", "-9")
        runner.write_sdf([bad, good], Path(command[command.index("--out") + 1]))
        return ""

    monkeypatch.setattr(runner, "run_gnina", mock_run)
    assert runner.main() == 0
    results = rows(artifacts / "docking_results.csv")
    assert [row["pharmacophore_score"] for row in results] == (["0.000", "1.000"] if enabled else ["0.000"])
    assert [row["stage_pharmacophore_3d"] for row in results] == (["false", "true"] if enabled else [""])
    assert [row["passes"] for row in results] == (["false", "true"] if enabled else ["true"])
    assert [row["rank"] for row in results] == (["", "1"] if enabled else ["1"])
    pose, = Chem.SDMolSupplier(str(artifacts / "docked_poses.sdf"))
    assert pose.GetProp("pharmacophore_score") == results[-1]["pharmacophore_score"]
    assert pose.GetProp("pharmacophore_matched") == results[-1]["pharmacophore_matched"]
    assert_pharmacophore_pass_count(artifacts, enabled)


@pytest.mark.parametrize("mode", ["dock", "template_dock"])
@pytest.mark.parametrize("enabled", [False, True])
def test_vina_scores_and_filters_before_top_n(tmp_path, monkeypatch, reference, mode, enabled):
    runner, artifacts = configure_run(tmp_path, monkeypatch, "vina", reference, mode=mode,
                                     pharmacophore_filter=enabled, top_n=1)
    def load_ligands(*_, exclude_non_screening_ligands, **__):
        assert exclude_non_screening_ligands == (mode == "template_dock" or enabled)
        return [("bad", reference), ("good", reference)]

    monkeypatch.setattr(runner, "load_ligands", load_ligands)
    monkeypatch.setattr(runner, "prepare_ligand", lambda *args: (reference, f"ligand_{args[2]}.pdbqt"))
    monkeypatch.setattr(runner, "read_pose_scores", lambda pose: [(-10 if pose.stem.endswith("1") else -9, 0, 0)])
    monkeypatch.setattr(runner, "_template_dock_ligand", lambda *_, index, **__: (-11 + index, None, 0.0, 1))
    monkeypatch.setattr(runner, "_shared_template_module", lambda: object())

    def mock_vina(**_):
        return SimpleNamespace(**{name: lambda *_, **__: None for name in (
            "set_receptor", "set_ligand_from_file", "compute_vina_maps", "dock", "write_poses",
        )})

    def decode_pose(_, path, molecule_id, score, **kwargs):
        pose = translated(reference, 30 if molecule_id == "bad" else 0)
        pose.SetProp("_Name", molecule_id)
        runner.write_pose_sdf(pose, path)
        return pose

    monkeypatch.setitem(sys.modules, "vina", SimpleNamespace(Vina=mock_vina))
    monkeypatch.setattr(runner, "poses_to_sdf", decode_pose)
    monkeypatch.setattr(runner.os, "_exit", lambda code: None)
    runner.main()
    results = rows(artifacts / "ranked_ligands.csv")
    assert results == rows(artifacts / "docking_results.csv")
    assert [row["pharmacophore_score"] for row in results] == ["0.000", "1.000"]
    assert [row["stage_pharmacophore"] for row in results] == ["true", "true"]
    assert [row["stage_pharmacophore_3d"] for row in results] == (["false", "true"] if enabled else ["", ""])
    assert [row["passes"] for row in results] == (["false", "true"] if enabled else ["true", "false"])
    pose, = Chem.SDMolSupplier(str(artifacts / "docked_poses.sdf"))
    assert pose.GetProp("_Name") == ("good" if enabled else "bad")
    assert_pharmacophore_pass_count(artifacts, enabled)


@pytest.mark.parametrize("engine", ["gnina", "vina"])
@pytest.mark.parametrize("invalid", ["missing", "2d"])
def test_filter_requires_3d_reference(tmp_path, monkeypatch, engine, invalid):
    mol = None
    if invalid == "2d":
        mol = Chem.MolFromSmiles("CCO")
        AllChem.Compute2DCoords(mol)
    runner, _ = configure_run(tmp_path, monkeypatch, engine, mol, device="cpu", pharmacophore_filter=True)
    with pytest.raises(SystemExit, match="3D reference ligand"):
        runner.main()


@pytest.mark.parametrize("engine", ["gnina", "vina"])
def test_filter_rejects_featureless_3d_reference(tmp_path, monkeypatch, engine):
    mol = Chem.MolFromSmiles("[He]")
    conformer = Chem.Conformer(1)
    conformer.Set3D(True)
    conformer.SetAtomPosition(0, (0, 0, 1))
    mol.AddConformer(conformer)
    assert ph4.extract_3d_pharmacophore_features(mol) == []
    runner, _ = configure_run(tmp_path, monkeypatch, engine, mol, device="cpu", pharmacophore_filter=True)

    with pytest.raises(SystemExit) as exc_info:
        runner.main()
    assert str(exc_info.value) == "reference ligand yields no Donor/Acceptor/Aromatic/Hydrophobe features"


@pytest.mark.parametrize("engine", ["gnina", "vina"])
def test_filter_rejects_reference_outside_docking_box(tmp_path, monkeypatch, reference, engine):
    runner, _ = configure_run(
        tmp_path, monkeypatch, engine, translated(reference, 30), device="cpu", pharmacophore_filter=True,
    )

    with pytest.raises(SystemExit) as exc_info:
        runner.main()
    assert str(exc_info.value) == "reference ligand is not in the receptor/docking-box coordinate frame"


@pytest.mark.parametrize("mode", ["dock", "minimize", "score_only", "template_dock"])
def test_gnina_only_discovers_unbound_templates_in_template_mode(tmp_path, monkeypatch, mode):
    runner, _ = configure_run(tmp_path, monkeypatch, "gnina", None, mode=mode, device="cpu")
    mol = Chem.MolFromSmiles("CCO")
    AllChem.Compute2DCoords(mol)
    with Chem.SDWriter(str(tmp_path / "input" / "template_flat.sdf")) as writer:
        writer.write(mol)

    def stop_before_docking(*_):
        raise SystemExit("reached receptor preparation")

    monkeypatch.setattr(runner, "prepare_receptor", stop_before_docking)
    expected = "template ligand has no 3D conformer" if mode == "template_dock" else "reached receptor preparation"
    with pytest.raises(SystemExit, match=expected):
        runner.main()


@pytest.mark.parametrize("engine", ["gnina", "vina"])
@pytest.mark.parametrize("param,value", [
    ("pharmacophore_filter", "false"), ("pharmacophore_tolerance", 0.49),
    ("pharmacophore_tolerance", 4.01), ("pharmacophore_tolerance", "nan"),
    ("pharmacophore_min_match_ratio", -0.01), ("pharmacophore_min_match_ratio", 1.01),
])
def test_rejects_invalid_pharmacophore_parameters(tmp_path, monkeypatch, engine, param, value):
    runner, _ = configure_run(tmp_path, monkeypatch, engine, None, **{param: value})
    with pytest.raises(SystemExit, match=param):
        runner.main()
