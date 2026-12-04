#!/usr/bin/env python3
"""AutoDock Vina docking entry for the SCIMINER Kubernetes model runtime.

Inputs (standard artifacts, resolved from params.json ``input_files``):
  * protein_structure@1 -> protein_pdb (PDB/CIF)
  * ligand_structure@1  -> ligand_sdf (SDF, one or more molecules) OR
    molecule_table@1    -> ligand_smiles (CSV with a SMILES column)
  * binding_pocket@1    -> binding_pocket (optional; PDB/MOL2/SDF defining the box centre)
  * ligand_structure@1  -> template_ligand (optional SDF/MOL; required for template_dock)

Outputs (result.v2):
  * molecule_table@1  : docking_results (per-molecule stage flags / affinity / RMSD)
  * ligand_structure@1: docked_poses (best pose per kept ligand, multi-record SDF)
  * run_report@1      : run metadata

The funnel is real:
  1. input ligands
  2. pharmacophore features >= pharmacophore_min_features (RDKit feature factory)
  3. docking completed
  4. docking score <= docking_score_cutoff
  5. optional 3D reference pharmacophore filter
  6. top_n kept (best scores first)
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import importlib.util
import json
import math
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

sys.path.insert(0, os.environ.get("PLATFORM_SHARED_DIR") or str(Path(__file__).resolve().parents[2] / "shared"))
from pharmacophore import (  # noqa: E402
    PHARMACOPHORE_COLUMNS,
    REFERENCE_NO_FEATURES,
    REFERENCE_REQUIRED,
    extract_3d_pharmacophore_features,
    parse_pharmacophore_parameters,
    pose_pharmacophore_columns,
    validate_reference_in_docking_box,
)

FEATURE_FAMILIES = ("Donor", "Acceptor", "Aromatic", "Hydrophobe")
MODES = ("dock", "template_dock")
TEMPLATE_MODES = ("mcs", "shape")

# 结晶水与溶剂：进受体前必须清掉，否则 mk_prepare_receptor 会把它们当成可配位
# 残基，Vina 网格里也会多出一堆占据点，盒子中心/打分都被带偏。
WATER_RESIDUES = frozenset({"HOH", "WAT", "DOD", "TIP", "TIP3", "SOL"})

# 常见金属离子与元素符号：金属位点往往是结合口袋的一部分，删掉会让口袋失去静电特征。
METAL_IONS = frozenset(
    {
        "LI", "NA", "NA1", "K", "K1", "RB", "CS", "MG", "MG2", "CA", "CA2", "SR", "BA",
        "MN", "MN2", "FE", "FE2", "FE3", "CO", "CO2", "NI", "NI2", "CU", "CU1", "CU2",
        "ZN", "ZN2", "CD", "HG", "AL", "GA", "IN", "TL", "PB", "MO", "W", "PT", "AU", "AG",
        "CL", "BR", "IOD",
    }
)
METAL_ELEMENTS = frozenset(
    {
        "LI", "NA", "K", "RB", "CS", "MG", "CA", "SR", "BA",
        "MN", "FE", "CO", "NI", "CU", "ZN", "CD", "HG",
        "AL", "GA", "IN", "TL", "PB", "MO", "W", "PT", "AU", "AG",
    }
)
# 必需辅因子与辅酶：保留其重原子，避免把 CYP450 血红素、激酶 ATP 或黄素等辅酶骨架误删。
COFACTOR_RESNAMES = frozenset(
    {
        "HEM", "HEC", "HEA", "FAD", "FMN", "NAD", "NAP", "NDP", "NAI",
        "PLP", "PMP", "TPP", "ATP", "ADP", "AMP", "GTP", "GDP", "ANP", "ACP",
        "SAM", "SAH", "COA", "BTN", "FES", "SF4",
    }
)


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def file_ref(output_dir: Path, relative: str) -> dict[str, str]:
    path = output_dir / relative
    if not path.is_file():
        raise SystemExit(f"declared output file is missing: {relative}")
    return {"path": relative, "sha256": sha256_file(path)}


def write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def resolve_input(input_dir: Path, value: str) -> Path:
    candidates = [
        Path(value),
        input_dir / value,
        input_dir / Path(value).name,
        input_dir.parent / value,
    ]
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    raise SystemExit(f"input file not found: {value}")


def _is_template_or_reference_key(key: str) -> bool:
    lowered = key.lower()
    return "template" in lowered or "reference" in lowered or lowered.startswith("ref_")


def _non_screening_ligand_input(key: str) -> bool:
    return _is_template_or_reference_key(key) or "pocket" in key.lower()


def pick_input(
    files: dict[str, str],
    input_dir: Path,
    keywords: tuple[str, ...],
    suffixes: tuple[str, ...],
    *,
    allow_fallback: bool = True,
    excluded_paths: Optional[set[Path]] = None,
    exclude_template_inputs: bool = False,
) -> Optional[Path]:
    excluded_paths = excluded_paths or set()
    for key, value in files.items():
        low = key.lower()
        if exclude_template_inputs and _is_template_or_reference_key(low):
            continue
        if any(word in low for word in keywords):
            candidate = resolve_input(input_dir, value)
            if candidate.suffix.lower() in suffixes and candidate.resolve() not in excluded_paths:
                return candidate
    for path in sorted(input_dir.rglob("*")):
        if not path.is_file() or path.suffix.lower() not in suffixes:
            continue
        parts = path.relative_to(input_dir).parts
        if (
            path.resolve() in excluded_paths
            or (exclude_template_inputs and any(map(_is_template_or_reference_key, parts)))
        ):
            continue
        if not allow_fallback:
            rel = "/".join(parts).lower()
            if rel.startswith(("protein", "receptor", "ligand")):
                continue
            if not any(word in rel for word in keywords):
                continue
        return path
    return None


def _is_metal_hetatm(line: str, resname: str) -> bool:
    if resname in METAL_IONS:
        return True
    element = line[76:78].strip().upper() if len(line) >= 78 else ""
    return element in METAL_ELEMENTS


def strip_receptor_heterogens(
    pdb: Path,
    target: Path,
    *,
    removed_out: Optional[List[str]] = None,
) -> Path:
    """清理受体 PDB：去掉结晶水与可移除的共晶有机小分子，保留蛋白、金属离子与必需辅因子。

    保留规则：
    1. 所有 ``ATOM`` / ``TER`` / ``END`` —— 标准蛋白链；
    2. ``HETATM`` 中的金属离子（按 :data:`METAL_IONS` 与元素列判定）；
    3. ``HETATM`` 中的必需辅因子（:data:`COFACTOR_RESNAMES`，如 HEM/FAD/NAD/PLP/ATP/SAM）；
    4. 聚合物型 ``HETATM``（如 MSE、SEP 等修饰残基）——判据是残基内有 ``CA`` 原子。

    其余 ``HETATM``（缓冲液、去污剂、非辅因子共晶配体）一律剔除并可记录到 ``removed_out``。
    非 PDB 输入（CIF）原样返回。
    """
    if pdb.suffix.lower() != ".pdb":
        return pdb

    lines = pdb.read_text(encoding="utf-8", errors="ignore").splitlines()
    polymer_heter: set[tuple[str, str, str]] = set()
    for line in lines:
        if not line.startswith("HETATM"):
            continue
        resname = line[17:20].strip().upper()
        atom_name = line[12:16].strip().upper()
        if resname in WATER_RESIDUES:
            continue
        if atom_name == "CA":
            polymer_heter.add((line[21:22], line[22:26].strip(), line[26:27]))

    kept: List[str] = []
    removed_seen: set[str] = set()
    for line in lines:
        if line.startswith("HETATM"):
            resname = line[17:20].strip().upper()
            residue_key = (line[21:22], line[22:26].strip(), line[26:27])
            if resname in WATER_RESIDUES:
                continue
            if (
                not _is_metal_hetatm(line, resname)
                and resname not in COFACTOR_RESNAMES
                and residue_key not in polymer_heter
            ):
                label = f"{resname}:{residue_key[0].strip() or '-'}:{residue_key[1]}"
                if label not in removed_seen:
                    removed_seen.add(label)
                    if removed_out is not None:
                        removed_out.append(label)
                continue
        kept.append(line)

    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("\n".join(kept).rstrip("\n") + "\n", encoding="utf-8")
    return target


def prepare_receptor(pdb: Path, work: Path) -> Tuple[Path, List[str]]:
    stripped: List[str] = []
    receptor_input = strip_receptor_heterogens(
        pdb, work / "receptor_input.pdb", removed_out=stripped
    )
    subprocess.run(
        [
            "mk_prepare_receptor.py",
            "--read_pdb",
            str(receptor_input),
            "-o",
            str(work / "receptor"),
            "-p",
            "--allow_bad_res",
            "--default_altloc",
            "A",
        ],
        check=True,
        capture_output=True,
        text=True,
    )
    pdbqt = work / "receptor.pdbqt"
    if not pdbqt.is_file():
        raise SystemExit("receptor.pdbqt not produced by mk_prepare_receptor.py")
    return pdbqt, stripped


def count_pharmacophore_features(mol) -> int:
    """Count RDKit base pharmacophore features used by the funnel."""
    from rdkit import RDConfig
    from rdkit.Chem import ChemicalFeatures

    factory = ChemicalFeatures.BuildFeatureFactory(
        os.path.join(RDConfig.RDDataDir, "BaseFeatures.fdef")
    )
    features = factory.GetFeaturesForMol(mol)
    return sum(1 for feature in features if feature.GetFamily() in FEATURE_FAMILIES)


def descriptor_values(mol) -> Dict[str, Any]:
    from rdkit.Chem import Descriptors, QED, rdMolDescriptors

    try:
        qed = float(QED.qed(mol))
    except Exception:
        qed = None
    return {
        "mol_weight": round(float(Descriptors.MolWt(mol)), 3),
        "logp": round(float(Descriptors.MolLogP(mol)), 3),
        "tpsa": round(float(rdMolDescriptors.CalcTPSA(mol)), 3),
        "qed": round(qed, 3) if qed is not None else "",
    }


def smiles_of(mol) -> str:
    from rdkit import Chem

    try:
        return Chem.MolToSmiles(Chem.RemoveHs(mol), canonical=True)
    except Exception:
        return ""


def read_smiles_rows(path: Path) -> List[Tuple[str, str]]:
    """Return (molecule_id, smiles) from a CSV with a SMILES-like column."""
    rows: List[Tuple[str, str]] = []
    with path.open("r", encoding="utf-8-sig", errors="replace", newline="") as handle:
        reader = csv.DictReader(handle)
        if not reader.fieldnames:
            return rows
        smiles_key = next(
            (field for field in reader.fieldnames if field.strip().lower() == "smiles"),
            None,
        )
        if smiles_key is None:
            smiles_key = next(
                (field for field in reader.fieldnames if "smiles" in field.strip().lower()),
                None,
            )
        if smiles_key is None:
            raise SystemExit("ligand CSV must contain a SMILES column")
        id_key = next(
            (
                field
                for field in reader.fieldnames
                if field.strip().lower() in {"molecule_id", "ligand_id", "name", "id"}
            ),
            None,
        )
        for index, row in enumerate(reader, start=1):
            smiles = (row.get(smiles_key) or "").strip()
            if not smiles:
                continue
            molecule_id = (row.get(id_key) or "").strip() if id_key else ""
            rows.append((molecule_id or f"ligand_{index:03d}", smiles))
    return rows


def optimize_geometry(mol, max_iters: int = 200) -> bool:
    """对 ETKDG 嵌入的构象做力场优化，返回是否成功。

    ETKDG 只保证「键长键角像样、不打架」，能量上经常还停在局部高点：芳环翘曲、
    氢键给体朝向不合理。直接拿这种构象去生成 PDBQT，Vina 打分会被初始几何
    系统性带偏。MMFF94 参数覆盖不足时（金属配位、罕见杂环）退回 UFF。
    """
    from rdkit.Chem import AllChem

    try:
        if AllChem.MMFFHasAllMoleculeParams(mol):
            AllChem.MMFFOptimizeMolecule(mol, maxIters=max_iters)
        else:
            AllChem.UFFOptimizeMolecule(mol, maxIters=max_iters)
    except Exception as exc:  # noqa: BLE001 - 几何优化失败不应阻断整批对接
        print(f"ligand geometry optimization skipped: {exc}", file=sys.stderr, flush=True)
        return False
    return True


def ensure_3d(mol, seed: int):
    from rdkit import Chem
    from rdkit.Chem import AllChem

    mol = Chem.AddHs(mol, addCoords=True)
    if mol.GetNumConformers() == 0:
        params = AllChem.ETKDGv3()
        params.randomSeed = int(seed)
        if AllChem.EmbedMolecule(mol, params) != 0:
            return None
    optimize_geometry(mol)
    return mol


def load_ligands(
    files: dict[str, str], input_dir: Path, seed: int, work: Path,
    *, exclude_non_screening_ligands: bool = False,
    non_screening_paths: tuple[Path, ...] = (),
    excluded_ligands_out: Optional[list[str]] = None,
) -> List[Tuple[str, Any]]:
    from rdkit import Chem

    excluded_paths: set[Path] = set()
    if exclude_non_screening_ligands:
        ligand_suffixes = {".sdf", ".csv"}
        excluded_paths.update(path.resolve() for path in non_screening_paths if path.suffix.lower() in ligand_suffixes)
        skipped_names = set()
        screening_files = {}
        for key, value in files.items():
            if not _non_screening_ligand_input(key):
                screening_files[key] = value
                continue
            if Path(value).suffix.lower() not in ligand_suffixes:
                continue
            try:
                excluded_paths.add(resolve_input(input_dir, value).resolve())
            except SystemExit:
                skipped_names.add(value)
        files = screening_files
        for path in input_dir.rglob("*"):
            if path.suffix.lower() in ligand_suffixes and path.is_file() and any(
                map(_non_screening_ligand_input, path.relative_to(input_dir).parts)
            ):
                excluded_paths.add(path.resolve())
        for path in excluded_paths:
            skipped_names.add(path.relative_to(input_dir).as_posix() if path.is_relative_to(input_dir) else path.name)
        if skipped_names:
            names = sorted(skipped_names)
            print(f"warning: excluded {len(names)} non-screening ligand input(s): {', '.join(names)}", file=sys.stderr)
            if excluded_ligands_out is not None:
                excluded_ligands_out.extend(names)

    sdf = pick_input(
        files,
        input_dir,
        ("ligand_sdf", "ligand", "sdf"),
        (".sdf",),
        excluded_paths=excluded_paths,
    )
    if sdf is not None:
        supplier = Chem.SDMolSupplier(str(sdf), removeHs=False)
        molecules = []
        for index, mol in enumerate(supplier, start=1):
            if mol is None:
                continue
            name = mol.GetProp("_Name") if mol.HasProp("_Name") else ""
            molecules.append((name or f"ligand_{index:03d}", mol))
        if molecules:
            return molecules

    table = pick_input(
        files,
        input_dir,
        ("ligand_smiles", "smiles", "csv"),
        (".csv",),
        excluded_paths=excluded_paths,
    )
    if table is not None:
        molecules = []
        for molecule_id, smiles in read_smiles_rows(table):
            mol = Chem.MolFromSmiles(smiles)
            if mol is None:
                continue
            mol.SetProp("_Name", molecule_id)
            molecules.append((molecule_id, mol))
        if molecules:
            return molecules

    raise SystemExit("no readable ligand input found (expected ligand_sdf SDF or ligand_smiles CSV)")


def prepare_ligand(mol, work: Path, index: int, seed: int):
    prepared = ensure_3d(mol, seed)
    if prepared is None:
        raise RuntimeError("RDKit failed to generate 3D coordinates")
    return prepared, prepare_ligand_pdbqt(prepared, work / f"ligand_{index}.pdbqt")


def prepare_ligand_pdbqt(mol, pdbqt: Path, *, add_index_map: bool = False) -> Path:
    sdf = pdbqt.with_suffix(".sdf")
    write_pose_sdf(mol, sdf)
    command = ["mk_prepare_ligand.py", "-i", str(sdf), "-o", str(pdbqt)]
    if add_index_map:
        command.append("--add_index_map")
    subprocess.run(command, check=True, capture_output=True, text=True)
    return pdbqt


def load_template_molecule(path: Path):
    from rdkit import Chem

    if path.suffix.lower() not in {".sdf", ".mol"}:
        raise SystemExit(f"template ligand must be SDF/MOL, got: {path.name}")
    if not path.is_file():
        raise SystemExit(f"template ligand not found: {path}")
    if path.suffix.lower() == ".mol":
        mol = Chem.MolFromMolFile(str(path), removeHs=False)
        molecules = (mol,) if mol is not None else ()
    else:
        molecules = Chem.SDMolSupplier(str(path), removeHs=False)
    for mol in molecules:
        if mol is not None and mol.GetNumAtoms() and mol.GetNumConformers() and mol.GetConformer().Is3D():
            return mol
    raise SystemExit(f"template ligand has no 3D conformer: {path.name}")


def load_template_path(
    files: dict[str, str], input_dir: Path, run_params: Optional[dict] = None,
    input_bindings: Optional[dict] = None,
) -> Optional[Path]:
    for key, value in files.items():
        if key.lower() == "template_ligand":
            return resolve_input(input_dir, value)
    for source in (run_params or {}, input_bindings or {}):
        if source.get("template_ligand"):
            return resolve_input(input_dir, str(source["template_ligand"]))
    return None


def _shared_template_module() -> Optional[Any]:
    """Load the shared RDKit template docking helpers if available."""
    candidates: List[Path] = []
    configured = os.environ.get("TEMPLATE_DOCKING_MODULE")
    if configured:
        candidates.append(Path(configured))
    shared_dir = os.environ.get("PLATFORM_SHARED_DIR")
    if shared_dir:
        candidates.append(Path(shared_dir) / "template_docking.py")
    candidates.extend(
        [
            Path("/opt/aidd/shared/template_docking.py"),
            Path(__file__).resolve().parents[2] / "shared" / "template_docking.py",
        ]
    )
    for path in candidates:
        if not path.is_file():
            continue
        spec = importlib.util.spec_from_file_location("aidd_vina_template_docking", path)
        if spec is None or spec.loader is None:
            continue
        module = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = module
        try:
            spec.loader.exec_module(module)
        except Exception:
            sys.modules.pop(spec.name, None)
            raise
        return module
    return None


def _optimized_core_coordinates(conformer, ligand_pdbqt: Path, pose_pdbqt: Path, core_indices):
    """Apply Vina's core coordinates in the original RDKit atom order.

    Meeko decodes poses in SMILES order, which need not match the atom indices
    in the shared conformer bundle. Its INDEX MAP connects the input SDF atom
    indices to PDBQT serials (both one-based); Vina preserves those serials.
    """
    from rdkit import Chem

    prefix = "REMARK INDEX MAP "
    atom_serials = {}
    for line in ligand_pdbqt.read_text(encoding="utf-8").splitlines():
        if line.startswith(prefix):
            try:
                indices = [int(part) for part in line[len(prefix):].split()]
            except ValueError as exc:
                raise RuntimeError(f"invalid REMARK INDEX MAP line: {line!r}") from exc
            if len(indices) % 2:
                raise RuntimeError(f"odd number of indices in REMARK INDEX MAP line: {line!r}")
            atom_serials.update(zip((index - 1 for index in indices[::2]), indices[1::2]))
    if not atom_serials:
        raise RuntimeError(f"{ligand_pdbqt.name} has no REMARK INDEX MAP entries")
    coordinates = {
        int(line[6:11]): (float(line[30:38]), float(line[38:46]), float(line[46:54]))
        for line in pose_pdbqt.read_text(encoding="utf-8").splitlines()
        if line.startswith(("ATOM  ", "HETATM"))
    }
    pose = Chem.Mol(conformer)
    pose_conf = pose.GetConformer()
    for idx in core_indices:
        point = coordinates.get(atom_serials.get(idx))
        if point is None or not all(map(math.isfinite, point)):
            raise RuntimeError(f"optimized PDBQT is missing valid coordinates for core atom {idx}")
        pose_conf.SetAtomPosition(idx, point)
    return pose


def write_pose_sdf(mol, out_sdf: Path) -> None:
    from rdkit import Chem

    with Chem.SDWriter(str(out_sdf)) as writer:
        writer.write(mol)


def _template_dock_ligand(
    vina,
    template_mol,
    molecule,
    *,
    module,
    template_mode: str,
    core_smarts: Optional[str],
    template_num_confs: int,
    max_core_rmsd: float,
    seed: int,
    work: Path,
    index: int,
) -> Tuple[float, Path, Optional[float], int]:
    bundle = module.generate_template_conformers(
        template_mol,
        molecule,
        mode=template_mode,
        core_smarts=core_smarts or None,
        num_confs=template_num_confs,
        seed=seed,
    )
    if not bundle.conformers:
        raise RuntimeError("template conformer generator returned no conformers")
    if template_mode == "mcs" and (
        not bundle.template_atom_indices or not bundle.target_atom_indices
    ):
        raise RuntimeError("template conformer generator returned no MCS atom mapping")

    candidates = []
    for conformer_index, conformer in enumerate(bundle.conformers, start=1):
        ligand_pdbqt = prepare_ligand_pdbqt(
            conformer,
            work / f"ligand_{index}_{conformer_index}.pdbqt",
            add_index_map=template_mode == "mcs",
        )
        vina.set_ligand_from_file(str(ligand_pdbqt))
        affinity = float(vina.optimize()[0])
        if not math.isfinite(affinity):
            continue
        optimized_path = work / f"optimized_{index}_{conformer_index}.pdbqt"
        vina.write_pose(str(optimized_path), overwrite=True)
        core_rmsd = None
        if template_mode == "mcs":
            mapped_pose = _optimized_core_coordinates(
                conformer, ligand_pdbqt, optimized_path, bundle.target_atom_indices
            )
            core_rmsd = module.compute_in_place_core_rmsd(
                template_mol,
                mapped_pose,
                bundle.template_atom_indices,
                bundle.target_atom_indices,
            )
            if not math.isfinite(core_rmsd) or core_rmsd > max_core_rmsd:
                continue
        candidates.append((affinity, optimized_path, core_rmsd))

    if not candidates:
        if template_mode == "mcs":
            raise RuntimeError("no template-docked pose passed max_core_rmsd")
        raise RuntimeError("Vina produced no template-docked pose")
    affinity, best_path, core_rmsd = min(candidates, key=lambda item: item[0])
    return affinity, best_path, core_rmsd, len(candidates)


def centroid_of_mol(mol) -> List[float]:
    conf = mol.GetConformer()
    xs = [conf.GetAtomPosition(i).x for i in range(mol.GetNumAtoms())]
    ys = [conf.GetAtomPosition(i).y for i in range(mol.GetNumAtoms())]
    zs = [conf.GetAtomPosition(i).z for i in range(mol.GetNumAtoms())]
    return [sum(xs) / len(xs), sum(ys) / len(ys), sum(zs) / len(zs)]


def protein_center(pdb: Path) -> Optional[List[float]]:
    points: List[Tuple[float, float, float]] = []
    try:
        for line in pdb.read_text(encoding="utf-8", errors="ignore").splitlines():
            if line.startswith(("ATOM  ", "HETATM")):
                points.append(
                    (float(line[30:38]), float(line[38:46]), float(line[46:54]))
                )
    except (ValueError, OSError):
        return None
    if not points:
        return None
    return [
        sum(point[0] for point in points) / len(points),
        sum(point[1] for point in points) / len(points),
        sum(point[2] for point in points) / len(points),
    ]


def pocket_center(path: Optional[Path]) -> Optional[List[float]]:
    if path is None:
        return None
    suffix = path.suffix.lower()
    if suffix == ".pdb":
        return protein_center(path)
    if suffix == ".sdf":
        from rdkit import Chem

        supplier = Chem.SDMolSupplier(str(path), removeHs=False)
        for mol in supplier:
            if mol is not None and mol.GetNumConformers() > 0:
                return centroid_of_mol(mol)
        return None
    if suffix == ".mol2":
        points: List[Tuple[float, float, float]] = []
        in_atoms = False
        for line in path.read_text(encoding="utf-8", errors="ignore").splitlines():
            if line.startswith("@<TRIPOS>ATOM"):
                in_atoms = True
                continue
            if line.startswith("@<TRIPOS>") and in_atoms:
                break
            if not in_atoms or not line.strip():
                continue
            parts = line.split()
            if len(parts) >= 5:
                try:
                    points.append((float(parts[2]), float(parts[3]), float(parts[4])))
                except ValueError:
                    continue
        if points:
            return [
                sum(point[0] for point in points) / len(points),
                sum(point[1] for point in points) / len(points),
                sum(point[2] for point in points) / len(points),
            ]
    return None


def _finite_float(value: Any) -> Optional[float]:
    """把参数值转成有限浮点数；空串 / None / NaN / inf 一律视为「没提供」。"""
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _receptor_bounds(pdb: Optional[Path]) -> Optional[Tuple[Tuple[float, float, float], Tuple[float, float, float]]]:
    if pdb is None or pdb.suffix.lower() != ".pdb" or not pdb.is_file():
        return None
    xs: List[float] = []
    ys: List[float] = []
    zs: List[float] = []
    try:
        for line in pdb.read_text(encoding="utf-8", errors="ignore").splitlines():
            if line.startswith(("ATOM  ", "HETATM")):
                xs.append(float(line[30:38]))
                ys.append(float(line[38:46]))
                zs.append(float(line[46:54]))
    except (ValueError, OSError):
        return None
    if not xs:
        return None
    return (min(xs), min(ys), min(zs)), (max(xs), max(ys), max(zs))


def resolve_docking_center(
    run_params: dict[str, Any],
    pocket_file: Optional[Path],
    *,
    mode: str = "dock",
    template_mol=None,
    receptor_pdb: Optional[Path] = None,
    box_size: float = 22.0,
) -> List[float]:
    """Resolve the box centre without falling back to blind docking."""
    if mode not in MODES:
        raise SystemExit(f"invalid mode {mode!r}; expected one of {', '.join(MODES)}")
    explicit = [
        _finite_float(run_params.get("center_x")),
        _finite_float(run_params.get("center_y")),
        _finite_float(run_params.get("center_z")),
    ]
    if all(value is not None for value in explicit):
        center: Optional[List[float]] = [float(value) for value in explicit]
    else:
        center = pocket_center(pocket_file)
        if center is not None and not all(map(math.isfinite, center)):
            center = None
        if center is None and mode == "template_dock" and template_mol is not None:
            center = centroid_of_mol(template_mol)

    if center is None or not all(map(math.isfinite, center)):
        hint = (
            "center_x/center_y/center_z, a binding pocket file with coordinates, "
            "or (template_dock only) a template_ligand"
        )
        raise SystemExit(
            f"docking box center is undefined: provide {hint}"
        )

    bounds = _receptor_bounds(receptor_pdb)
    if bounds is not None:
        mins, maxs = bounds
        margin = max(float(box_size), 30.0)
        for axis, coord in enumerate(center):
            if coord < mins[axis] - margin or coord > maxs[axis] + margin:
                raise SystemExit(
                    f"docking center {center} lies outside receptor bounds "
                    f"[{mins[axis]:.1f}, {maxs[axis]:.1f}] +/- {margin:.1f}"
                )

    return center


def read_pose_scores(pose_pdbqt: Path) -> list[tuple[float, float, float]]:
    scores: list[tuple[float, float, float]] = []
    for line in pose_pdbqt.read_text(encoding="utf-8", errors="ignore").splitlines():
        if not line.startswith("REMARK VINA RESULT:"):
            continue
        parts = line.split()
        if len(parts) < 6:
            continue
        try:
            scores.append((float(parts[3]), float(parts[4]), float(parts[5])))
        except ValueError:
            continue
    return scores


def poses_to_sdf(
    pose_pdbqt: Path, out_sdf: Path, name: str, affinity: float, *, core_rmsd: Optional[str] = None
):
    from meeko import PDBQTMolecule, RDKitMolCreate

    pdbqt_mol = PDBQTMolecule.from_file(str(pose_pdbqt), is_dlg=False, skip_typing=True)
    mols = RDKitMolCreate.from_pdbqt_mol(pdbqt_mol)
    mols = [m for m in mols if m is not None]
    if not mols:
        return None
    mol = mols[0]
    mol.SetProp("_Name", name)
    mol.SetProp("affinity_kcal_mol", f"{affinity:.3f}")
    if core_rmsd is not None:
        mol.SetProp("core_rmsd", core_rmsd)
    write_pose_sdf(mol, out_sdf)
    return mol


def flag(value: bool) -> str:
    return "true" if value else "false"


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--task-id", default="unknown")
    parser.add_argument("--input-dir", required=True)
    parser.add_argument("--output-dir", required=True)
    parser.add_argument("--params-json", required=True)
    parser.add_argument("--work-dir", default="")
    parser.add_argument("--device", default="cpu")
    args = parser.parse_args()

    input_dir = Path(args.input_dir).resolve()
    output_dir = Path(args.output_dir).resolve()
    work = Path(args.work_dir or (output_dir / "work")).resolve()
    work.mkdir(parents=True, exist_ok=True)
    (output_dir / "artifacts").mkdir(parents=True, exist_ok=True)

    params = json.loads(Path(args.params_json).read_text(encoding="utf-8"))
    files = params.get("input_files") or {}
    manifest_path = input_dir / "manifest.json"
    if manifest_path.is_file():
        staged = json.loads(manifest_path.read_text(encoding="utf-8"))
        files = {
            entry["name"]: str((input_dir.parent / entry["path"]).resolve())
            for entry in staged
            if entry.get("name")
            and entry.get("path")
            and entry.get("role") != "metadata_json"
            and not str(entry.get("path", "")).endswith(".metadata_json.json")
        }

    run_params = params.get("params") or params.get("parameters") or {}

    def param(name: str, default):
        value = run_params.get(name)
        return default if value is None or value == "" else value

    pharmacophore_filter, pharmacophore_tolerance, min_match_ratio = parse_pharmacophore_parameters(param)
    mode = str(param("mode", "dock"))
    if mode not in MODES:
        raise SystemExit(f"invalid mode {mode!r}; expected one of {', '.join(MODES)}")
    try:
        template_file = load_template_path(files, input_dir, run_params, params.get("input_bindings"))
        template_mol = load_template_molecule(template_file) if template_file else None
    except (SystemExit, OSError, ValueError) as exc:
        if pharmacophore_filter:
            raise SystemExit(f"{REFERENCE_REQUIRED}: {exc}") from exc
        raise
    if pharmacophore_filter and template_mol is None:
        raise SystemExit(REFERENCE_REQUIRED)
    ref_features = extract_3d_pharmacophore_features(template_mol) if template_mol is not None else None
    if pharmacophore_filter and not ref_features:
        raise SystemExit(REFERENCE_NO_FEATURES)
    if mode == "template_dock":
        template_mode = str(param("template_mode", "mcs"))
        if template_mode not in TEMPLATE_MODES:
            raise SystemExit(
                f"invalid template_mode {template_mode!r}; "
                f"expected one of {', '.join(TEMPLATE_MODES)}"
            )
        core_smarts = str(param("core_smarts", ""))
        max_core_rmsd = float(param("max_core_rmsd", 2.0))
        if not math.isfinite(max_core_rmsd) or max_core_rmsd < 0:
            raise SystemExit("max_core_rmsd must be finite and non-negative")
        template_num_confs = int(param("template_num_confs", 10))
        if template_num_confs < 1:
            raise SystemExit("template_num_confs must be positive")

        if template_file is None:
            raise SystemExit("template_dock mode requires a template_ligand SDF or MOL input")
        template_module = _shared_template_module()
        if template_module is None:
            raise SystemExit("template_dock mode requires shared template_docking.py")

    box_size = float(param("box_size", 22.0))
    exhaustiveness = int(param("exhaustiveness", 8))
    n_poses = int(param("n_poses", 9))
    seed = int(param("seed", 42))
    min_features = int(param("pharmacophore_min_features", 3))
    score_cutoff = float(param("docking_score_cutoff", -8.0))
    top_n = max(0, int(param("top_n", 100)))

    protein = pick_input(files, input_dir, ("protein", "receptor", "pdb"), (".pdb", ".cif"))
    if protein is None:
        raise SystemExit("no protein input found")
    pocket_file = pick_input(
        files, input_dir, ("pocket",), (".pdb", ".mol2", ".sdf"),
        allow_fallback=False, exclude_template_inputs=True,
    )
    # Resolve before preparing the receptor or reading screened ligands; a missing
    # centre is an input error, never a reason to fall back to blind docking.
    docking_center = resolve_docking_center(
        run_params,
        pocket_file,
        mode=mode,
        template_mol=template_mol,
        receptor_pdb=protein,
        box_size=box_size,
    )
    if pharmacophore_filter:
        validate_reference_in_docking_box(template_mol, docking_center, box_size)

    receptor_pdbqt, stripped_heterogens = prepare_receptor(protein, work)
    excluded_ligands: list[str] = []
    ligands = load_ligands(
        files, input_dir, seed, work,
        exclude_non_screening_ligands=mode == "template_dock" or pharmacophore_filter,
        non_screening_paths=tuple(path for path in (template_file, pocket_file) if path is not None),
        excluded_ligands_out=excluded_ligands,
    )

    from rdkit import Chem
    from vina import Vina

    rows: List[Dict[str, Any]] = []
    pose_files: Dict[int, Path] = {}

    for index, (molecule_id, molecule) in enumerate(ligands, start=1):
        descriptors = descriptor_values(molecule)
        features = count_pharmacophore_features(molecule)
        row: Dict[str, Any] = {
            "molecule_id": molecule_id,
            "smiles": smiles_of(molecule),
            "mol_weight": descriptors["mol_weight"],
            "logp": descriptors["logp"],
            "tpsa": descriptors["tpsa"],
            "qed": descriptors["qed"],
            "pharmacophore_features": features,
            "stage_pharmacophore": flag(features >= min_features),
            "stage_docking": "false",
            "docking_score": "",
            "rmsd_lb": "",
            "rmsd_ub": "",
            "num_poses": "",
            "stage_cutoff": "false",
            "rank": "",
            "passes": "false",
            "error": "",
        }
        if mode == "template_dock":
            row["core_rmsd"] = ""
        if features < min_features:
            row["error"] = "pharmacophore_below_threshold"
            rows.append(row)
            continue

        try:
            center = docking_center
            size = [box_size, box_size, box_size]
            vina = Vina(
                sf_name="vina",
                cpu=max(1, os.cpu_count() or 1),
                seed=seed,
                verbosity=0,
            )
            vina.set_receptor(str(receptor_pdbqt))
            pose_single = work / f"pose_{index}.sdf"
            if mode == "template_dock":
                # Build maps for all atom types before loading the first conformer.
                vina.compute_vina_maps(center=center, box_size=size)
                best, pose_file, core_rmsd, pose_count = _template_dock_ligand(
                    vina, template_mol, molecule,
                    module=template_module,
                    template_mode=template_mode,
                    core_smarts=core_smarts,
                    template_num_confs=template_num_confs,
                    max_core_rmsd=max_core_rmsd,
                    seed=seed,
                    work=work,
                    index=index,
                )
                rmsd_lb = rmsd_ub = None
                row["core_rmsd"] = f"{core_rmsd:.6f}" if core_rmsd is not None else ""
                if poses_to_sdf(
                    pose_file, pose_single, molecule_id, best, core_rmsd=row["core_rmsd"]
                ) is None:
                    raise RuntimeError("could not decode the optimized Vina pose")
            else:
                _, ligand_pdbqt = prepare_ligand(molecule, work, index, seed)
                vina.set_ligand_from_file(str(ligand_pdbqt))
                vina.compute_vina_maps(center=center, box_size=size)
                vina.dock(exhaustiveness=exhaustiveness, n_poses=n_poses)
                pose_file = work / f"poses_{index}.pdbqt"
                vina.write_poses(str(pose_file), n_poses=n_poses, overwrite=True)
                pose_scores = read_pose_scores(pose_file)
                if pose_scores:
                    best, rmsd_lb, rmsd_ub = pose_scores[0]
                else:
                    energies = vina.energies(n_poses=n_poses)
                    best, rmsd_lb, rmsd_ub = float(energies[0][0]), None, None
                pose_count = n_poses
            row.update(
                {
                    "stage_docking": "true",
                    "docking_score": f"{best:.3f}",
                    "rmsd_lb": f"{rmsd_lb:.3f}" if rmsd_lb is not None else "",
                    "rmsd_ub": f"{rmsd_ub:.3f}" if rmsd_ub is not None else "",
                    "num_poses": pose_count,
                }
            )
            if mode == "dock":
                poses_to_sdf(pose_file, pose_single, molecule_id, best)
            if pose_single.is_file():
                pose_files[id(row)] = pose_single
            if ref_features is not None:
                if pharmacophore_filter:
                    row["stage_pharmacophore_3d"] = "false"
                pose_mol = None
                if pose_single.is_file() and pose_single.stat().st_size:
                    pose_mol = next(
                        (mol for mol in Chem.SDMolSupplier(str(pose_single), removeHs=False) if mol is not None),
                        None,
                    )
                row.update(pose_pharmacophore_columns(
                    pose_mol, ref_features, pharmacophore_filter, pharmacophore_tolerance, min_match_ratio,
                ))
        except Exception as exc:  # keep the batch alive; expose the failure per ligand
            row["error"] = str(exc)[:500]
        rows.append(row)

    docked_rows = [row for row in rows if row["stage_docking"] == "true"]
    docked_rows.sort(key=lambda row: float(row["docking_score"]))
    for rank, row in enumerate(docked_rows, start=1):
        row["rank"] = rank
        row["stage_cutoff"] = flag(float(row["docking_score"]) <= score_cutoff)

    cutoff_rows = [row for row in docked_rows if row["stage_cutoff"] == "true"]
    eligible_rows = [
        row for row in cutoff_rows
        if not pharmacophore_filter or row.get("stage_pharmacophore_3d") == "true"
    ]
    kept_rows = eligible_rows[:top_n]
    for row in kept_rows:
        row["passes"] = "true"

    poses_path = output_dir / "artifacts" / "docked_poses.sdf"
    pose_writer = None
    try:
        pose_writer = Chem.SDWriter(str(poses_path))
        for row in kept_rows:
            single = pose_files.get(id(row))
            if single is None:
                continue
            supplier = Chem.SDMolSupplier(str(single), removeHs=False)
            for mol in supplier:
                if mol is not None:
                    pose_writer.write(mol)
    finally:
        if pose_writer is not None:
            pose_writer.close()
    if not poses_path.is_file():
        poses_path.write_text("", encoding="utf-8")

    table_path = output_dir / "artifacts" / "ranked_ligands.csv"
    fieldnames = [
        "molecule_id",
        "smiles",
        "mol_weight",
        "logp",
        "tpsa",
        "qed",
        "pharmacophore_features",
        "stage_pharmacophore",
        "stage_docking",
        "docking_score",
        "rmsd_lb",
        "rmsd_ub",
        "num_poses",
        "stage_cutoff",
        "rank",
        "passes",
        "error",
    ]
    if mode == "template_dock":
        fieldnames.append("core_rmsd")
    fieldnames.extend(PHARMACOPHORE_COLUMNS)
    with table_path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(rows)
    # Keep the existing artifact path available to consumers.
    shutil.copyfile(table_path, table_path.with_name("docking_results.csv"))

    input_count = len(rows)
    pharmacophore_pass_count = sum(1 for row in rows if row["stage_pharmacophore"] == "true")
    docked_count = len(docked_rows)
    score_pass_count = len(cutoff_rows)
    kept_count = len(kept_rows)
    best_affinities = [float(row["docking_score"]) for row in docked_rows]
    summary = {
        "num_ligands": input_count,
        "pharmacophore_pass_count": pharmacophore_pass_count,
        "docked_count": docked_count,
        "score_pass_count": score_pass_count,
        "kept_count": kept_count,
    }
    if pharmacophore_filter:
        summary["pharmacophore_3d_pass_count"] = sum(row.get("stage_pharmacophore_3d") == "true" for row in rows)

    metadata_path = output_dir / "artifacts" / "metadata.json"
    write_json(
        metadata_path,
        {
            "molecule_id_field": "molecule_id",
            "source_task_id": args.task_id,
            "generated_by": "autodock-vina",
            "protein_file": protein.name,
            "pocket_file": pocket_file.name if pocket_file else None,
            "docking_center": docking_center,
            "stripped_heterogens": stripped_heterogens,
            "excluded_non_screening_ligand_count": len(excluded_ligands),
            "excluded_non_screening_ligands": excluded_ligands,
            "box_size": box_size,
            "exhaustiveness": exhaustiveness,
            "n_poses": n_poses,
            "seed": seed,
            "pharmacophore_min_features": min_features,
            "docking_score_cutoff": score_cutoff,
            "top_n": top_n,
        },
    )
    report_path = output_dir / "artifacts" / "report.json"
    write_json(
        report_path,
        {
            "source_task_id": args.task_id,
            "tool": "autodock-vina",
            "status": "succeeded",
            **summary,
            "summary": summary,
            "best_affinity_kcal_mol": min(best_affinities) if best_affinities else None,
            "docking_center": docking_center,
            "box_size": box_size,
            "exhaustiveness": exhaustiveness,
            "n_poses": n_poses,
            "seed": seed,
            "pharmacophore_min_features": min_features,
            "docking_score_cutoff": score_cutoff,
            "top_n": top_n,
        },
    )

    metrics = {
        **summary,
        "input_count": input_count,
        "best_affinity_kcal_mol": min(best_affinities) if best_affinities else None,
        "docking_center": docking_center,
    }
    result = {
        "result_version": "aidd.platform/result",
        "artifacts": {
            "docking_results": {
                "type": "molecule_table@1",
                "files": {
                    "table_file": file_ref(output_dir, "artifacts/ranked_ligands.csv"),
                    "metadata_json": file_ref(output_dir, "artifacts/metadata.json"),
                },
                "metadata": {"molecule_id_field": "molecule_id", "source_task_id": args.task_id},
            },
            "docked_poses": {
                "type": "ligand_structure@1",
                "files": {"structure_file": file_ref(output_dir, "artifacts/docked_poses.sdf")},
            },
            "report": {
                "type": "run_report@1",
                "files": {"report_json": file_ref(output_dir, "artifacts/report.json")},
                "metadata": {"source_task_id": args.task_id},
            },
        },
        "metrics": metrics,
    }
    write_json(output_dir / "result.json", result)
    sys.stdout.flush()
    sys.stderr.flush()
    os._exit(0)


if __name__ == "__main__":
    sys.exit(main())
