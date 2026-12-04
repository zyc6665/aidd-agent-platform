"""Vina 镜像的科学性回归（``deploy/model-images/k8s/vina/vina_platform.py``）。

锁三件事：

1. 盒子中心只能来自显式 ``center_x/y/z`` 或口袋文件；两者都没有必须明确失败，
   不能再回退到「配体自身质心 / 全蛋白几何中心」的盲对接；
2. 受体进 ``mk_prepare_receptor.py`` 前要清掉结晶水与非金属有机共晶配体，
   同时保留金属离子和修饰残基；
3. ETKDG 嵌入之后必须做力场优化（MMFF，缺参数回退 UFF）。
"""

from __future__ import annotations

import importlib.util
import math
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
VINA_DIR = REPO_ROOT / "deploy" / "model-images" / "k8s" / "vina"

_spec = importlib.util.spec_from_file_location("vina_platform_under_test", VINA_DIR / "vina_platform.py")
vina = importlib.util.module_from_spec(_spec)
assert _spec.loader is not None
_spec.loader.exec_module(vina)


def _pdb_line(
    record: str,
    serial: int,
    atom: str,
    resname: str,
    chain: str,
    resseq: int,
    x: float,
    y: float,
    z: float,
) -> str:
    """按 PDB 固定列宽拼一行，保证 17:20=resName / 21=chain 的切片正确。"""
    return (
        f"{record:<6}{serial:>5} {atom:<4} {resname:>3} {chain}{resseq:>4}    "
        f"{x:8.3f}{y:8.3f}{z:8.3f}  1.00 20.00           C"
    )


def _receptor_pdb(path: Path) -> Path:
    lines = [
        _pdb_line("ATOM", 1, "N", "MET", "A", 1, 11.0, 10.0, 10.0),
        _pdb_line("ATOM", 2, "CA", "MET", "A", 1, 10.0, 10.0, 10.0),
        _pdb_line("HETATM", 3, "O", "HOH", "A", 101, 13.0, 13.0, 13.0),
        _pdb_line("HETATM", 4, "ZN", "ZN", "A", 201, 14.0, 14.0, 14.0),
        _pdb_line("HETATM", 5, "C1", "LIG", "A", 301, 15.0, 15.0, 15.0),
        # 修饰残基（硒代甲硫氨酸）以 HETATM 出现，但属于聚合物链，必须保留。
        _pdb_line("HETATM", 6, "CA", "MSE", "A", 2, 16.0, 16.0, 16.0),
        _pdb_line("HETATM", 7, "N", "MSE", "A", 2, 16.5, 16.0, 16.0),
        "TER",
        "END",
    ]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


# ---------------------------------------------------------------- 盒子中心


def test_center_prefers_explicit_params():
    center = vina.resolve_docking_center(
        {"center_x": 1.5, "center_y": "2.5", "center_z": 3}, None
    )
    assert center == [1.5, 2.5, 3.0]


def test_center_ignores_non_finite_and_incomplete_params(tmp_path: Path):
    """NaN / inf / 缺轴都算「没提供」，必须继续找口袋文件而不是拼半个中心。"""
    pocket = _receptor_pdb(tmp_path / "pocket.pdb")
    pocket_center = vina.resolve_docking_center({}, pocket)

    for params in (
        {"center_x": float("nan"), "center_y": 0.0, "center_z": 0.0},
        {"center_x": float("inf"), "center_y": 0.0, "center_z": 0.0},
        {"center_x": 1.0, "center_y": 2.0},
        {"center_x": "", "center_y": "", "center_z": ""},
    ):
        assert vina.resolve_docking_center(params, pocket) == pocket_center

    with pytest.raises(SystemExit):
        vina.resolve_docking_center({"center_x": float("inf"), "center_y": 0.0}, None)


def test_center_falls_back_to_pocket_file(tmp_path: Path):
    pocket = _receptor_pdb(tmp_path / "pocket.pdb")
    center = vina.resolve_docking_center({}, pocket)
    # 口袋 PDB 的几何中心（含全部 ATOM/HETATM 坐标）
    assert center is not None
    assert len(center) == 3
    assert all(math.isfinite(value) for value in center)


def test_center_without_any_source_fails_loudly():
    """没有显式中心也没有口袋文件时，宁可直接失败也不盲对接。"""
    with pytest.raises(SystemExit) as excinfo:
        vina.resolve_docking_center({}, None)
    assert "center" in str(excinfo.value).lower()


def test_blind_docking_fallback_is_gone():
    """盒子不再按每个配体单独算（那正是「配体质心」回退的入口）。"""
    source = (VINA_DIR / "vina_platform.py").read_text(encoding="utf-8")
    assert "def box_for" not in source
    assert "box_for(" not in source
    assert "center = docking_center" in source


def test_missing_pocket_with_staged_protein_and_ligand_fails_without_fallback(tmp_path: Path):
    """回归 P0：只有 protein_pdb + ligand_sdf 而无 pocket 时，pick_input 与 resolve_docking_center 必须失败。"""
    input_dir = tmp_path / "input"
    (input_dir / "protein_pdb").mkdir(parents=True)
    (input_dir / "ligand_sdf").mkdir(parents=True)
    protein = _receptor_pdb(input_dir / "protein_pdb" / "receptor.pdb")
    ligand = input_dir / "ligand_sdf" / "lib.sdf"
    ligand.write_text("M  END\n$$$$\n", encoding="utf-8")

    files = {"protein_pdb": str(protein), "ligand_sdf": str(ligand)}
    pocket = vina.pick_input(
        files, input_dir, ("pocket",), (".pdb", ".mol2", ".sdf"), allow_fallback=False
    )
    assert pocket is None
    with pytest.raises(SystemExit):
        vina.resolve_docking_center({}, pocket, receptor_pdb=protein)


def test_explicit_center_outside_receptor_bounds_fails(tmp_path: Path):
    protein = _receptor_pdb(tmp_path / "protein.pdb")
    with pytest.raises(SystemExit, match="outside receptor bounds"):
        vina.resolve_docking_center(
            {"center_x": 12.0, "center_y": 12.0, "center_z": 1000.0},
            None,
            receptor_pdb=protein,
            box_size=22.0,
        )
    assert vina.resolve_docking_center(
        {"center_x": 12.0, "center_y": 12.0, "center_z": 12.0},
        None,
        receptor_pdb=protein,
        box_size=22.0,
    ) == [12.0, 12.0, 12.0]


# ---------------------------------------------------------------- 受体清理


def test_strip_receptor_heterogens_removes_water_and_cocrystal_ligand(tmp_path: Path):
    source = _receptor_pdb(tmp_path / "protein.pdb")
    # 补充常见辅因子 HEM / ATP 以及带编号金属离子 ZN2，确认保留并记录被删 LIG。
    extra = [
        _pdb_line("HETATM", 8, "ZN", "ZN2", "A", 202, 14.5, 14.5, 14.5),
        _pdb_line("HETATM", 9, "FE", "HEM", "A", 401, 12.0, 12.0, 12.0),
        _pdb_line("HETATM", 10, "PG", "ATP", "A", 402, 12.5, 12.5, 12.5),
    ]
    lines = source.read_text(encoding="utf-8").splitlines()
    source.write_text("\n".join(lines[:-2] + extra + lines[-2:]) + "\n", encoding="utf-8")

    removed: list[str] = []
    cleaned_path = vina.strip_receptor_heterogens(
        source, tmp_path / "clean.pdb", removed_out=removed
    )
    cleaned = cleaned_path.read_text(encoding="utf-8")

    assert "ATOM  " in cleaned
    assert "HOH" not in cleaned
    assert "LIG" not in cleaned
    assert removed == ["LIG:A:301"]
    # 金属离子、常见辅因子与聚合物型修饰残基保留
    assert " ZN " in cleaned
    assert "ZN2" in cleaned
    assert "HEM" in cleaned
    assert "ATP" in cleaned
    assert "MSE" in cleaned
    # 坐标列没被破坏：CA 仍在原位置
    assert "10.000" in cleaned


def test_strip_receptor_heterogens_passes_through_non_pdb(tmp_path: Path):
    cif = tmp_path / "protein.cif"
    cif.write_text("data_test\n", encoding="utf-8")
    assert vina.strip_receptor_heterogens(cif, tmp_path / "clean.pdb") == cif


# ---------------------------------------------------------------- 构象优化


def _embedded_ethanol():
    from rdkit import Chem
    from rdkit.Chem import AllChem

    mol = Chem.AddHs(Chem.MolFromSmiles("CCO"))
    assert AllChem.EmbedMolecule(mol, randomSeed=7) == 0
    return mol


def _mmff_energy(mol) -> float:
    from rdkit.Chem import AllChem

    properties = AllChem.MMFFGetMoleculeProperties(mol)
    force_field = AllChem.MMFFGetMoleculeForceField(mol, properties)
    return float(force_field.CalcEnergy())


def test_optimize_geometry_lowers_mmff_energy():
    pytest.importorskip("rdkit")
    mol = _embedded_ethanol()
    before = _mmff_energy(mol)

    assert vina.optimize_geometry(mol, max_iters=200) is True

    assert _mmff_energy(mol) <= before + 1e-6


def test_optimize_geometry_falls_back_to_uff(monkeypatch: pytest.MonkeyPatch):
    pytest.importorskip("rdkit")
    from rdkit.Chem import AllChem

    mol = _embedded_ethanol()
    calls: dict[str, int] = {}

    monkeypatch.setattr(AllChem, "MMFFHasAllMoleculeParams", lambda _mol: False)
    monkeypatch.setattr(
        AllChem,
        "UFFOptimizeMolecule",
        lambda _mol, maxIters=200: calls.setdefault("max_iters", maxIters),
    )

    assert vina.optimize_geometry(mol) is True
    assert calls["max_iters"] == 200


def test_ensure_3d_returns_optimized_conformer():
    pytest.importorskip("rdkit")
    from rdkit import Chem

    mol = Chem.MolFromSmiles("c1ccccc1O")
    prepared = vina.ensure_3d(mol, seed=42)

    assert prepared is not None
    assert prepared.GetNumConformers() == 1
    # 优化过的构象能量应低于「新鲜嵌入但未优化」的同一分子
    fresh = Chem.AddHs(Chem.MolFromSmiles("c1ccccc1O"))
    from rdkit.Chem import AllChem

    assert AllChem.EmbedMolecule(fresh, randomSeed=42) == 0
    assert _mmff_energy(prepared) <= _mmff_energy(fresh) + 1e-3


def test_ensure_3d_optimizes_existing_3d_conformer():
    pytest.importorskip("rdkit")
    mol = _embedded_ethanol()
    before = _mmff_energy(mol)
    prepared = vina.ensure_3d(mol, seed=42)
    assert prepared is not None
    assert _mmff_energy(prepared) <= before + 1e-6


@pytest.mark.parametrize("suffix", [".sdf", ".mol"])
def test_template_box_center_and_input_exclusion(tmp_path, capsys, suffix):
    pytest.importorskip("rdkit")
    from rdkit import Chem

    mol = _embedded_ethanol()
    mol.SetProp("_Name", "template")
    template = tmp_path / f"co-crystal{suffix}"
    if suffix == ".sdf":
        vina.write_pose_sdf(mol, template)
    else:
        Chem.MolToMolFile(mol, str(template))
    reference = tmp_path / "other.sdf"
    vina.write_pose_sdf(mol, reference)
    files = {"template_ligand": template.name, "ref_ligand": reference.name}
    template_mol = vina.load_template_molecule(vina.load_template_path(files, tmp_path))
    center = vina.resolve_docking_center(
        {}, None, mode="template_dock", template_mol=template_mol,
    )
    assert center == pytest.approx(mol.GetConformer().GetPositions().mean(axis=0), abs=5e-5)
    pocket = _receptor_pdb(tmp_path / "pocket.pdb")
    assert vina.resolve_docking_center(
        {}, pocket, mode="template_dock", template_mol=template_mol,
    ) == vina.pocket_center(pocket)
    explicit = {"center_x": 1, "center_y": 2, "center_z": 3}
    assert vina.resolve_docking_center(
        explicit, pocket, mode="template_dock", template_mol=template_mol,
    ) == [1, 2, 3]

    # Not even the directory scan may pick either input when no ligand is present.
    with pytest.raises(SystemExit, match="no readable ligand input"):
        vina.load_ligands(
            files, tmp_path, 42, tmp_path, exclude_non_screening_ligands=True,
        )
    excluded = ["co-crystal.sdf", "other.sdf"] if suffix == ".sdf" else ["other.sdf"]
    assert capsys.readouterr().err.strip() == (
        f"warning: excluded {len(excluded)} non-screening ligand input(s): {', '.join(excluded)}"
    )
    excluded_out = []
    (tmp_path / "library.csv").write_text("molecule_id,smiles\nprobe,CCO\n", encoding="utf-8")
    files["ligand_smiles"] = "library.csv"
    assert [
        name for name, _ in vina.load_ligands(
            files, tmp_path, 42, tmp_path, exclude_non_screening_ligands=True,
            excluded_ligands_out=excluded_out,
        )
    ] == ["probe"]
    assert excluded_out == excluded


def test_template_path_precedence(tmp_path):
    paths = {}
    for source in ("staged", "param", "binding"):
        paths[source] = tmp_path / f"{source}.sdf"
        paths[source].touch()
    params = {"template_ligand": paths["param"].name}
    bindings = {"template_ligand": paths["binding"].name}

    assert vina.load_template_path({"template_ligand": paths["staged"].name}, tmp_path, params, bindings) == paths["staged"]
    assert vina.load_template_path({}, tmp_path, params, bindings) == paths["param"]
    assert vina.load_template_path({}, tmp_path, {}, bindings) == paths["binding"]


def test_template_ligand_does_not_supply_center_in_dock_mode(tmp_path):
    """P2-5: only template_dock may derive the box centre from template_ligand."""
    pytest.importorskip("rdkit")

    mol = _embedded_ethanol()
    template = tmp_path / "template.sdf"
    vina.write_pose_sdf(mol, template)
    template_mol = vina.load_template_molecule(template)

    with pytest.raises(SystemExit, match="center"):
        vina.resolve_docking_center({}, None, mode="dock", template_mol=template_mol)
    assert vina.resolve_docking_center(
        {}, None, mode="template_dock", template_mol=template_mol,
    ) == pytest.approx(mol.GetConformer().GetPositions().mean(axis=0), abs=5e-5)


@pytest.mark.parametrize("source", [None, "TEMPLATE_DOCKING_MODULE", "PLATFORM_SHARED_DIR"])
def test_shared_template_module_loads_and_registers(monkeypatch, source):
    pytest.importorskip("rdkit")
    import sys

    monkeypatch.delenv("TEMPLATE_DOCKING_MODULE", raising=False)
    monkeypatch.delenv("PLATFORM_SHARED_DIR", raising=False)
    shared = REPO_ROOT / "deploy" / "model-images" / "shared"
    expected = shared / "template_docking.py"
    if source:
        monkeypatch.setenv(source, str(expected if source == "TEMPLATE_DOCKING_MODULE" else shared))
    module = vina._shared_template_module()
    assert Path(module.__file__).resolve() == expected
    assert sys.modules[module.__name__] is module
    assert callable(module.generate_template_conformers)
    assert callable(module.compute_in_place_core_rmsd)


@pytest.mark.parametrize(
    ("mode", "limit", "selected"),
    [("mcs", 0.5, 3), ("mcs", 0.1, None), ("shape", 0.1, 1)],
)
def test_template_dock_optimizes_and_filters_poses(tmp_path, monkeypatch, mode, limit, selected):
    pytest.importorskip("rdkit")
    import csv
    import json
    import sys
    from types import SimpleNamespace

    from rdkit import Chem
    from rdkit.Geometry import Point3D

    inputs = tmp_path / "input"
    inputs.mkdir()
    _receptor_pdb(inputs / "protein.pdb")
    template = _embedded_ethanol()
    vina.write_pose_sdf(template, inputs / "reference.sdf")
    (inputs / "library.csv").write_text("molecule_id,smiles\nprobe,CCO\n", encoding="utf-8")
    params = tmp_path / "params.json"
    params.write_text(json.dumps({
        "input_files": {
            "protein_pdb": "protein.pdb", "template_ligand": "reference.sdf", "ligand_smiles": "library.csv",
        },
        "params": {
            "mode": "template_dock", "template_mode": mode, "core_smarts": "CCO",
            "max_core_rmsd": limit, "template_num_confs": 3, "seed": 7,
            "pharmacophore_min_features": 0, "docking_score_cutoff": 0,
        },
    }), encoding="utf-8")
    out = tmp_path / "out"
    monkeypatch.setattr(sys, "argv", [
        "vina_platform.py", "--input-dir", str(inputs), "--output-dir", str(out), "--params-json", str(params),
    ])
    monkeypatch.setattr(vina.os, "_exit", lambda code: None)
    monkeypatch.setattr(vina, "prepare_receptor", lambda protein, work: (protein, []))

    def generate(ref, target, **kwargs):
        assert kwargs == {"mode": mode, "core_smarts": "CCO", "num_confs": 3, "seed": 7}
        assert target.GetProp("_Name") == "probe"
        return SimpleNamespace(
            conformers=[Chem.Mol(ref) for _ in range(3)],
            template_atom_indices=(0, 1, 2) if mode == "mcs" else (),
            target_atom_indices=(0, 1, 2) if mode == "mcs" else (),
        )

    shared = vina._shared_template_module()
    monkeypatch.setattr(shared, "generate_template_conformers", generate)
    monkeypatch.setattr(vina, "_shared_template_module", lambda: shared)

    # Non-identity atom serial mapping: PDBQT writes atom 2 before atoms 0 and 1.
    atom_order = (2, 0, 1)
    prepared = {}
    optimized = {}
    visits = []

    def atom_lines(mol):
        points = mol.GetConformer().GetPositions()
        return "\n".join(
            _pdb_line("ATOM", serial, "C", "LIG", "A", 1, *points[idx])
            for serial, idx in enumerate(atom_order, start=1)
        )

    def prep(mol, path, *, add_index_map):
        assert add_index_map is (mode == "mcs")
        path.write_text("REMARK INDEX MAP 3 1 1 2\nREMARK INDEX MAP 2 3\n" + atom_lines(mol), encoding="utf-8")
        prepared[path] = mol
        return path

    monkeypatch.setattr(vina, "prepare_ligand_pdbqt", prep)

    class FakeVina:
        def __init__(self, **kwargs):
            self.ligand = None

        def set_receptor(self, path):
            assert Path(path).name == "protein.pdb"

        def compute_vina_maps(self, *, center, box_size):
            assert self.ligand is None
            assert center == pytest.approx(vina.centroid_of_mol(template), abs=5e-5)
            assert box_size == [22.0] * 3

        def set_ligand_from_file(self, path):
            self.ligand = prepared[Path(path)]

        def optimize(self):
            visits.append(self.ligand)
            return [-12.0, -8.0, -9.0][len(visits) - 1], 0.0

        def dock(self, **kwargs):
            pytest.fail("template docking must not call Vina.dock()")

        def write_pose(self, path, *, overwrite):
            assert overwrite
            mol = Chem.Mol(self.ligand)
            conf = mol.GetConformer()
            shift = [1.5, 0.2, 0.4][len(visits) - 1]
            for idx in range(mol.GetNumAtoms()):
                conf.SetAtomPosition(idx, conf.GetAtomPosition(idx) + Point3D(shift, 0, 0))
            Path(path).write_text(atom_lines(mol), encoding="utf-8")
            optimized[path] = mol

    class FakePDBQTMolecule:
        @staticmethod
        def from_file(path, **kwargs):
            return optimized[path]

    monkeypatch.setitem(sys.modules, "vina", SimpleNamespace(Vina=FakeVina))
    monkeypatch.setitem(sys.modules, "meeko", SimpleNamespace(
        PDBQTMolecule=FakePDBQTMolecule,
        RDKitMolCreate=SimpleNamespace(from_pdbqt_mol=lambda mol: [mol]),
    ))
    vina.main()

    assert len(visits) == 3
    with (out / "artifacts" / "docking_results.csv").open(newline="", encoding="utf-8") as handle:
        row, = csv.DictReader(handle)
    assert row["molecule_id"] == "probe"
    poses = out / "artifacts" / "docked_poses.sdf"
    if selected is None:
        assert row["stage_docking"] == "false"
        assert "max_core_rmsd" in row["error"]
        assert poses.stat().st_size == 0
    else:
        assert row["docking_score"] == {1: "-12.000", 3: "-9.000"}[selected]
        assert row["num_poses"] == ("2" if mode == "mcs" else "3")
        assert row["stage_docking"] == row["passes"] == "true"
        pose, = Chem.SDMolSupplier(str(poses), removeHs=False)
        assert pose.GetProp("affinity_kcal_mol") == row["docking_score"]
        assert pose.GetProp("core_rmsd") == row["core_rmsd"]
        if mode == "mcs":
            assert float(row["core_rmsd"]) == pytest.approx(0.4, abs=0.001)
        else:
            assert row["core_rmsd"] == ""


def _pdbqt_atoms(coordinates):
    return "\n".join(
        _pdb_line("ATOM", serial, "C", "LIG", "A", 1, *point)
        for serial, point in sorted(coordinates.items())
    )


def test_optimized_core_coordinates_parses_wrapped_meeko_index_map(tmp_path):
    """Meeko 0.6.1 wraps INDEX MAP over several lines (same prefix each line)."""
    pytest.importorskip("rdkit")
    from rdkit import Chem

    mol = Chem.MolFromSmiles("CCCO")
    conformer = Chem.Conformer(mol.GetNumAtoms())
    conformer.Set3D(True)
    for index in range(mol.GetNumAtoms()):
        conformer.SetAtomPosition(index, (float(index), 0.0, 0.0))
    mol.AddConformer(conformer)
    before = mol.GetConformer().GetPositions().copy()

    ligand = tmp_path / "ligand.pdbqt"
    ligand.write_text(
        "REMARK SMILES IDX 1 1 2 2\n"
        "REMARK INDEX MAP 1 3 2 1 3 4\n"
        "REMARK INDEX MAP 4 2\n"
        "REMARK H PARENT 1 5\n",
        encoding="utf-8",
    )
    pose = tmp_path / "pose.pdbqt"
    pose.write_text(
        _pdbqt_atoms({
            1: (30.0, 0.0, 0.0),
            2: (40.0, 0.0, 0.0),
            3: (10.0, 0.0, 0.0),
            4: (20.0, 0.0, 0.0),
        }) + "\n",
        encoding="utf-8",
    )

    result = vina._optimized_core_coordinates(mol, ligand, pose, (0, 1, 2, 3))

    expected = [(10.0, 0.0, 0.0), (30.0, 0.0, 0.0), (20.0, 0.0, 0.0), (40.0, 0.0, 0.0)]
    for index, point in enumerate(expected):
        position = result.GetConformer().GetAtomPosition(index)
        assert (position.x, position.y, position.z) == pytest.approx(point)
    assert (mol.GetConformer().GetPositions() == before).all()


def test_optimized_core_coordinates_accepts_real_meeko_output(tmp_path):
    """Use Meeko itself when available; otherwise the wrapped sample above runs."""
    pytest.importorskip("rdkit")
    MoleculePreparation = pytest.importorskip("meeko").MoleculePreparation
    PDBQTWriterLegacy = pytest.importorskip("meeko").PDBQTWriterLegacy

    mol = _embedded_ethanol()
    preparations = MoleculePreparation().prepare(mol)
    assert preparations
    pdbqt, success, error = PDBQTWriterLegacy.write_string(
        preparations[0], add_index_map=True,
    )
    assert success, error
    assert "REMARK INDEX MAP" in pdbqt
    ligand = tmp_path / "meeko-ligand.pdbqt"
    ligand.write_text(pdbqt, encoding="utf-8")

    result = vina._optimized_core_coordinates(mol, ligand, ligand, (0, 1, 2))

    for index in (0, 1, 2):
        actual = result.GetConformer().GetAtomPosition(index)
        expected = mol.GetConformer().GetAtomPosition(index)
        assert (actual.x, actual.y, actual.z) == pytest.approx(
            (expected.x, expected.y, expected.z), abs=1e-3,
        )
