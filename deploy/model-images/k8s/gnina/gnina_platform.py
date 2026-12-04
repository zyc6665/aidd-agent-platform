#!/usr/bin/env python3
"""GNINA docking / minimization entry for the SCIMINER Kubernetes model runtime.

Inputs (standard artifacts, resolved from params.json ``input_files``):
  * protein_structure@1 -> protein_pdb (PDB/CIF, required)
  * ligand_structure@1  -> ligand_sdf (SDF, one or more molecules) OR
    molecule_table@1    -> ligand_smiles (CSV with a SMILES column)
  * binding_pocket@1    -> binding_pocket (optional; PDB/MOL2/SDF defining the box centre)
  * ligand_structure@1  -> template_ligand (optional reference/template ligand)

Outputs (result.v2):
  * molecule_table@1  : docking_results (per-molecule scores / core RMSD / flags)
  * ligand_structure@1: docked_poses (best pose per kept ligand, multi-record SDF)
  * run_report@1      : run metadata

Modes (``mode``):
  * ``dock``          : regular global docking / screening (default)
  * ``template_dock`` : constrained template docking. A core (``core_smarts`` or the
                        MCS between template and ligand, ``template_mode: mcs``) is
                        used to generate restricted initial conformers; GNINA then
                        runs ``--minimize`` and poses are filtered by in-place core
                        RMSD (``max_core_rmsd``).
  * ``minimize``      : local optimization of the supplied pose (``--minimize``)
  * ``score_only``    : in-place rescoring of the supplied pose (``--score_only``)

Box placement is deliberate and never blind:
  1. explicit finite ``center_x/y/z`` -> ``--center_x/y/z`` + ``--size_x/y/z``
  2. ``template_ligand``              -> ``--autobox_ligand`` + ``--autobox_add``
  3. ``binding_pocket`` with coords   -> box centred on the pocket geometry
  4. none of the above                -> no box for minimize/score_only;
                                         SystemExit for dock/template_dock (no blind docking)
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import importlib.util
import json
import math
import os
import re
import shutil
import subprocess
import sys
from dataclasses import dataclass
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

MODES = ("dock", "template_dock", "minimize", "score_only")
CNN_SCORING_MODES = ("rescore", "refinement", "all", "none")
TEMPLATE_MODES = ("mcs", "shape")
POSE_MODES = {"minimize", "score_only"}
RECEPTOR_PREP_TIMEOUT_SEC = 300
DEFAULT_GNINA_CMD_TIMEOUT_SEC = 1800

# 结晶水与溶剂：进受体前必须清掉，否则网格里多出占据点，盒子中心/打分都被带偏。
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
# 必需辅因子与辅酶：保留其重原子，避免把血红素、激酶 ATP 或黄素骨架误删。
COFACTOR_RESNAMES = frozenset(
    {
        "HEM", "HEC", "HEA", "FAD", "FMN", "NAD", "NAP", "NDP", "NAI",
        "PLP", "PMP", "TPP", "ATP", "ADP", "AMP", "GTP", "GDP", "ANP", "ACP",
        "SAM", "SAH", "COA", "BTN", "FES", "SF4",
    }
)

# GNINA 写入 SDF 的属性名在不同版本/不同模式下有大小写与下划线差异。
SCORE_ALIASES: Dict[str, Tuple[str, ...]] = {
    "minimized_affinity": (
        "minimizedAffinity",
        "minimized_affinity",
        "minimizedaffinity",
        "affinity",
    ),
    "cnn_score": ("CNNscore", "cnn_score", "cnnscore", "CNN_score"),
    "cnn_affinity": ("CNNaffinity", "cnn_affinity", "cnnaffinity", "CNN_affinity"),
}


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def file_ref(output_dir: Path, relative: str) -> dict:
    path = output_dir / relative
    if not path.is_file():
        raise SystemExit(f"declared output file is missing: {relative}")
    return {"path": relative, "sha256": sha256_file(path)}


def write_json(path: Path, payload: dict) -> None:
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


def pick_input(
    files: dict,
    input_dir: Path,
    keywords: tuple,
    suffixes: tuple,
    *,
    allow_fallback: bool = True,
    discover: bool = True,
) -> Optional[Path]:
    for key, value in files.items():
        low = key.lower()
        if any(word in low for word in keywords):
            candidate = resolve_input(input_dir, value)
            if candidate.suffix.lower() in suffixes:
                return candidate
    if not discover:
        return None
    if not allow_fallback:
        for path in sorted(input_dir.rglob("*")):
            if not path.is_file() or path.suffix.lower() not in suffixes:
                continue
            rel = str(path.relative_to(input_dir)).replace("\\", "/").lower()
            if rel.startswith(("protein", "receptor", "ligand")):
                continue
            if any(word in rel for word in keywords):
                return path
        return None
    for path in sorted(input_dir.rglob("*")):
        if path.is_file() and path.suffix.lower() in suffixes:
            return path
    return None


# ---------------------------------------------------------------- 受体清理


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

    保留规则（与 ``vina_platform.py`` 完全一致）：
    1. 所有 ``ATOM`` / ``TER`` / ``END`` —— 标准蛋白链；
    2. ``HETATM`` 中的金属离子（按 :data:`METAL_IONS` 与元素列判定）；
    3. ``HETATM`` 中的必需辅因子（:data:`COFACTOR_RESNAMES`）；
    4. 聚合物型 ``HETATM``（如 MSE、SEP 等修饰残基）——残基内有 ``CA`` 原子。

    其余 ``HETATM``（缓冲液、去污剂、非辅因子共晶配体）一律剔除并可记录到
    ``removed_out``。受体必须已转为 PDB。
    """
    if pdb.suffix.lower() != ".pdb":
        raise SystemExit(f"expected a PDB receptor, got: {pdb.name}")

    lines = pdb.read_text(encoding="utf-8", errors="ignore").splitlines()
    polymer_heter: set = set()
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
    removed_seen: set = set()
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


def _convert_cif_receptor(cif: Path, target: Path) -> Path:
    error = f"cannot convert CIF receptor '{cif.name}' to PDB"
    target.unlink(missing_ok=True)
    try:
        subprocess.run(
            ["obabel", "-immcif", str(cif), "-opdb", "-O", str(target)],
            check=True,
            capture_output=True,
            text=True,
            timeout=RECEPTOR_PREP_TIMEOUT_SEC,
        )
    except subprocess.TimeoutExpired:
        raise SystemExit(f"{error}: Open Babel timed out after {RECEPTOR_PREP_TIMEOUT_SEC}s") from None
    except FileNotFoundError:
        raise SystemExit(f"{error}: Open Babel (obabel) is not installed") from None
    except subprocess.CalledProcessError as exc:
        detail = (exc.stderr or "").strip()[-500:]
        raise SystemExit(f"{error}: Open Babel exited with {exc.returncode}: {detail}") from None
    try:
        with target.open(encoding="utf-8", errors="replace") as handle:
            if any(line.startswith(("ATOM  ", "HETATM")) for line in handle):
                return target
    except OSError as exc:
        raise SystemExit(f"{error}: cannot read Open Babel output ({exc.strerror})") from None
    raise SystemExit(f"{error}: Open Babel produced no PDB atom records")


def prepare_receptor(pdb: Path, work: Path) -> Tuple[Path, List[str]]:
    """将 CIF 转成 PDB（如有），清理异源原子并生成 PDBQT 受体。"""
    if pdb.suffix.lower() == ".cif":
        pdb = _convert_cif_receptor(pdb, work / "receptor_converted.pdb")
    stripped: List[str] = []
    receptor_input = strip_receptor_heterogens(
        pdb, work / "receptor_input.pdb", removed_out=stripped
    )
    try:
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
            timeout=RECEPTOR_PREP_TIMEOUT_SEC,
        )
    except subprocess.TimeoutExpired:
        raise SystemExit(
            f"mk_prepare_receptor.py timed out after {RECEPTOR_PREP_TIMEOUT_SEC}s"
        ) from None
    pdbqt = work / "receptor.pdbqt"
    if not pdbqt.is_file():
        raise SystemExit("receptor.pdbqt not produced by mk_prepare_receptor.py")
    return pdbqt, stripped


# ---------------------------------------------------------------- 盒子定位


@dataclass(frozen=True)
class BoxPlan:
    """Resolved docking box strategy.

    ``source`` is one of ``explicit`` / ``template_ligand`` / ``pocket``.
    Exactly one of ``center`` and ``autobox_ligand`` is populated.
    """

    source: str
    center: Optional[Tuple[float, float, float]] = None
    size: Tuple[float, float, float] = (22.0, 22.0, 22.0)
    autobox_ligand: Optional[Path] = None
    autobox_add: float = 4.0


def _finite_float(value: Any) -> Optional[float]:
    """把参数值转成有限浮点数；空串 / None / NaN / inf 一律视为「没提供」。"""
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def centroid_of_points(points: List[Tuple[float, float, float]]) -> Optional[List[float]]:
    if not points:
        return None
    return [
        sum(point[0] for point in points) / len(points),
        sum(point[1] for point in points) / len(points),
        sum(point[2] for point in points) / len(points),
    ]


def centroid_of_mol(mol) -> List[float]:
    conf = mol.GetConformer()
    xs = [conf.GetAtomPosition(i).x for i in range(mol.GetNumAtoms())]
    ys = [conf.GetAtomPosition(i).y for i in range(mol.GetNumAtoms())]
    zs = [conf.GetAtomPosition(i).z for i in range(mol.GetNumAtoms())]
    return [sum(xs) / len(xs), sum(ys) / len(ys), sum(zs) / len(zs)]


def structure_center(path: Path) -> Optional[List[float]]:
    """Geometry centre of a PDB / MOL2 / SDF pocket definition."""
    suffix = path.suffix.lower()
    if suffix == ".pdb":
        points: List[Tuple[float, float, float]] = []
        try:
            for line in path.read_text(encoding="utf-8", errors="ignore").splitlines():
                if line.startswith(("ATOM  ", "HETATM")):
                    points.append(
                        (float(line[30:38]), float(line[38:46]), float(line[46:54]))
                    )
        except (ValueError, OSError):
            return None
        return centroid_of_points(points)
    if suffix in {".sdf", ".mol"}:
        from rdkit import Chem

        supplier = Chem.SDMolSupplier(str(path), removeHs=False)
        for mol in supplier:
            if mol is not None and mol.GetNumConformers() > 0:
                return centroid_of_mol(mol)
        return None
    if suffix == ".mol2":
        points = []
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
        return centroid_of_points(points)
    return None


def _receptor_bounds(
    pdb: Optional[Path],
) -> Optional[Tuple[Tuple[float, float, float], Tuple[float, float, float]]]:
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


def resolve_box_plan(
    run_params: dict,
    *,
    pocket_file: Optional[Path] = None,
    template_ligand: Optional[Path] = None,
    receptor_pdb: Optional[Path] = None,
    box_size: float = 22.0,
    autobox_add: float = 4.0,
    mode: str = "dock",
) -> Optional[BoxPlan]:
    """确定对接盒策略；原位优化/打分允许没有盒子。

    优先级（与需求规格一致）：
    1. 显式 ``center_x/y/z``（三轴均为有限数）；
    2. ``template_ligand`` -> GNINA 原生 ``--autobox_ligand``；
    3. ``binding_pocket`` 的几何中心；
    4. 没有提供任何来源时，原位模式返回 None；对接模式禁止盲对接。
    """
    center_values = [run_params.get(f"center_{axis}") for axis in "xyz"]
    explicit = [_finite_float(value) for value in center_values]
    size = (float(box_size), float(box_size), float(box_size))

    if all(value is not None for value in explicit):
        center = (float(explicit[0]), float(explicit[1]), float(explicit[2]))
        _validate_center_in_receptor(center, receptor_pdb, box_size)
        return BoxPlan(
            source="explicit",
            center=center,
            size=size,
            autobox_add=float(autobox_add),
        )

    if template_ligand is not None:
        path = Path(template_ligand)
        if not path.is_file():
            raise SystemExit(f"template ligand not found: {path}")
        return BoxPlan(
            source="template_ligand",
            size=size,
            autobox_ligand=path,
            autobox_add=float(autobox_add),
        )

    if pocket_file is not None:
        coordinates = structure_center(pocket_file)
        if coordinates is None:
            raise SystemExit(
                f"binding pocket file has no usable coordinates: {pocket_file}"
            )
        center = (float(coordinates[0]), float(coordinates[1]), float(coordinates[2]))
        _validate_center_in_receptor(center, receptor_pdb, box_size)
        return BoxPlan(
            source="pocket",
            center=center,
            size=size,
            autobox_add=float(autobox_add),
        )

    if mode in POSE_MODES and all(value is None or value == "" for value in center_values):
        return None

    raise SystemExit(
        "docking box is undefined: provide center_x/center_y/center_z, "
        "a template ligand, or a binding pocket file with coordinates"
    )


def _validate_center_in_receptor(
    center: Tuple[float, float, float],
    receptor_pdb: Optional[Path],
    box_size: float,
) -> None:
    bounds = _receptor_bounds(receptor_pdb)
    if bounds is None:
        return
    mins, maxs = bounds
    margin = max(float(box_size), 30.0)
    for axis, coordinate in enumerate(center):
        if coordinate < mins[axis] - margin or coordinate > maxs[axis] + margin:
            raise SystemExit(
                f"docking center {list(center)} lies outside receptor bounds "
                f"[{mins[axis]:.1f}, {maxs[axis]:.1f}] +/- {margin:.1f}"
            )


def box_arguments(plan: BoxPlan) -> List[str]:
    arguments: List[str] = []
    if plan.center is not None:
        for axis, value in zip(("x", "y", "z"), plan.center):
            arguments += [f"--center_{axis}", f"{value:.3f}"]
        for axis, value in zip(("x", "y", "z"), plan.size):
            arguments += [f"--size_{axis}", f"{value:.3f}"]
    if plan.autobox_ligand is not None:
        arguments += [
            "--autobox_ligand",
            str(plan.autobox_ligand),
            "--autobox_add",
            f"{plan.autobox_add:.3f}",
        ]
    return arguments


# ---------------------------------------------------------------- 命令组装


def gnina_binary() -> str:
    return os.environ.get("GNINA_BIN", "gnina")


def build_gnina_command(
    *,
    receptor: Path,
    ligand: Path,
    output: Path,
    mode: str,
    box: Optional[BoxPlan],
    cnn_scoring: str = "rescore",
    exhaustiveness: int = 8,
    n_poses: int = 9,
    seed: int = 42,
    no_gpu: bool = False,
    cpu_count: Optional[int] = None,
) -> List[str]:
    """Build the GNINA argv for one ligand.

    Mode semantics:
      * ``dock``          -> global search;
      * ``template_dock`` -> ``--minimize`` from the constrained initial conformer;
      * ``minimize``      -> ``--minimize`` on the supplied pose;
      * ``score_only``    -> ``--score_only`` on the supplied pose.
    """
    mode = str(mode).lower()
    cnn_scoring = str(cnn_scoring).lower()
    if mode not in MODES:
        raise SystemExit(f"unsupported GNINA mode: {mode} (expected one of {', '.join(MODES)})")
    if cnn_scoring not in CNN_SCORING_MODES:
        raise SystemExit(
            f"unsupported cnn_scoring: {cnn_scoring} "
            f"(expected one of {', '.join(CNN_SCORING_MODES)})"
        )

    command = [
        gnina_binary(),
        "--receptor",
        str(receptor),
        "--ligand",
        str(ligand),
        "--out",
        str(output),
    ]
    if box is None:
        if mode not in POSE_MODES:
            raise SystemExit(f"docking box is undefined for {mode}")
    else:
        command += box_arguments(box)
    command += [
        "--exhaustiveness",
        str(int(exhaustiveness)),
        "--num_modes",
        str(int(n_poses)),
        "--seed",
        str(int(seed)),
        "--cnn_scoring",
        cnn_scoring,
    ]
    if cpu_count is not None:
        command += ["--cpu", str(max(1, int(cpu_count)))]
    if mode in {"minimize", "template_dock"}:
        command.append("--minimize")
    elif mode == "score_only":
        command.append("--score_only")
    if no_gpu:
        command.append("--no_gpu")
    return command


def detect_nvidia_gpu() -> bool:
    """Return True only when an NVIDIA device is actually visible."""
    executable = shutil.which("nvidia-smi")
    if executable is None:
        return False
    try:
        completed = subprocess.run(
            [executable, "-L"], capture_output=True, text=True, timeout=10
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return completed.returncode == 0 and "GPU" in completed.stdout


def resolve_no_gpu(device: str = "auto", *, gpu_available: Optional[bool] = None) -> bool:
    """Translate ``device`` into the ``--no_gpu`` switch.

    ``cpu`` always disables GPU. ``gpu``, ``cuda`` and ``cuda:*`` require it.
    ``auto`` falls back to CPU when no NVIDIA device is visible.
    """
    normalized = str(device or "auto").strip().lower()
    if normalized == "cpu":
        return True
    if normalized in {"gpu", "cuda"} or normalized.startswith("cuda:"):
        return False
    if normalized != "auto":
        raise SystemExit(f"unsupported device: {device} (expected auto, gpu, cuda or cpu)")
    available = detect_nvidia_gpu() if gpu_available is None else bool(gpu_available)
    return not available


# ---------------------------------------------------------------- 结果解析


def _float_property(mol, aliases: Tuple[str, ...]) -> Optional[float]:
    available = {name.lower(): name for name in mol.GetPropNames()}
    for alias in aliases:
        raw_name = available.get(alias.lower())
        if raw_name is None:
            continue
        try:
            return float(mol.GetProp(raw_name).strip())
        except (TypeError, ValueError):
            continue
    return None


def parse_pose_record(mol) -> Dict[str, Optional[float]]:
    """Extract GNINA scores from one SDF record (``minimizedAffinity`` / CNN)."""
    return {
        "minimized_affinity": _float_property(mol, SCORE_ALIASES["minimized_affinity"]),
        "cnn_score": _float_property(mol, SCORE_ALIASES["cnn_score"]),
        "cnn_affinity": _float_property(mol, SCORE_ALIASES["cnn_affinity"]),
    }


def parse_gnina_sdf(path: Path) -> List[Dict[str, Any]]:
    """Read GNINA pose SDF records; each item carries the molecule and its scores."""
    from rdkit import Chem

    records: List[Dict[str, Any]] = []
    supplier = Chem.SDMolSupplier(str(path), removeHs=False, sanitize=False)
    for index, mol in enumerate(supplier, start=1):
        if mol is None:
            continue
        record: Dict[str, Any] = {"index": index, "mol": mol}
        record.update(parse_pose_record(mol))
        records.append(record)
    return records


_STDOUT_KV_RE = re.compile(
    r"^\s*([A-Za-z _]*?(?:affinity|score))\s*[:=]\s*"
    r"([-+]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][-+]?\d+)?)(?=\s|$)",
    re.IGNORECASE,
)


def _normalize_score_key(raw: str) -> Optional[str]:
    """Map ``minimizedAffinity`` / ``CNN score`` / ``cnn_affinity`` to canonical keys."""
    compact = re.sub(r"[^a-z]", "", raw.lower())
    if compact in {"minimizedaffinity", "affinity"}:
        return "minimized_affinity"
    if compact in {"cnnscore"}:
        return "cnn_score"
    if compact in {"cnnaffinity"}:
        return "cnn_affinity"
    return None


def parse_gnina_stdout(text: str) -> List[Dict[str, float]]:
    """Parse GNINA's score table / key-value log lines as a fallback source.

    The SDF properties are authoritative; this is only used when GNINA emits
    scores without writing the corresponding SDF tags. Table rows are recognised
    by a leading integer pose index followed by numeric columns::

        mode  affinity  intramol  CNNscore  CNNaffinity
        1     -7.42     0.00      0.8123    6.913

    Columns after the pose index are positional, so a shortened 3-column row
    (affinity + both CNN values) is also accepted.
    """
    rows: List[Dict[str, float]] = []
    key_values: Dict[str, float] = {}
    for line in text.splitlines():
        match = _STDOUT_KV_RE.match(line)
        if match:
            key = _normalize_score_key(match.group(1))
            if key is not None:
                key_values[key] = float(match.group(2))
            continue
        parts = line.split()
        if len(parts) < 3 or not parts[0].isdigit():
            continue
        try:
            values = [float(part) for part in parts[1:]]
        except ValueError:
            continue
        if len(values) < 2:
            continue
        row: Dict[str, float] = {
            "mode": float(parts[0]),
            "minimized_affinity": values[0],
        }
        if len(values) == 3:
            row["cnn_score"] = values[1]
            row["cnn_affinity"] = values[2]
        elif len(values) >= 4:
            # mode, affinity, intramolecular energy, CNNscore, CNNaffinity
            row["cnn_score"] = values[2]
            row["cnn_affinity"] = values[3]
        rows.append(row)
    if not rows and key_values:
        rows.append(key_values)
    return rows


def _apply_stdout_fallback(records: List[Dict[str, Any]], rows: List[Dict[str, float]]) -> None:
    if not rows:
        return
    fallback = rows[0]
    for record in records:
        if all(record.get(key) is None for key in ("minimized_affinity", "cnn_score", "cnn_affinity")):
            for key in ("minimized_affinity", "cnn_score", "cnn_affinity"):
                if key in fallback:
                    record[key] = float(fallback[key])


# ---------------------------------------------------------------- 配体与模板


def smiles_of(mol) -> str:
    from rdkit import Chem

    try:
        return Chem.MolToSmiles(Chem.RemoveHs(mol), canonical=True)
    except Exception:
        return ""


def read_smiles_rows(path: Path) -> List[Tuple[str, str]]:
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
    """MMFF94 力场优化，缺参数时回退 UFF（与 vina_platform.py 一致）。"""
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


def add_hydrogens(mol):
    from rdkit import Chem

    return Chem.AddHs(mol, addCoords=True)


def ensure_3d(mol, seed: int):
    from rdkit.Chem import AllChem

    mol = add_hydrogens(mol)
    if mol.GetNumConformers() == 0:
        params = AllChem.ETKDGv3()
        params.randomSeed = int(seed)
        if AllChem.EmbedMolecule(mol, params) != 0:
            return None
    optimize_geometry(mol)
    return mol


def prepare_pose_molecule(mol, seed: int):
    """For ``score_only`` / ``minimize``: keep the input pose, embed only if 2D.

    ``AddHs(addCoords=True)`` adds hydrogen coordinates without moving the heavy
    atoms, so rescoring stays in place. A conformer is generated only when the
    input genuinely has no 3D coordinates.
    """
    mol = add_hydrogens(mol)
    if mol.GetNumConformers() == 0:
        return ensure_3d(mol, seed)
    return mol


def _pick_ligand_path(
    files: dict, input_dir: Path, keywords: Tuple[str, ...], suffix: str
) -> Optional[Path]:
    """Select the ligand input while never mistaking the template for a ligand.

    ``template_ligand`` / ``ref_ligand`` are inputs in their own right; picking
    them as the molecule set would dock the template against itself.
    """
    for key, value in files.items():
        lowered = key.lower()
        if "template" in lowered or "reference" in lowered or lowered.startswith("ref_"):
            continue
        if not any(word in lowered for word in keywords):
            continue
        try:
            candidate = resolve_input(input_dir, value)
        except SystemExit:
            continue
        if candidate.suffix.lower() == suffix:
            return candidate
    return None


def load_ligands(
    files: dict, input_dir: Path, seed: int, mode: str
) -> List[Tuple[str, Any]]:
    from rdkit import Chem

    sdf = _pick_ligand_path(files, input_dir, ("ligand", "sdf", "molecule"), ".sdf")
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

    table = _pick_ligand_path(files, input_dir, ("smiles", "csv", "molecule"), ".csv")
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


def load_template_molecule(path: Path):
    from rdkit import Chem

    if path.suffix.lower() not in {".sdf", ".mol"}:
        raise SystemExit(f"template ligand must be SDF/MOL, got: {path.name}")
    supplier = (
        (Chem.MolFromMolFile(str(path), removeHs=False),) if path.suffix.lower() == ".mol"
        else Chem.SDMolSupplier(str(path), removeHs=False)
    )
    fallback = None  # Preserve older template inputs when 3D filtering is off.
    for mol in supplier:
        if mol is not None and mol.GetNumConformers() > 0:
            if mol.GetConformer().Is3D():
                return mol
            if fallback is None:
                fallback = mol
    if fallback is not None:
        return fallback
    raise SystemExit(f"template ligand has no 3D conformer: {path.name}")


def mcs_smarts(template_mol, ligand_mol, timeout: int = 10) -> Optional[str]:
    from rdkit.Chem import rdFMCS

    parameters = rdFMCS.MCSParameters()
    parameters.Timeout = int(timeout)
    parameters.AtomCompareParameters.RingMatchesRingOnly = True
    parameters.CompleteRingsOnly = True
    result = rdFMCS.FindMCS([template_mol, ligand_mol], parameters)
    return result.smartsString or None


def core_rmsd(pose_mol, template_mol, core_smarts: str) -> Optional[float]:
    """RMSD between matched core atoms of a pose and the template (in place)."""
    from rdkit import Chem

    pattern = Chem.MolFromSmarts(core_smarts)
    if pattern is None:
        return None
    pose_match = pose_mol.GetSubstructMatch(pattern)
    template_match = template_mol.GetSubstructMatch(pattern)
    if not pose_match or not template_match or len(pose_match) != len(template_match):
        return None
    if pose_mol.GetNumConformers() == 0 or template_mol.GetNumConformers() == 0:
        return None
    pose_conf = pose_mol.GetConformer()
    template_conf = template_mol.GetConformer()
    squared = 0.0
    for pose_index, template_index in zip(pose_match, template_match):
        pose_position = pose_conf.GetAtomPosition(pose_index)
        template_position = template_conf.GetAtomPosition(template_index)
        squared += (
            (pose_position.x - template_position.x) ** 2
            + (pose_position.y - template_position.y) ** 2
            + (pose_position.z - template_position.z) ** 2
        )
    return math.sqrt(squared / len(pose_match))


def _shared_template_module() -> Optional[Any]:
    """Lazily load the optional shared template-docking helper.

    The shared module is owned by the template-docking core task and is not
    required for a plain ``dock`` run. When present, it may expose
    ``generate_template_conformers(template_mol, ligand_mol, *, core_smarts,
    template_mode, num_confs, seed)`` returning a list of RDKit molecules
    aligned to the template. Its absence falls back to the local RDKit path.
    """
    candidates: List[Path] = []
    configured = os.environ.get("TEMPLATE_DOCKING_MODULE")
    if configured:
        candidates.append(Path(configured))
    shared_dir = os.environ.get("PLATFORM_SHARED_DIR")
    if shared_dir:
        candidates.append(Path(shared_dir) / "template_docking.py")
    candidates += [
        Path("/opt/aidd/shared/template_docking.py"),
        Path(__file__).resolve().parents[2] / "shared" / "template_docking.py",
    ]
    for path in candidates:
        if not path.is_file():
            continue
        try:
            spec = importlib.util.spec_from_file_location("aidd_template_docking", path)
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
        except Exception:  # noqa: BLE001 - 可选依赖损坏时应退回本地实现
            continue
    return None


def _single_conformer_copy(mol, conf_id: int):
    from rdkit import Chem

    single = Chem.Mol(mol)
    conformer = Chem.Conformer(mol.GetConformer(conf_id))
    single.RemoveAllConformers()
    single.AddConformer(conformer, assignId=True)
    return single


def _match_core(ligand_mol, template_mol, core_smarts: str):
    from rdkit import Chem

    pattern = Chem.MolFromSmarts(core_smarts)
    if pattern is None:
        return None, None
    ligand_match = ligand_mol.GetSubstructMatch(pattern)
    template_match = template_mol.GetSubstructMatch(pattern)
    if not ligand_match or len(ligand_match) != len(template_match):
        return None, None
    return ligand_match, template_match


def generate_constrained_conformers(
    template_mol,
    ligand_mol,
    *,
    core_smarts: str,
    template_mode: str,
    num_confs: int,
    seed: int,
) -> Tuple[List[Any], Optional[str]]:
    """Generate restricted initial conformers for template docking.

    Tries the optional shared helper first (``template_docking.py``), then falls
    back to RDKit ETKDG with the template core supplied as a ``coordMap`` and a
    rigid-body alignment onto the template. Returns ``(conformers, core_smarts)``.
    """
    shared = _shared_template_module()
    generator = None
    if shared is not None:
        generator = getattr(shared, "generate_template_conformers", None) or getattr(
            shared, "generate_constrained_conformers", None
        )
    if generator is not None:
        normalized_core = core_smarts or None
        produced = generator(
            template_mol,
            ligand_mol,
            mode=template_mode,
            core_smarts=normalized_core,
            num_confs=int(num_confs),
            seed=int(seed),
        )
        conformers = (
            list(produced.conformers)
            if hasattr(produced, "conformers")
            else list(produced or [])
        )
        if conformers:
            resolved_core = normalized_core
            if resolved_core is None and template_mode == "mcs":
                resolved_core = mcs_smarts(template_mol, ligand_mol)
            return conformers, resolved_core

    from rdkit.Chem import AllChem

    ligand = add_hydrogens(ligand_mol)
    resolved_core = core_smarts or None
    if resolved_core is None and template_mode == "mcs":
        resolved_core = mcs_smarts(template_mol, ligand)
        if resolved_core is None:
            raise RuntimeError("could not derive a common core (MCS) between template and ligand")

    ligand_match = None
    template_match = None
    coord_map: Dict[int, Any] = {}
    if resolved_core is not None:
        ligand_match, template_match = _match_core(ligand, template_mol, resolved_core)
        if ligand_match is None:
            if template_mode == "mcs":
                raise RuntimeError("ligand does not contain the template core substructure")
            resolved_core = None
        else:
            template_conf = template_mol.GetConformer()
            for ligand_index, template_index in zip(ligand_match, template_match):
                coord_map[int(ligand_index)] = template_conf.GetAtomPosition(template_index)

    parameters = AllChem.ETKDGv3()
    parameters.randomSeed = int(seed)
    parameters.useRandomCoords = len(coord_map) < 3
    try:
        conf_ids = list(
            AllChem.EmbedMultipleConfs(
                ligand,
                numConfs=max(1, int(num_confs)),
                params=parameters,
                coordMap=coord_map or None,
            )
        )
    except Exception:
        conf_ids = []
    if not conf_ids:
        conf_ids = list(
            AllChem.EmbedMultipleConfs(
                ligand, numConfs=max(1, int(num_confs)), params=parameters
            )
        )
    if not conf_ids:
        raise RuntimeError("RDKit failed to generate constrained conformers")

    conformers = []
    for conf_id in conf_ids:
        single = _single_conformer_copy(ligand, conf_id)
        optimize_geometry(single)
        if ligand_match is not None:
            atom_map = list(zip(ligand_match, template_match))
            try:
                AllChem.AlignMol(single, template_mol, atomMap=atom_map)
            except Exception:
                pass
        conformers.append(single)
    return conformers, resolved_core


def write_sdf(molecules: List[Any], path: Path) -> None:
    from rdkit import Chem

    writer = Chem.SDWriter(str(path))
    try:
        for mol in molecules:
            if mol is not None:
                writer.write(mol)
    finally:
        writer.close()


# ---------------------------------------------------------------- 运行


def run_gnina(command: List[str], log_path: Path) -> str:
    configured = os.environ.get("GNINA_CMD_TIMEOUT_SEC", str(DEFAULT_GNINA_CMD_TIMEOUT_SEC))
    try:
        timeout = int(configured)
        if timeout <= 0:
            raise ValueError
    except ValueError:
        raise RuntimeError("GNINA_CMD_TIMEOUT_SEC must be a positive integer") from None

    log_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        completed = subprocess.run(command, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired as exc:
        message = f"gnina timed out after {timeout}s"
        # TimeoutExpired can carry bytes even when subprocess.run uses text=True.
        output = [part.decode(errors="replace") if isinstance(part, bytes) else part or ""
                  for part in (exc.stdout, exc.stderr)]
        log_path.write_text("\n".join([*output, message]) + "\n", encoding="utf-8")
        raise RuntimeError(message) from None
    log_text = (completed.stdout or "") + "\n" + (completed.stderr or "")
    log_path.write_text(log_text, encoding="utf-8")
    if completed.returncode != 0:
        tail = " | ".join(log_text.strip().splitlines()[-5:])[:500]
        raise RuntimeError(f"gnina exited with {completed.returncode}: {tail}")
    return log_text


OUTPUT_POSE_MODES = ("best", "all")


def _ranked_records(
    records: List[Dict[str, Any]],
    *,
    template_mol=None,
    core_smarts: Optional[str] = None,
    max_core_rmsd: float = 2.0,
) -> List[Dict[str, Any]]:
    passing: List[Dict[str, Any]] = []
    for record in records:
        if record.get("mol") is None:
            continue
        rmsd = None
        if core_smarts is not None and template_mol is not None:
            rmsd = core_rmsd(record["mol"], template_mol, core_smarts)
            record["core_rmsd"] = rmsd
            if rmsd is None or rmsd > max_core_rmsd:
                continue
        passing.append(record)
    passing.sort(
        key=lambda item: (
            item.get("minimized_affinity")
            if item.get("minimized_affinity") is not None
            else math.inf
        ),
    )
    return passing


def _format_score(value: Optional[float]) -> str:
    return f"{value:.3f}" if value is not None else ""


def _flag(value: bool) -> str:
    return "true" if value else "false"


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--task-id", default="unknown")
    parser.add_argument("--input-dir", required=True)
    parser.add_argument("--output-dir", required=True)
    parser.add_argument("--params-json", required=True)
    parser.add_argument("--work-dir", default="")
    parser.add_argument("--device", default="")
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
    mode = str(param("mode", "dock")).strip().lower()
    if mode not in MODES:
        raise SystemExit(f"unsupported mode: {mode} (expected one of {', '.join(MODES)})")
    cnn_scoring = str(param("cnn_scoring", "rescore")).strip().lower()
    if cnn_scoring not in CNN_SCORING_MODES:
        raise SystemExit(
            f"unsupported cnn_scoring: {cnn_scoring} "
            f"(expected one of {', '.join(CNN_SCORING_MODES)})"
        )
    output_poses = str(param("output_poses", "best")).strip().lower()
    if output_poses not in OUTPUT_POSE_MODES:
        raise SystemExit(
            f"unsupported output_poses: {output_poses} "
            f"(expected one of {', '.join(OUTPUT_POSE_MODES)})"
        )
    template_mode = str(param("template_mode", "mcs")).strip().lower()
    if template_mode not in TEMPLATE_MODES:
        raise SystemExit(
            f"unsupported template_mode: {template_mode} (expected one of {', '.join(TEMPLATE_MODES)})"
        )
    box_size = float(param("box_size", 22.0))
    autobox_add = float(param("autobox_add", 4.0))
    exhaustiveness = int(param("exhaustiveness", 8))
    n_poses = max(1, int(param("n_poses", 9)))
    seed = int(param("seed", 42))
    template_num_confs = max(1, int(param("template_num_confs", 10)))
    max_core_rmsd = float(param("max_core_rmsd", 2.0))
    core_smarts = str(param("core_smarts", "")).strip()
    user_device = str(param("device", "auto")).strip().lower()
    device = user_device if user_device in {"cpu", "gpu"} else (args.device or "auto")
    no_gpu = resolve_no_gpu(device)

    protein = pick_input(files, input_dir, ("protein", "receptor", "pdb"), (".pdb", ".cif"))
    if protein is None:
        raise SystemExit("no protein input found")
    pocket_file = pick_input(
        files, input_dir, ("pocket",), (".pdb", ".mol2", ".sdf"),
        allow_fallback=False, discover=mode not in POSE_MODES,
    )
    template_keywords = ("template_ligand", "template", "reference_ligand", "ref_ligand")
    template_suffixes = (".sdf", ".mol")
    try:
        template_ligand = pick_input(files, input_dir, template_keywords, template_suffixes, discover=False)
        if template_ligand is None:
            bindings = params.get("input_bindings") or {}
            value = run_params.get("template_ligand") or bindings.get("template_ligand")
            if value:
                template_ligand = resolve_input(input_dir, str(value))
        if template_ligand is None and (mode == "template_dock" or pharmacophore_filter):
            template_ligand = pick_input({}, input_dir, template_keywords, template_suffixes, allow_fallback=False)
        template_mol = load_template_molecule(template_ligand) if template_ligand else None
    except (SystemExit, OSError, ValueError) as exc:
        if pharmacophore_filter:
            raise SystemExit(f"{REFERENCE_REQUIRED}: {exc}") from exc
        raise

    has_3d_reference = template_mol is not None and template_mol.GetConformer().Is3D()
    if pharmacophore_filter and not has_3d_reference:
        raise SystemExit(REFERENCE_REQUIRED)
    if mode == "template_dock" and template_ligand is None:
        raise SystemExit("template_dock requires a template_ligand input")
    if mode == "template_dock" and not has_3d_reference:
        raise SystemExit(f"template ligand has no 3D conformer: {template_ligand.name}")
    ref_features = extract_3d_pharmacophore_features(template_mol) if has_3d_reference else None
    if pharmacophore_filter and not ref_features:
        raise SystemExit(REFERENCE_NO_FEATURES)

    # 在准备受体 / 读配体之前先确定盒子：缺盒子属于输入错误，立刻失败。
    box = resolve_box_plan(
        run_params,
        pocket_file=pocket_file,
        template_ligand=template_ligand,
        receptor_pdb=protein,
        box_size=box_size,
        autobox_add=autobox_add,
        mode=mode,
    )
    if pharmacophore_filter and box is not None and box.center is not None:
        validate_reference_in_docking_box(template_mol, box.center, box_size)

    receptor_pdbqt, stripped_heterogens = prepare_receptor(protein, work)
    ligands = load_ligands(files, input_dir, seed, mode)
    cpu_count = max(1, os.cpu_count() or 1) if no_gpu else None

    rows: List[Dict[str, Any]] = []
    kept_poses: List[Tuple[int, Any, int, int]] = []  # (row_idx_in_rows, pose_mol, ligand_index, pose_index)
    ligand_id_counts: Dict[str, int] = {}
    for _mol_id, _mol in ligands:
        ligand_id_counts[str(_mol_id)] = ligand_id_counts.get(str(_mol_id), 0) + 1

    for index, (molecule_id, molecule) in enumerate(ligands, start=1):
        ligand_uid = str(index)
        row: Dict[str, Any] = {
            "molecule_id": molecule_id,
            "ligand_uid": ligand_uid,
            "pose_id": "",
            "pose_index": "",
            "smiles": smiles_of(molecule),
            "mode": mode,
            "minimized_affinity": "",
            "cnn_score": "",
            "cnn_affinity": "",
            "core_rmsd": "",
            "num_poses": "",
            "stage_docked": "false",
            "stage_core_rmsd": "",
            "rank": "",
            "passes": "false",
            "error": "",
        }
        try:
            if mode == "template_dock":
                conformers, resolved_core = generate_constrained_conformers(
                    template_mol,
                    molecule,
                    core_smarts=core_smarts,
                    template_mode=template_mode,
                    num_confs=template_num_confs,
                    seed=seed,
                )
                ligand_file = work / f"ligand_{index}.sdf"
                write_sdf(conformers, ligand_file)
                filter_core = resolved_core
            elif mode in POSE_MODES:
                prepared = prepare_pose_molecule(molecule, seed)
                if prepared is None:
                    raise RuntimeError("RDKit failed to generate 3D coordinates")
                ligand_file = work / f"ligand_{index}.sdf"
                write_sdf([prepared], ligand_file)
                filter_core = None
            else:
                prepared = ensure_3d(molecule, seed)
                if prepared is None:
                    raise RuntimeError("RDKit failed to generate 3D coordinates")
                ligand_file = work / f"ligand_{index}.sdf"
                write_sdf([prepared], ligand_file)
                filter_core = None

            pose_file = work / f"poses_{index}.sdf"
            command = build_gnina_command(
                receptor=receptor_pdbqt,
                ligand=ligand_file,
                output=pose_file,
                mode=mode,
                box=box,
                cnn_scoring=cnn_scoring,
                exhaustiveness=exhaustiveness,
                n_poses=n_poses,
                seed=seed,
                no_gpu=no_gpu,
                cpu_count=cpu_count,
            )
            log_text = run_gnina(command, work / f"gnina_{index}.log")
            records = parse_gnina_sdf(pose_file) if pose_file.is_file() else []
            stdout_scores = parse_gnina_stdout(log_text)
            if mode == "score_only" and not records and stdout_scores:
                # Score-only can report scores without exporting the unmodified pose.
                records = [{"mol": prepared}]
            _apply_stdout_fallback(records, stdout_scores)

            if ref_features is not None:
                from rdkit import Chem

                for record in records:
                    # The GNINA SDF reader is permissive, but feature SMARTS need sanitized atoms.
                    feature_mol = None
                    if record.get("mol") is not None:
                        feature_mol = Chem.Mol(record["mol"])
                        if Chem.SanitizeMol(feature_mol, catchErrors=True) != Chem.SanitizeFlags.SANITIZE_NONE:
                            feature_mol = None
                    record["pharmacophore"] = pose_pharmacophore_columns(
                        feature_mol, ref_features, pharmacophore_filter,
                        pharmacophore_tolerance, min_match_ratio,
                    )
            ranked = _ranked_records(
                records,
                template_mol=template_mol if mode == "template_dock" else None,
                core_smarts=filter_core if mode == "template_dock" else None,
                max_core_rmsd=max_core_rmsd,
            )
            row["num_poses"] = len(records)
            row["stage_docked"] = _flag(bool(ranked))
            if mode == "template_dock" and filter_core is not None:
                row["stage_core_rmsd"] = _flag(bool(ranked))
            if not ranked:
                row["error"] = "no_pose_after_filtering"
                rows.append(row)
                continue

            pose_limit = n_poses if output_poses == "all" else 1
            kept_for_ligand = 0
            ligand_pose_rows: List[Dict[str, Any]] = []
            ligand_kept_poses: List[Tuple[int, Any, int, int]] = []
            for pose_idx, candidate in enumerate(ranked, start=1):
                pose_row = dict(row)
                pose_row["pose_index"] = pose_idx
                pose_row["minimized_affinity"] = _format_score(candidate.get("minimized_affinity"))
                pose_row["cnn_score"] = _format_score(candidate.get("cnn_score"))
                pose_row["cnn_affinity"] = _format_score(candidate.get("cnn_affinity"))
                if candidate.get("core_rmsd") is not None:
                    pose_row["core_rmsd"] = f"{candidate['core_rmsd']:.3f}"
                pose_row.update(candidate.get("pharmacophore", {}))
                if pose_row.get("stage_pharmacophore_3d") == "false":
                    pose_row["error"] = "pharmacophore_3d_below_threshold"
                    ligand_pose_rows.append(pose_row)
                    continue
                if kept_for_ligand >= pose_limit:
                    continue
                pose_mol = candidate["mol"]
                pose_mol.SetProp("_Name", molecule_id)
                pose_mol.SetProp("molecule_id", molecule_id)
                pose_mol.SetProp("ligand_uid", ligand_uid)
                pose_mol.SetProp("pose_index", str(pose_idx))
                pose_mol.SetProp("mode", mode)
                if candidate.get("minimized_affinity") is not None:
                    pose_mol.SetProp("minimizedAffinity", f"{candidate['minimized_affinity']:.3f}")
                if candidate.get("cnn_score") is not None:
                    pose_mol.SetProp("CNNscore", f"{candidate['cnn_score']:.3f}")
                if candidate.get("cnn_affinity") is not None:
                    pose_mol.SetProp("CNNaffinity", f"{candidate['cnn_affinity']:.3f}")
                if candidate.get("core_rmsd") is not None:
                    pose_mol.SetProp("core_rmsd", f"{candidate['core_rmsd']:.3f}")
                for field in ("pharmacophore_score", "pharmacophore_matched"):
                    if pose_row.get(field):
                        pose_mol.SetProp(field, pose_row[field])
                pose_row["passes"] = "true"
                row_pos = len(rows) + len(ligand_pose_rows)
                ligand_pose_rows.append(pose_row)
                ligand_kept_poses.append((row_pos, pose_mol, index, pose_idx))
                kept_for_ligand += 1
        except Exception as exc:  # keep the batch alive; expose the failure per ligand
            row["error"] = str(exc)[:500]
            rows.append(row)
        else:
            rows.extend(ligand_pose_rows)
            kept_poses.extend(ligand_kept_poses)

    # Assign a unique pose_id per kept pose so 3D viewers can resolve duplicate molecule_ids and multi-pose runs.
    kept_id_counts: Dict[str, int] = {}
    for row_pos, _pose_mol, _lig_idx, _pose_idx in kept_poses:
        mol_id = str(rows[row_pos]["molecule_id"])
        kept_id_counts[mol_id] = kept_id_counts.get(mol_id, 0) + 1
    used_pose_ids: set[str] = set()
    for row_pos, pose_mol, lig_idx, pose_idx in kept_poses:
        row = rows[row_pos]
        mol_id = str(row["molecule_id"])
        if kept_id_counts.get(mol_id, 0) == 1:
            pose_id = mol_id
        elif output_poses == "all" and ligand_id_counts.get(mol_id, 0) == 1:
            pose_id = f"{mol_id}#pose{pose_idx}"
        elif output_poses == "all":
            pose_id = f"{mol_id}#{lig_idx}_pose{pose_idx}"
        else:
            pose_id = f"{mol_id}#{lig_idx}"
        suffix = 2
        while pose_id in used_pose_ids:
            pose_id = f"{mol_id}#{lig_idx}_{suffix}"
            suffix += 1
        used_pose_ids.add(pose_id)
        row["pose_id"] = pose_id
        pose_mol.SetProp("_Name", pose_id)
        pose_mol.SetProp("pose_id", pose_id)

    poses_path = output_dir / "artifacts" / "docked_poses.sdf"
    from rdkit import Chem

    pose_writer = Chem.SDWriter(str(poses_path))
    try:
        # Preserve input order even when multiple rows share a molecule ID or emit multiple poses.
        for row_pos, pose_mol, _lig_idx, _pose_idx in kept_poses:
            try:
                pose_writer.write(pose_mol)
            except Exception as exc:  # 单条构象写失败不应丢掉整批结果
                row = rows[row_pos]
                row["error"] = f"pose_write_failed: {exc}"[:500]
                row["passes"] = "false"
                row["pose_id"] = ""
    finally:
        pose_writer.close()
    if not poses_path.is_file():
        poses_path.write_text("", encoding="utf-8")

    kept_rows = [row for row in rows if row["passes"] == "true"]
    kept_rows.sort(
        key=lambda row: float(row["minimized_affinity"])
        if row["minimized_affinity"] != ""
        else math.inf
    )
    for rank, row in enumerate(kept_rows, start=1):
        row["rank"] = rank
    kept_poses = [pose for pose in kept_poses if rows[pose[0]]["passes"] == "true"]
    counts = {
        "num_ligands": len(ligands),
        "input_count": len(ligands),
        "docked_count": len({row["ligand_uid"] for row in rows if row["stage_docked"] == "true"}),
        "kept_count": len({row["ligand_uid"] for row in kept_rows}),
        "pose_count": len(kept_poses),
    }
    if pharmacophore_filter:
        counts["pharmacophore_3d_pass_count"] = len({
            row["ligand_uid"] for row in rows if row.get("stage_pharmacophore_3d") == "true"
        })
    status = "succeeded" if counts["kept_count"] else "failed"
    box_source = box.source if box else None

    table_path = output_dir / "artifacts" / "docking_results.csv"
    fieldnames = [
        "molecule_id",
        "ligand_uid",
        "pose_id",
        "pose_index",
        "smiles",
        "mode",
        "minimized_affinity",
        "cnn_score",
        "cnn_affinity",
        "core_rmsd",
        "num_poses",
        "stage_docked",
        "stage_core_rmsd",
        "rank",
        "passes",
        "error",
        *PHARMACOPHORE_COLUMNS,
    ]
    with table_path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(rows)

    affinities = [
        float(row["minimized_affinity"])
        for row in kept_rows
        if row["minimized_affinity"] != ""
    ]
    cnn_scores = [
        float(row["cnn_score"]) for row in kept_rows if row["cnn_score"] != ""
    ]
    metadata_path = output_dir / "artifacts" / "metadata.json"
    write_json(
        metadata_path,
        {
            "molecule_id_field": "molecule_id",
            "source_task_id": args.task_id,
            "generated_by": "gnina",
            "protein_file": protein.name,
            "pocket_file": pocket_file.name if pocket_file else None,
            "template_ligand": template_ligand.name if template_ligand else None,
            "box_source": box_source,
            "docking_center": list(box.center) if box and box.center else None,
            "autobox_ligand": str(box.autobox_ligand) if box and box.autobox_ligand else None,
            "autobox_add": box.autobox_add if box else None,
            "box_size": box_size if box else None,
            "stripped_heterogens": stripped_heterogens,
            "mode": mode,
            "cnn_scoring": cnn_scoring,
            "exhaustiveness": exhaustiveness,
            "n_poses": n_poses,
            "output_poses": output_poses,
            "seed": seed,
            "device": device,
            "no_gpu": no_gpu,
            "template_mode": template_mode,
            "core_smarts": core_smarts or None,
            "max_core_rmsd": max_core_rmsd,
            "template_num_confs": template_num_confs,
        },
    )
    report_path = output_dir / "artifacts" / "report.json"
    write_json(
        report_path,
        {
            "source_task_id": args.task_id,
            "tool": "gnina",
            "status": status,
            **counts,
            "summary": counts,
            "box_source": box_source,
            "best_minimized_affinity": min(affinities) if affinities else None,
            "best_cnn_score": max(cnn_scores) if cnn_scores else None,
            "mode": mode,
            "cnn_scoring": cnn_scoring,
            "exhaustiveness": exhaustiveness,
            "n_poses": n_poses,
            "output_poses": output_poses,
            "seed": seed,
            "device": device,
            "no_gpu": no_gpu,
            "template_mode": template_mode,
            "max_core_rmsd": max_core_rmsd,
        },
    )

    result = {
        "result_version": "aidd.platform/result",
        "summary": {"status": status},
        "artifacts": {
            "docking_results": {
                "type": "molecule_table@1",
                "files": {
                    "table_file": file_ref(output_dir, "artifacts/docking_results.csv"),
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
        "metrics": {
            **counts,
            "best_minimized_affinity": min(affinities) if affinities else None,
            "best_cnn_score": max(cnn_scores) if cnn_scores else None,
            "box_source": box_source,
        },
    }
    write_json(output_dir / "result.json", result)
    if counts["kept_count"]:
        return 0
    for row in rows[:5]:
        molecule_id = " ".join(str(row["molecule_id"]).split())
        error = " ".join(str(row["error"]).split()) or "unknown failure"
        print(f"gnina batch failed (0/{len(ligands)} docked): {molecule_id}: {error}", file=sys.stderr)
    return 1


if __name__ == "__main__":
    exit_code = main()
    sys.stdout.flush()
    sys.stderr.flush()
    os._exit(exit_code)
