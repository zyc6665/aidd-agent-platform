"""Inspect and optionally rescore LDDM dock poses without changing coordinates."""

from __future__ import annotations

import math
import re
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import NamedTuple, Sequence

import numpy as np
from rdkit import Chem


_NON_PROTEIN_RESIDUES = frozenset({
    "HOH", "WAT", "DOD", "TIP", "TIP3", "SOL",  # crystallographic waters
    "SO4", "PO4", "GOL", "EDO", "DMS", "CL", "NA", "K",  # buffers and salts
})


class DockScore(NamedTuple):
    rank: int
    mol_index: int  # one-based index into the supplied pose sequence
    smiles: str
    stereo_preserved: bool
    clash_count: int | None
    fixed_atoms_rmsd: float | None
    vina_affinity: float | None
    cnn_score: float | None
    cnn_affinity: float | None
    scoring_backend: str


class DockScoringSummary(NamedTuple):
    scores: list[DockScore]  # sorted by rank
    scoring_backend: str  # highest-priority backend that returned a score
    stereo_preserved_count: int
    clash_free_count: int
    scored_pose_count: int


class _Affinity(NamedTuple):
    vina_affinity: float | None = None
    cnn_score: float | None = None
    cnn_affinity: float | None = None


def _stereo_smiles(mol: Chem.Mol, *, from_3d: bool = False) -> str:
    probe = Chem.Mol(mol)
    Chem.SanitizeMol(probe)
    if from_3d and probe.GetNumConformers() and probe.GetConformer().Is3D():
        # Docking can change the geometry without changing the input chiral tags.
        Chem.AssignStereochemistryFrom3D(probe, replaceExistingTags=True)
    for atom in probe.GetAtoms():
        atom.SetAtomMapNum(0)
    return Chem.MolToSmiles(Chem.RemoveHs(probe), canonical=True, isomericSmiles=True)


def check_stereo_preserved(input_mol: Chem.Mol, pose_mol: Chem.Mol) -> bool:
    """Compare canonical isomeric SMILES, using 3D stereo when available."""
    return _stereo_smiles(input_mol, from_3d=True) == _stereo_smiles(pose_mol, from_3d=True)


def _protein_coordinates(protein_pdb_path: str | Path) -> np.ndarray:
    coordinates = []
    with Path(protein_pdb_path).open(encoding="utf-8", errors="replace") as handle:
        for line in handle:
            record = line[:6].strip()
            if record == "ENDMDL":
                break  # multiple models are alternatives, not simultaneous atoms
            if record not in {"ATOM", "HETATM"}:
                continue
            # PDB has a three-character residue field; accept TIP3 in the
            # adjacent blank column as well, as emitted by some exporters.
            if line[17:21].strip().upper() in _NON_PROTEIN_RESIDUES:
                continue
            atom_name = line[12:16].upper()
            element = line[76:78].strip().upper()
            if not element:
                name = atom_name.lstrip(" 0123456789")
                if atom_name[:2] in {"HF", "HG", "HO"}:
                    element = atom_name[:2]
                else:
                    element = name[:1]
            if element in {"H", "D", "T"}:
                continue
            try:
                xyz = tuple(float(line[i:i + 8]) for i in (30, 38, 46))
            except ValueError:
                continue
            if all(math.isfinite(coord) for coord in xyz):
                coordinates.append(xyz)
    if not coordinates:
        raise ValueError(f"No heavy-atom coordinates in receptor PDB: {protein_pdb_path}")
    return np.asarray(coordinates)


def _heavy_indices(mol: Chem.Mol) -> list[int]:
    return [atom.GetIdx() for atom in mol.GetAtoms() if atom.GetAtomicNum() > 1]


def _heavy_coordinates(mol: Chem.Mol) -> np.ndarray:
    indices = _heavy_indices(mol)
    if not indices or not mol.GetNumConformers() or not mol.GetConformer().Is3D():
        raise ValueError("Molecule has no 3D heavy-atom coordinates")
    coords = mol.GetConformer().GetPositions()[indices]
    if not np.isfinite(coords).all():
        raise ValueError("Molecule has non-finite coordinates")
    return coords


def _count_clashes(receptor: np.ndarray, ligand: np.ndarray, cutoff: float) -> int:
    nearby = receptor[np.all(
        (receptor > ligand.min(axis=0) - cutoff) & (receptor < ligand.max(axis=0) + cutoff),
        axis=1,
    )]
    count = 0
    for xyz in ligand:
        delta = nearby - xyz
        count += np.count_nonzero(np.einsum("ij,ij->i", delta, delta) < cutoff ** 2)
    return int(count)


def count_steric_clashes(
    protein_pdb_path: str | Path, pose_mol: Chem.Mol, *, cutoff_angstrom: float = 2.0
) -> int:
    """Count heavy-atom pairs strictly closer than cutoff_angstrom."""
    if not math.isfinite(cutoff_angstrom) or cutoff_angstrom <= 0:
        raise ValueError("cutoff_angstrom must be positive and finite")
    return _count_clashes(
        _protein_coordinates(protein_pdb_path), _heavy_coordinates(pose_mol), cutoff_angstrom
    )


def compute_fixed_atoms_rmsd(
    input_mol: Chem.Mol, pose_mol: Chem.Mol, atoms_to_dock: Sequence[int]
) -> float | None:
    """Measure fixed heavy-atom displacement in place, using input atom indices.

    LDDM retains heavy-atom order but can omit explicit hydrogens in the output.
    Return None when there are no fixed heavy atoms or positions cannot be compared.
    """
    if len(atoms_to_dock) == 0:
        return None
    moving = set(atoms_to_dock)
    input_heavy, pose_heavy = _heavy_indices(input_mol), _heavy_indices(pose_mol)
    fixed = [i for i, idx in enumerate(input_heavy) if idx not in moving]
    if not fixed or len(input_heavy) != len(pose_heavy):
        return None
    if any(
        input_mol.GetAtomWithIdx(i).GetAtomicNum() != pose_mol.GetAtomWithIdx(j).GetAtomicNum()
        for i, j in zip(input_heavy, pose_heavy)
    ):
        return None
    try:
        delta = _heavy_coordinates(input_mol)[fixed] - _heavy_coordinates(pose_mol)[fixed]
    except ValueError:
        return None
    return float(np.sqrt(np.mean(np.sum(delta ** 2, axis=1))))


def _run(command: list[str]) -> str:
    result = subprocess.run(
        command, check=True, capture_output=True, text=True, errors="replace", timeout=60
    )
    return result.stdout + "\n" + result.stderr


def _write_pose(path: Path, mol: Chem.Mol, *, add_hs: bool = False) -> None:
    probe = Chem.Mol(mol)
    Chem.SanitizeMol(probe)
    if add_hs:
        probe = Chem.AddHs(probe, addCoords=True)
    with Chem.SDWriter(str(path)) as writer:
        writer.write(probe)


def _parse_gnina_scores(output: str) -> _Affinity:
    def parse(*labels: str) -> float | None:
        for label in labels:
            match = re.search(
                rf"^\s*{label}\s*[:=]\s*([-+]?(?:\d+\.?\d*|\.\d+)(?:[eE][-+]?\d+)?)\b",
                output,
                flags=re.IGNORECASE | re.MULTILINE,
            )
            if match:
                value = float(match[1])
                if math.isfinite(value):
                    return value
        return None

    return _Affinity(
        parse("minimizedAffinity", "Affinity"), parse("CNNscore"), parse("CNNaffinity")
    )


def _gnina_scorer(executable: str, receptor: Path, work: Path):
    pose_file = work / "gnina_pose.sdf"

    def score(pose: Chem.Mol, coordinates: np.ndarray) -> _Affinity:
        _write_pose(pose_file, pose)
        return _parse_gnina_scores(_run([
            executable, "--receptor", str(receptor), "--ligand", str(pose_file),
            "--score_only", "--no_gpu", "--cpu", "1",
        ]))

    return score


def _receptor_pdbqt(receptor: Path, work: Path) -> Path:
    prepared = receptor.with_suffix(".pdbqt")
    if prepared.is_file():
        return prepared
    prepared = work / "receptor.pdbqt"
    meeko = shutil.which("mk_prepare_receptor.py")
    if meeko:
        _run([meeko, "--read_pdb", str(receptor), "-o", str(prepared.with_suffix("")), "-p",
              "--allow_bad_res", "--default_altloc", "A"])
    else:
        obabel = shutil.which("obabel")
        if not obabel:
            raise FileNotFoundError("Vina receptor preparation needs PDBQT, Meeko, or Open Babel")
        _run([obabel, "-ipdb", str(receptor), "-opdbqt", "-O", str(prepared), "-xr"])
    if not prepared.is_file() or not prepared.stat().st_size:
        raise ValueError("Vina receptor preparation produced no PDBQT")
    return prepared


def _vina_scorer(receptor: Path, work: Path):
    from vina import Vina

    meeko = shutil.which("mk_prepare_ligand.py")
    obabel = shutil.which("obabel")
    if not (meeko or obabel):
        raise FileNotFoundError("Vina pose preparation needs Meeko or Open Babel")
    vina = Vina(sf_name="vina", cpu=1, verbosity=0)
    vina.set_receptor(str(_receptor_pdbqt(receptor, work)))
    pose_file, pdbqt = work / "vina_pose.sdf", work / "vina_pose.pdbqt"

    def score(pose: Chem.Mol, coordinates: np.ndarray) -> _Affinity:
        _write_pose(pose_file, pose, add_hs=True)
        pdbqt.unlink(missing_ok=True)
        if meeko:
            _run([meeko, "-i", str(pose_file), "-o", str(pdbqt)])
        else:
            _run([obabel, "-isdf", str(pose_file), "-opdbqt", "-O", str(pdbqt)])
        if not pdbqt.is_file() or not pdbqt.stat().st_size:
            raise ValueError("Vina pose preparation produced no PDBQT")
        low, high = coordinates.min(axis=0), coordinates.max(axis=0)
        vina.set_ligand_from_file(str(pdbqt))
        vina.compute_vina_maps(center=((low + high) / 2).tolist(), box_size=(high - low + 8).tolist())
        value = float(vina.score()[0])
        return _Affinity(vina_affinity=value if math.isfinite(value) else None)

    return score


def _rank_key(score: DockScore) -> tuple:
    quality = (not score.stereo_preserved, score.clash_count != 0)
    if score.cnn_score is not None:
        return (*quality, 0, -score.cnn_score)
    if score.vina_affinity is not None:
        return (*quality, 1, score.vina_affinity)
    return (
        *quality, 2,
        math.inf if score.clash_count is None else score.clash_count,
        math.inf if score.fixed_atoms_rmsd is None else score.fixed_atoms_rmsd,
    )


def score_docked_poses(
    protein_pdb_path: str | Path,
    input_ligand_path: str | Path,
    pose_mols: Sequence[Chem.Mol],
    *,
    atoms_to_dock: Sequence[int] = (),
    prefer_backend: str = "auto",
) -> DockScoringSummary:
    """Annotate poses in place and return sorted records with original indices.

    Auto tries GNINA then Vina; a named backend only tries that backend. An
    unavailable or failed optional scorer leaves geometry results intact.
    """
    if prefer_backend not in {"auto", "gnina", "vina", "geometry_only"}:
        raise ValueError(f"Unknown dock scoring backend: {prefer_backend!r}")
    receptor = Path(protein_pdb_path).resolve()
    protein_coords = _protein_coordinates(receptor)
    supplier = Chem.SDMolSupplier(str(input_ligand_path), removeHs=False)
    input_mol = next(iter(supplier), None)
    if input_mol is None:
        raise ValueError(f"Unable to read the first ligand record: {input_ligand_path}")
    input_smiles = _stereo_smiles(input_mol, from_3d=True)

    scores = []
    gnina = shutil.which("gnina") if prefer_backend in {"auto", "gnina"} else None
    try_vina = prefer_backend in {"auto", "vina"}
    with tempfile.TemporaryDirectory(prefix="lddm-scoring-") as tmp:
        work = Path(tmp)
        gnina_score = _gnina_scorer(gnina, receptor, work) if gnina else None
        vina_score = None
        for index, pose in enumerate(pose_mols, 1):
            smiles = _stereo_smiles(pose, from_3d=True)
            clashes = None
            affinity, backend = _Affinity(), "geometry_only"
            try:
                coordinates = _heavy_coordinates(pose)
            except ValueError:
                coordinates = None
            if coordinates is not None:
                clashes = _count_clashes(protein_coords, coordinates, 2.0)
                if gnina_score is not None:
                    try:
                        affinity = gnina_score(pose, coordinates)
                    except (OSError, subprocess.TimeoutExpired):
                        gnina_score = None  # do not retry an unavailable/hung executable
                    except (subprocess.CalledProcessError, RuntimeError, ValueError):
                        pass  # input-specific failure; other poses can still score
                    if any(value is not None for value in affinity):
                        backend = "gnina"
                if backend == "geometry_only" and (try_vina or vina_score is not None):
                    if try_vina:
                        try_vina = False
                        try:
                            vina_score = _vina_scorer(receptor, work)
                        except Exception:  # optional native package/preparation setup
                            pass
                    if vina_score is not None:
                        try:
                            affinity = vina_score(pose, coordinates)
                        except (OSError, subprocess.TimeoutExpired):
                            vina_score = None
                        except Exception:  # optional per-pose preparation/scoring failure
                            pass
                        if affinity.vina_affinity is not None:
                            backend = "vina"
            scores.append(DockScore(
                0, index, smiles, input_smiles == smiles, clashes,
                compute_fixed_atoms_rmsd(input_mol, pose, atoms_to_dock), *affinity, backend,
            ))

    ranked = []
    for rank, score in enumerate(sorted(scores, key=_rank_key), 1):
        ranked.append(score._replace(rank=rank))
        pose = pose_mols[score.mol_index - 1]
        for name in DockScore._fields[3:]:
            value = getattr(score, name)
            pose.SetProp(name, "" if value is None else str(value))
        pose.SetIntProp("lddm_rank", rank)
    backends = {score.scoring_backend for score in ranked}
    return DockScoringSummary(
        ranked,
        next((name for name in ("gnina", "vina") if name in backends), "geometry_only"),
        sum(score.stereo_preserved for score in ranked),
        sum(score.clash_count == 0 for score in ranked),
        sum(score.scoring_backend != "geometry_only" for score in ranked),
    )
