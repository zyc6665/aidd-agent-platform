#!/usr/bin/env python3
"""GROMACS molecular-dynamics entry for the AIDD Kubernetes runtime.

Inputs
  protein_structure@1 -> protein_pdb (PDB protein / receptor structure)
  ligand_structure@1  -> ligand_sdf (optional SDF/MOL/MOL2/PDB ligand for complex MD;
                         parameterised via GAFF2/acpype when no custom ITP/GRO is supplied)
  custom_itp / custom_gro / custom_prm / custom_zip (optional Mode 0 user topology bundle)

Output (result.v2)
  md_trajectory@1 : topology_pdb, trajectory_dcd, analysis_csv,
                    rmsf_csv (per-residue RMSF), contacts_csv (interaction summary),
                    interactions_json (timeline & residue network), metadata_json
  run_report@1    : report_json

The pipeline runs ``pdb2gmx`` -> (optional ligand GAFF2/Mode-0 merge & topology patch)
-> ``editconf`` -> ``solvate`` -> ``genion`` -> EM -> NVT -> NPT -> production MD ->
PBC centering -> trajectory/RMSF/interactions analysis.
"""

from __future__ import annotations

import argparse
import bisect
import csv
import hashlib
import json
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path
from typing import Any, Iterator, Sequence

GMX = os.environ.get("GMX_BIN", "gmx")

# A 200 ns run at the default 500-step output interval writes ~200k frames.
# The cap only blocks combinations that would explode storage (for example
# output_interval=10 on a 100M-step run), not the supported long-run default.
MAX_EXPECTED_FRAMES = 250_000

# mdp integer fields (nstxout-compressed, nstenergy) are parsed as 32-bit ints by
# grompp; larger values wrap instead of being rejected, so the frame estimate
# below would no longer describe the trajectory GROMACS actually writes.
INT32_MAX = 2**31 - 1

# DCD frame layout written by MDTraj: one float32 xyz triple per atom plus the
# 4-byte record markers and the optional 6-double unit cell.  The constants are
# deliberately generous so the disk check fails on a genuinely impossible run
# rather than after hours of MD.
DCD_HEADER_BYTES = 1024
DCD_BYTES_PER_ATOM = 12
DCD_FRAME_OVERHEAD_BYTES = 80

_LIGAND_EXTS = (".sdf", ".mol", ".mol2", ".pdb")
_PROTEIN_EXTS = (".pdb", ".cif")
_CUSTOM_EXTS = (".zip", ".itp", ".gro", ".prm", ".rtp")

# Solvent, counterion and crystallisation-buffer residue names that a receptor
# PDB may legitimately contain and that can be dropped silently.
_SOLVENT_ION_RESNAMES = frozenset({
    "HOH", "WAT", "SOL", "TIP", "TIP3", "DOD",
    "NA", "NA1", "CL", "K", "K1",
    "SO4", "PO4", "GOL", "EDO", "DMS", "ACE", "NME", "ACT",
    "CIT", "PEG", "MPD",
})
# Catalytic / structural metal ions that are stripped during receptor
# sanitization and must be surfaced explicitly in metadata, report and stdout.
_STRUCTURAL_METAL_ION_RESNAMES = frozenset({
    "MG", "MG2", "CA", "CA2", "SR", "BA",
    "MN", "MN2", "FE", "FE2", "FE3",
    "CO", "CO2", "NI", "NI2",
    "CU", "CU1", "CU2",
    "ZN", "ZN2", "CD", "HG",
    "AL", "GA", "IN", "TL", "PB",
    "MO", "W", "PT", "AU", "AG",
})
# AMBER-native divalent structural ions whose non-bonded parameters exist in
# AMBER's built-in ions.itp. Only these three may be retained when the user
# opts into keep_structural_ions on an AMBER force field; salt/solvent ions
# (NA/CL/K/HOH/SO4/...) and transition metals (FE/MN/CU/...) are never retained.
_AMBER_RETAINABLE_STRUCTURAL_IONS = frozenset({"CA", "MG", "ZN"})
_AMBER_ION_CANONICAL_MAP: dict[str, str] = {
    "CA": "CA",
    "CA2": "CA",
    "MG": "MG",
    "MG2": "MG",
    "ZN": "ZN",
    "ZN2": "ZN",
}
_AMBER_ION_ELEMENT_SYMBOLS: dict[str, str] = {
    "CA": "Ca",
    "MG": "Mg",
    "ZN": "Zn",
}
_ION_CHAIN_CANDIDATES = "IJKLMNOPQRSTUVWXYZABCDEFGH0123456789"
# Element-specific coordination distance cutoffs (Å) for retained structural ions.
_COORD_CUTOFF_S_ANGSTROM = 2.9
_COORD_CUTOFF_NO_ANGSTROM = 2.6
_MIN_COORDINATION_POCKET_ATOMS = 3
# Canonical cofactor / coenzyme residue names; mirrored from
# deploy/model-images/k8s/vina/vina_platform.py (COFACTOR_RESNAMES) to keep
# gromacs_platform.py standalone for its Docker image.
COFACTOR_RESNAMES = frozenset({
    "HEM", "HEC", "HEA", "FAD", "FMN", "NAD", "NAP", "NDP", "NAI",
    "PLP", "PMP", "TPP", "ATP", "ADP", "AMP", "GTP", "GDP", "ANP", "ACP",
    "SAM", "SAH", "COA", "BTN", "FES", "SF4",
})
# A stripped HETATM group with fewer heavy atoms is far more likely to be an
# ion, crystallisation additive or fragment than an organic ligand.
_MIN_ORGANIC_HETATM_HEAVY_ATOMS = 6
# A ligand that is entirely outside this band is either an undocked free
# conformer or a severe steric clash, not a usable complex pose.
_MIN_LIGAND_RECEPTOR_DISTANCE_ANGSTROM = 0.5
_MAX_LIGAND_RECEPTOR_DISTANCE_ANGSTROM = 8.0
# Heavy-atom distance cutoff used to cluster fragments when bond records are absent.
_DISTANCE_CLUSTER_BOND_CUTOFF_ANGSTROM = 2.1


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


def progress(pct: int, message: str) -> None:
    print(f"__DRP_PROGRESS__ {json.dumps({'pct': pct, 'message': message}, ensure_ascii=False)}", flush=True)


def resolve_input(input_dir: Path, value: str) -> Path:
    for candidate in (Path(value), input_dir / value, input_dir / Path(value).name, input_dir.parent / value):
        if candidate.is_file():
            return candidate
    raise SystemExit(f"input file not found: {value}")


def _try_resolve_input(input_dir: Path, value: str) -> Path | None:
    for candidate in (Path(value), input_dir / value, input_dir / Path(value).name, input_dir.parent / value):
        if candidate.is_file():
            return candidate
    return None


def collect_input_slots(
    input_dir: Path,
    params: dict[str, Any],
    manifest_path: Path | None = None,
) -> dict[str, list[Path]]:
    """Collect non-metadata candidate files grouped by input slot name."""
    slots: dict[str, list[Path]] = {}

    def _add(slot: str, path: Path | None) -> None:
        if path is None or not path.is_file():
            return
        if path.suffix.lower() == ".json" or path.name.endswith(".metadata_json.json"):
            return
        bucket = slots.setdefault(slot, [])
        resolved = path.resolve()
        if resolved not in bucket:
            bucket.append(resolved)

    mpath = manifest_path if manifest_path is not None else (input_dir / "manifest.json")
    if mpath.is_file():
        staged = json.loads(mpath.read_text(encoding="utf-8"))
        for entry in staged:
            if not isinstance(entry, dict):
                continue
            name = entry.get("name")
            rel = entry.get("path")
            if not name or not rel or entry.get("role") == "metadata_json":
                continue
            _add(str(name), _try_resolve_input(input_dir, str(rel)))

    for key, value in (params.get("input_files") or {}).items():
        if isinstance(value, str) and value.strip():
            _add(str(key), _try_resolve_input(input_dir, value))

    return slots


def pick_protein(files: dict[str, str] | dict[str, list[Path]], input_dir: Path) -> Path:
    """Resolve protein PDB/CIF input while staying backward compatible with dict[str, str]."""
    for key, value in files.items():
        low = key.lower()
        if any(word in low for word in ("ligand", "custom", "topology_zip")):
            continue
        if any(word in low for word in ("protein", "structure", "receptor", "pdb")):
            candidates = value if isinstance(value, list) else [resolve_input(input_dir, value)]
            for candidate in candidates:
                if candidate.suffix.lower() in _PROTEIN_EXTS:
                    return candidate
    for path in sorted(input_dir.rglob("*")):
        low = path.as_posix().lower()
        if any(word in low for word in ("/ligand", "/custom")):
            continue
        if path.is_file() and path.suffix.lower() in _PROTEIN_EXTS:
            return path
    raise SystemExit("cannot find a protein PDB input")


def pick_ligand_inputs(
    slots: dict[str, list[Path]],
    input_dir: Path,
    protein_path: Path,
) -> dict[str, Path | None]:
    """Extract optional ligand SDF/MOL/MOL2/PDB and Mode-0 custom topology paths."""
    resolved_protein = protein_path.resolve()
    result: dict[str, Path | None] = {
        "ligand_sdf": None,
        "custom_itp": None,
        "custom_prm": None,
        "custom_gro": None,
        "custom_zip": None,
    }

    def _first_matching(keys: tuple[str, ...], exts: tuple[str, ...]) -> Path | None:
        for slot_name, paths in slots.items():
            low = slot_name.lower()
            if not any(token in low for token in keys):
                continue
            for path in paths:
                if path.resolve() == resolved_protein:
                    continue
                if path.suffix.lower() in exts:
                    return path
        return None

    result["ligand_sdf"] = _first_matching(("ligand_sdf", "ligand_structure", "ligand"), _LIGAND_EXTS)
    result["custom_zip"] = _first_matching(("custom_zip", "topology_zip", "ligand_topology", "custom"), (".zip",))
    result["custom_itp"] = _first_matching(("custom_itp", "ligand_itp", "ligand_topology", "itp"), (".itp",))
    result["custom_prm"] = _first_matching(("custom_prm", "ligand_prm", "ligand_topology", "prm", "rtp"), (".prm", ".rtp"))
    result["custom_gro"] = _first_matching(("custom_gro", "ligand_gro", "ligand_topology", "gro"), (".gro",))

    # Avoid passing a Mode-0 custom_itp zip folder's files twice if ligand_sdf matched nothing
    if result["ligand_sdf"] is None:
        for path in sorted(input_dir.rglob("*")):
            if not path.is_file() or path.resolve() == resolved_protein:
                continue
            if path.suffix.lower() in (".sdf", ".mol", ".mol2"):
                result["ligand_sdf"] = path.resolve()
                break
            if path.suffix.lower() == ".zip" and result["custom_zip"] is None:
                result["custom_zip"] = path.resolve()
            elif path.suffix.lower() == ".itp" and result["custom_itp"] is None:
                result["custom_itp"] = path.resolve()
            elif path.suffix.lower() == ".gro" and result["custom_gro"] is None:
                result["custom_gro"] = path.resolve()
            elif path.suffix.lower() in (".prm", ".rtp") and result["custom_prm"] is None:
                result["custom_prm"] = path.resolve()

    return result


def run(cmd: list[str], cwd: Path, stdin_text: str | None = None) -> str:
    result = subprocess.run(
        cmd,
        cwd=str(cwd),
        input=stdin_text,
        text=True,
        capture_output=True,
        check=False,
    )
    (cwd / (Path(cmd[0]).name + ".console.log")).open("a", encoding="utf-8").write(
        "$ " + " ".join(cmd) + "\n" + result.stdout + "\n" + result.stderr + "\n"
    )
    if result.returncode != 0:
        tail = (result.stdout + "\n" + result.stderr).strip().splitlines()[-25:]
        raise SystemExit(f"command failed ({result.returncode}): {' '.join(cmd)}\n" + "\n".join(tail))
    return result.stdout + result.stderr


def _pdb_atom_element(line: str) -> str:
    """Return the element for a PDB atom line, falling back to the atom name.

    Crystallographic files often have blank element columns.  The first letter
    of the atom name is the standard fallback for protein atoms (``CA`` is the
    alpha carbon, not calcium), which is enough to separate heavy atoms from
    hydrogens.
    """
    if len(line) >= 78:
        symbol = line[76:78].strip()
        if symbol:
            return symbol[0].upper() + symbol[1:].lower()
    letters = ""
    for char in line[12:16].strip():
        if char.isalpha():
            letters += char
        elif letters:
            break
    return letters[0].upper() if letters else ""


def _is_hydrogen(element: str) -> bool:
    return element.strip().upper() in ("H", "D")


def _classify_dropped_hetatm(
    hetatm_lines: Sequence[str],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    """Classify dropped HETATM records into organic ligands, structural ions, and cofactors."""
    groups: dict[tuple[str, str, str], list[int]] = {}
    for line in hetatm_lines:
        resname = line[17:20].strip().upper()
        if not resname:
            continue
        key = (resname, line[21:22].strip(), line[22:26].strip())
        counts = groups.setdefault(key, [0, 0])
        counts[1] += 1
        if not _is_hydrogen(_pdb_atom_element(line)):
            counts[0] += 1

    ligands: list[dict[str, Any]] = []
    ions: list[dict[str, Any]] = []
    cofactors: list[dict[str, Any]] = []
    for (resname, chain, resseq), (heavy, total) in groups.items():
        if resname in _SOLVENT_ION_RESNAMES:
            continue
        if resname in _STRUCTURAL_METAL_ION_RESNAMES:
            ions.append(
                {"resname": resname, "chain": chain, "resseq": resseq, "count": heavy or total}
            )
        elif resname in COFACTOR_RESNAMES:
            cofactors.append(
                {"resname": resname, "chain": chain, "resseq": resseq, "heavy_atoms": heavy}
            )
        elif heavy >= _MIN_ORGANIC_HETATM_HEAVY_ATOMS:
            ligands.append(
                {"resname": resname, "chain": chain, "resseq": resseq, "heavy_atoms": heavy}
            )

    sort_key = lambda item: (item["chain"], item["resseq"], item["resname"])
    return (
        sorted(ligands, key=sort_key),
        sorted(ions, key=sort_key),
        sorted(cofactors, key=sort_key),
    )


def _dropped_organic_ligands(hetatm_lines: Sequence[str]) -> list[dict[str, Any]]:
    """Group dropped HETATM records and flag likely organic small molecules."""
    ligands, _, _ = _classify_dropped_hetatm(hetatm_lines)
    return ligands


def _pick_independent_ion_chain(used_chains: set[str]) -> str:
    """Pick a PDB chain ID unused by protein ATOM records (preferring 'I')."""
    for candidate in _ION_CHAIN_CANDIDATES:
        if candidate not in used_chains:
            return candidate
    return "I"


def _format_pdb_ion_hetatm_line(
    serial: int,
    ion: str,
    chain: str,
    resseq: int,
    x: float,
    y: float,
    z: float,
    occupancy: float = 1.0,
    temp_factor: float = 0.0,
) -> str:
    """Format a retained divalent ion as a strict 80-column PDB HETATM line."""
    serial_field = serial % 100000
    resseq_field = resseq % 10000
    line = (
        f"HETATM"
        f"{serial_field:>5d}"
        f" "
        f" {ion:<2s} "
        f" "
        f"{ion:<3s}"
        f" "
        f"{chain:1s}"
        f"{resseq_field:>4d}"
        f"    "
        f"{x:8.3f}{y:8.3f}{z:8.3f}"
        f"{occupancy:6.2f}{temp_factor:6.2f}"
        f"          "
        f"{ion:>2s}"
        f"  "
    )
    return line[:80].ljust(80)


def _format_pdb_ter_line(
    serial: int,
    *,
    resname: str = "",
    chain: str = "",
    resseq: int | None = None,
) -> str:
    """Format a strict 80-column PDB TER line."""
    serial_field = serial % 100000
    if resname and chain and resseq is not None:
        resseq_field = resseq % 10000
        line = f"TER   {serial_field:>5d}      {resname:<3s} {chain:1s}{resseq_field:>4d}"
    else:
        line = f"TER   {serial_field:>5d}"
    return line[:80].ljust(80)


def _parse_float_field(text: str, default: float) -> float:
    try:
        value = float(text)
        return value if math.isfinite(value) else default
    except ValueError:
        return default


def _detect_ion_coordination(
    ion_xyz: tuple[float, float, float],
    protein_coord_atoms: Sequence[tuple[str, str, str, str, str, float, float, float]],
) -> list[dict[str, Any]]:
    """Detect coordinating protein N/O/S atoms using element-specific cutoffs."""
    ix, iy, iz = ion_xyz
    hits: list[dict[str, Any]] = []
    for resname, chain, resseq, atom_name, elem, px, py, pz in protein_coord_atoms:
        cutoff = _COORD_CUTOFF_S_ANGSTROM if elem == "S" else _COORD_CUTOFF_NO_ANGSTROM
        dist_sq = (px - ix) ** 2 + (py - iy) ** 2 + (pz - iz) ** 2
        if dist_sq <= cutoff * cutoff:
            hits.append(
                {
                    "resname": resname,
                    "chain": chain,
                    "resseq": resseq,
                    "atom": atom_name,
                    "element": elem,
                    "distance_angstrom": round(math.sqrt(dist_sq), 2),
                }
            )
    hits.sort(key=lambda item: (item["distance_angstrom"], item["chain"], item["resseq"], item["atom"]))
    return hits


def sanitize_pdb(
    source: Path,
    target: Path,
    *,
    keep_structural_ions: bool = False,
) -> dict[str, Any]:
    """Keep protein/peptide ATOM records and TER; drop solvent/hetero records.

    When ``keep_structural_ions=True``, AMBER-native divalent structural ions
    (``CA``/``MG``/``ZN``, including common variants ``CA2``/``MG2``/``ZN2``)
    are normalized to strict 80-column ``HETATM`` lines on an independent chain
    with ``TER`` framing after the protein block so ``pdb2gmx`` maps each ion to
    ``ions.itp``. Salt/solvent ions and non-AMBER transition metals/cofactors
    are never retained.

    Returns a summary so callers can warn about organic HETATM ligands,
    structural metal ions, cofactors, and retained ion coordination risks.
    The return value is additive: callers that only rely on the file side
    effect keep working unchanged.
    """
    lines: list[str] = []
    dropped_hetatm: list[str] = []
    used_protein_chains: set[str] = set()
    max_serial = 0
    protein_coord_atoms: list[tuple[str, str, str, str, str, float, float, float]] = []
    candidate_ions: list[tuple[str, str, str, float, float, float, float, float]] = []

    for line in source.read_text(encoding="utf-8", errors="ignore").splitlines():
        record = line[:6].strip()
        if record in ("ATOM", "TER"):
            lines.append(line)
            if keep_structural_ions:
                try:
                    max_serial = max(max_serial, int(line[6:11]))
                except ValueError:
                    pass
                if record == "ATOM":
                    chain_id = line[21:22].strip()
                    if chain_id:
                        used_protein_chains.add(chain_id)
                    elem = _pdb_atom_element(line).upper()
                    if elem in ("N", "O", "S"):
                        try:
                            px = float(line[30:38])
                            py = float(line[38:46])
                            pz = float(line[46:54])
                        except (ValueError, IndexError):
                            pass
                        else:
                            if all(math.isfinite(val) for val in (px, py, pz)):
                                protein_coord_atoms.append(
                                    (
                                        line[17:20].strip().upper(),
                                        chain_id,
                                        line[22:26].strip(),
                                        line[12:16].strip().upper(),
                                        elem,
                                        px,
                                        py,
                                        pz,
                                    )
                                )
        elif record == "HETATM":
            if keep_structural_ions:
                resname = line[17:20].strip().upper()
                canonical_ion = _AMBER_ION_CANONICAL_MAP.get(resname)
                if canonical_ion in _AMBER_RETAINABLE_STRUCTURAL_IONS:
                    altloc = line[16:17] if len(line) > 16 else " "
                    if altloc not in (" ", "A"):
                        continue
                    try:
                        ix = float(line[30:38])
                        iy = float(line[38:46])
                        iz = float(line[46:54])
                    except (ValueError, IndexError):
                        dropped_hetatm.append(line)
                        continue
                    if not all(math.isfinite(val) for val in (ix, iy, iz)):
                        dropped_hetatm.append(line)
                        continue
                    occ = _parse_float_field(line[54:60], 1.0) if len(line) >= 60 else 1.0
                    bfac = _parse_float_field(line[60:66], 0.0) if len(line) >= 66 else 0.0
                    orig_chain = line[21:22].strip()
                    orig_resseq = line[22:26].strip()
                    candidate_ions.append(
                        (canonical_ion, orig_chain, orig_resseq, ix, iy, iz, occ, bfac)
                    )
                    continue
            dropped_hetatm.append(line)
        elif record == "END":
            break

    if not any(line.startswith("ATOM") for line in lines):
        raise SystemExit("input PDB contains no ATOM records")

    retained_ions: list[dict[str, Any]] = []
    if keep_structural_ions and candidate_ions:
        ion_chain = _pick_independent_ion_chain(used_protein_chains)
        serial = max_serial
        if lines[-1][:6].strip() != "TER":
            serial += 1
            lines.append(_format_pdb_ter_line(serial))
        for resseq_num, (ion, orig_chain, orig_resseq, ix, iy, iz, occ, bfac) in enumerate(
            candidate_ions, start=1
        ):
            serial += 1
            lines.append(
                _format_pdb_ion_hetatm_line(
                    serial, ion, ion_chain, resseq_num, ix, iy, iz, occ, bfac
                )
            )
            serial += 1
            lines.append(
                _format_pdb_ter_line(serial, resname=ion, chain=ion_chain, resseq=resseq_num)
            )
            coordinating = _detect_ion_coordination((ix, iy, iz), protein_coord_atoms)
            retained_ions.append(
                {
                    "resname": ion,
                    "atom_name": ion,
                    "chain": ion_chain,
                    "resseq": str(resseq_num),
                    "element": _AMBER_ION_ELEMENT_SYMBOLS.get(ion, ion.capitalize()),
                    "orig_chain": orig_chain,
                    "orig_resseq": orig_resseq,
                    "coordinating_residues": coordinating,
                    "coordination_count": len(coordinating),
                    "is_coordination_pocket": len(coordinating) >= _MIN_COORDINATION_POCKET_ATOMS,
                }
            )

    lines.append("END")
    target.write_text("\n".join(lines) + "\n", encoding="utf-8")
    dropped_ligands, dropped_ions, dropped_cofactors = _classify_dropped_hetatm(dropped_hetatm)
    return {
        "dropped_hetatm_count": len(dropped_hetatm),
        "dropped_hetero_ligands": dropped_ligands,
        "dropped_ions": dropped_ions,
        "dropped_cofactors": dropped_cofactors,
        "retained_ions": retained_ions,
    }


def resolve_structural_ion_options(
    force_field: str,
    *,
    keep_structural_ions: bool = False,
    protonate_zn_cys: bool = False,
) -> tuple[bool, bool, list[str]]:
    """Enforce AMBER-only support for ``keep_structural_ions`` and ``protonate_zn_cys``."""
    warnings: list[str] = []
    effective_keep = bool(keep_structural_ions)
    effective_protonate = bool(protonate_zn_cys) and effective_keep
    if effective_keep and not str(force_field or "").strip().lower().startswith("amber"):
        warnings.append(
            "keep_structural_ions is only supported for AMBER force fields (whose built-in "
            f"ions.itp defines CA/MG/ZN), but force_field={force_field!r} was selected; "
            "ignoring keep_structural_ions and stripping all metal ions."
        )
        effective_keep = False
        effective_protonate = False
    return effective_keep, effective_protonate, warnings


def apply_zn_cys_to_cym(
    pdb_path: Path,
    retained_ions: list[dict[str, Any]],
) -> list[dict[str, str]]:
    """Rename ZN-pocket-coordinating CYS residues to deprotonated CYM in-place.

    Runs after ``sanitize_pdb`` and before ``pdb2gmx`` / ``genion -neutral`` when
    both ``keep_structural_ions`` and ``protonate_zn_cys`` are active on an AMBER
    force field. Preserves strict 80-column PDB formatting and leaves non-coordinating
    CYS residues untouched.

    Note:
        This function modifies ``ATOM`` lines only (renaming cols 18-20 from
        ``CYS`` to ``CYM``) and does not manually delete thiol ``HG`` atoms; it
        relies on ``pdb2gmx -ignh`` to strip any existing thiol ``HG`` hydrogen
        and rebuild hydrogens cleanly for ``CYM``.
    """
    target_residues: set[tuple[str, str]] = set()
    for ion in retained_ions:
        if str(ion.get("resname") or "").upper() != "ZN":
            continue
        if not ion.get("is_coordination_pocket"):
            continue
        for coord in ion.get("coordinating_residues") or []:
            if (
                str(coord.get("resname") or "").upper() == "CYS"
                and str(coord.get("atom") or "").upper() == "SG"
                and float(coord.get("distance_angstrom", 99.0)) <= _COORD_CUTOFF_S_ANGSTROM
            ):
                target_residues.add((str(coord.get("chain") or ""), str(coord.get("resseq") or "")))

    if not target_residues:
        return []

    lines = pdb_path.read_text(encoding="utf-8", errors="ignore").splitlines()
    converted_keys: set[tuple[str, str]] = set()
    changed = False
    for idx, line in enumerate(lines):
        if line[:6].strip() != "ATOM" or len(line) < 26:
            continue
        resname = line[17:20].strip().upper()
        if resname != "CYS":
            continue
        key = (line[21:22].strip(), line[22:26].strip())
        if key in target_residues:
            lines[idx] = f"{line[:17]}CYM{line[20:]}"
            converted_keys.add(key)
            changed = True

    if changed:
        pdb_path.write_text("\n".join(lines) + "\n", encoding="utf-8")

    return [
        {
            "chain": chain,
            "resseq": resseq,
            "orig_resname": "CYS",
            "new_resname": "CYM",
        }
        for chain, resseq in sorted(converted_keys)
    ]


def _extract_itp_moleculetypes_from_text(text: str) -> set[str]:
    moleculetypes: set[str] = set()
    in_moleculetype = False
    for raw_line in text.splitlines():
        line = raw_line.split(";", 1)[0].strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("[") and line.endswith("]"):
            section = line[1:-1].strip().lower()
            in_moleculetype = section == "moleculetype"
            continue
        if in_moleculetype:
            tokens = line.split()
            if tokens:
                moleculetypes.add(tokens[0].strip().upper())
                in_moleculetype = False
    return moleculetypes


def _extract_itp_moleculetypes(itp_paths: Sequence[Path]) -> set[str]:
    """Parse ``[ moleculetype ]`` names from custom ``.itp`` files and ``.zip`` bundles."""
    moleculetypes: set[str] = set()
    for path in itp_paths:
        if path is None or not Path(path).is_file():
            continue
        p = Path(path)
        if p.suffix.lower() == ".zip":
            try:
                with zipfile.ZipFile(p, "r") as zf:
                    for info in zf.infolist():
                        if info.is_dir() or not info.filename.lower().endswith(".itp"):
                            continue
                        content = zf.read(info).decode("utf-8", errors="ignore")
                        moleculetypes.update(_extract_itp_moleculetypes_from_text(content))
            except (zipfile.BadZipFile, OSError):
                continue
        else:
            content = p.read_text(encoding="utf-8", errors="ignore")
            moleculetypes.update(_extract_itp_moleculetypes_from_text(content))
    return moleculetypes


def retained_ion_warnings(
    retained_ions: Sequence[dict[str, Any]],
    *,
    protonate_zn_cys: bool = False,
) -> list[str]:
    """Build structured coordination-risk warnings for retained AMBER structural ions."""
    warnings: list[str] = []
    for ion in retained_ions:
        if str(ion.get("resname") or "").upper() != "ZN":
            continue
        if not ion.get("is_coordination_pocket"):
            continue
        coords = ion.get("coordinating_residues") or []
        coord_desc = ", ".join(
            f"{c['resname']}:{c['chain'] or '?'}{c['resseq']}:{c['atom']} ({c['distance_angstrom']} Å)"
            for c in coords
        )
        ion_label = (
            f"ZN (chain {ion.get('chain') or '?'}, residue {ion.get('resseq') or '?'}; "
            f"orig {ion.get('orig_chain') or '?'}:{ion.get('orig_resseq') or '?'})"
        )
        has_cys = any(
            str(c.get("resname") or "").upper() == "CYS" and str(c.get("atom") or "").upper() == "SG"
            for c in coords
        )
        if has_cys:
            if not protonate_zn_cys:
                warnings.append(
                    f"HIGH RISK: Retained {ion_label} sits in a Cys-containing coordination pocket "
                    f"({coord_desc}). Default non-bonded pdb2gmx protonates CYS to neutral -SH, "
                    "which causes rapid zinc-finger coordination collapse (within tens of ps). "
                    "Enable protonate_zn_cys=true to convert coordinating CYS to deprotonated CYM "
                    "(covers CYS only; HIS protonation states HID/HIE/HIP are not auto-inferred), "
                    "or supply a bonded topology via MCPB.py + custom_itp."
                )
        else:
            warnings.append(
                f"Retained {ion_label} sits in a non-Cys coordination pocket ({coord_desc}). "
                "Non-bonded AMBER ZN may loosen or drift over long nanosecond trajectories, and "
                "HIS protonation states (HID/HIE/HIP) are not auto-inferred; consider distance "
                "restraints or a bonded custom_itp topology for critical catalytic sites."
            )
    return warnings


def zn_cys_to_cym_warnings(converted_cym_residues: Sequence[dict[str, str]]) -> list[str]:
    """Build informational warning when ZN-coordinating CYS residues are converted to CYM."""
    if not converted_cym_residues:
        return []
    detail = ", ".join(
        f"CYS->{item['new_resname']} (chain {item['chain'] or '?'}, residue {item['resseq'] or '?'})"
        for item in converted_cym_residues
    )
    return [
        f"Converted {len(converted_cym_residues)} ZN-coordinating CYS residue(s) to deprotonated "
        f"CYM (-1 charge, balanced by genion -neutral): {detail}. Note: protonate_zn_cys covers "
        "CYS coordination only; HIS protonation states (HID/HIE/HIP) are not auto-inferred."
    ]


def hetero_ligand_apo_warnings(dropped_hetero_ligands: Sequence[dict[str, Any]]) -> list[str]:
    """Build the actionable apo-MD warning for stripped co-crystallised ligands."""
    if not dropped_hetero_ligands:
        return []
    detail = "; ".join(
        f"{item['resname']} (chain {item['chain'] or '?'}, residue "
        f"{item['resseq'] or '?'}, {item['heavy_atoms']} heavy atoms)"
        for item in dropped_hetero_ligands
    )
    return [
        "The receptor PDB contained co-crystallized small molecule ligand(s) that were "
        f"stripped for apo (protein-only) MD: {detail}. If complex MD is intended, run "
        "it with the ligand supplied separately via the ligand_sdf input."
    ]


def structural_ion_warnings(dropped_ions: Sequence[dict[str, Any]]) -> list[str]:
    """Build warning when catalytic/structural metal ions are removed during sanitization."""
    if not dropped_ions:
        return []
    total = sum(int(item.get("count") or 0) for item in dropped_ions)
    detail = "; ".join(
        f"{item['resname']} (chain {item['chain'] or '?'}, residue "
        f"{item['resseq'] or '?'}, count {item['count']})"
        for item in dropped_ions
    )
    return [
        f"{total} structural metal ion(s) were removed from the receptor PDB during "
        f"sanitization: {detail}. If these metal ions are catalytically or structurally "
        "required, supply metal-containing parameters via custom_itp or use a prepared "
        "holo topology."
    ]


def cofactor_warnings(dropped_cofactors: Sequence[dict[str, Any]]) -> list[str]:
    """Build warning when receptor cofactors are removed during sanitization."""
    if not dropped_cofactors:
        return []
    detail = "; ".join(
        f"{item['resname']} (chain {item['chain'] or '?'}, residue "
        f"{item['resseq'] or '?'}, {item['heavy_atoms']} heavy atoms)"
        for item in dropped_cofactors
    )
    return [
        "The receptor PDB contained cofactor(s) that were removed during "
        f"sanitization: {detail}. Cofactors require specialized force-field "
        "parameters; if they are required for the simulation, provide a custom "
        "ITP (custom_itp) or a prepared holo topology."
    ]


def energy_interval(output_interval: int) -> int:
    """grompp rounds ``nstenergy`` up to a multiple of ``nstcalcenergy`` (100)."""
    return max(100, ((int(output_interval) + 99) // 100) * 100)


def mdp_text(kind: str, nsteps: int, dt: float, temperature: float, output_interval: int = 500) -> str:
    output_interval = max(1, int(output_interval))
    # grompp rounds nstenergy up to a multiple of nstcalcenergy (default 100),
    # so a non-round output_interval silently produced a different energy
    # sampling interval than the XTC interval.  Write the rounded value
    # explicitly and keep nstcalcenergy at its default: the analysis CSV then
    # aligns energy and trajectory rows by nearest time instead of exact match.
    energy_interval_value = energy_interval(output_interval)
    common = f"""integrator  = md
dt          = {dt}
nsteps      = {nsteps}
nstxout-compressed = {output_interval}
nstcalcenergy = 100
nstenergy   = {energy_interval_value}
cutoff-scheme = Verlet
coulombtype = PME
rcoulomb    = 1.0
rvdw        = 1.0
DispCorr    = EnerPres
constraints = h-bonds
constraint-algorithm = lincs
"""
    if kind == "minim":
        return """integrator = steep
emtol = 1000.0
emstep = 0.01
nsteps = 500
cutoff-scheme = Verlet
coulombtype = PME
rcoulomb = 1.0
rvdw = 1.0
"""
    if kind == "ions":
        return "integrator = steep\nnsteps = 0\n"
    if kind == "nvt":
        return common + f"""tcoupl = V-rescale
tc-grps = System
tau-t = 0.1
ref-t = {temperature}
gen-vel = yes
gen-temp = {temperature}
gen-seed = -1
pcoupl = no
"""
    if kind == "npt":
        return common + f"""tcoupl = V-rescale
tc-grps = System
tau-t = 0.1
ref-t = {temperature}
pcoupl = Parrinello-Rahman
pcoupltype = isotropic
tau-p = 2.0
ref-p = 1.0
compressibility = 4.5e-5
"""
    return common + f"""tcoupl = V-rescale
tc-grps = System
tau-t = 0.1
ref-t = {temperature}
pcoupl = Parrinello-Rahman
pcoupltype = isotropic
tau-p = 2.0
ref-p = 1.0
compressibility = 4.5e-5
"""


def resolve_device(requested: Any, cli_device: str) -> str:
    """Resolve the effective device from user params and the platform CLI.

    The executor passes ``cuda`` when a GPU was allocated (see
    ``kubernetes_job._platform_entrypoint_args``), while the schema exposes
    ``auto|cpu|gpu``.  ``cuda`` therefore means "GPU available": try it, but
    fall back to CPU like ``auto`` instead of silently running CPU-only.
    """
    requested_text = str(requested or "").strip().lower()
    cli_text = str(cli_device or "auto").strip().lower()
    if requested_text in ("cpu", "gpu"):
        return requested_text
    if requested_text == "auto":
        return "auto" if cli_text in ("gpu", "cuda") else "cpu"
    if cli_text == "cpu":
        return "cpu"
    if cli_text in ("gpu", "cuda"):
        return "auto" if cli_text == "cuda" else "gpu"
    return "auto"


def run_mdrun(work: Path, device: str) -> str:
    """Run production mdrun and return the device path that actually succeeded."""
    base = [GMX, "mdrun", "-deffnm", "md", "-ntmpi", "1", "-ntomp", str(max(1, min(8, os.cpu_count() or 1)))]
    if device in ("auto", "gpu", "cuda"):
        try:
            run(base + ["-nb", "gpu", "-pme", "cpu", "-gpu_id", "0"], work)
        except SystemExit as exc:
            if device in ("gpu", "cuda"):
                raise
            print(f"[gromacs] GPU mdrun failed, retrying on CPU: {exc}", flush=True)
            for pattern in ("md.log", "md.edr", "md.trr", "md.xtc", "md.gro", "md.cpt"):
                (work / pattern).unlink(missing_ok=True)
        else:
            return "gpu"
    run(base + ["-nb", "cpu", "-pme", "cpu"], work)
    return "cpu"


def iter_xvg(path: Path) -> Iterator[tuple[float, ...]]:
    """Yield numeric XVG data rows without materialising the whole file.

    A 200 ns run at ``output_interval=1`` can produce an energy table with
    millions of rows; ``parse_xvg`` on such a file would hold every row at once.
    """
    if not path.is_file():
        return
    with path.open("r", encoding="utf-8", errors="ignore") as handle:
        for raw_line in handle:
            line = raw_line.strip()
            if not line or line[0] in ("#", "@"):
                continue
            parts = line.split()
            try:
                yield tuple(float(item) for item in parts)
            except ValueError:
                continue


def parse_xvg(path: Path) -> list[tuple[float, ...]]:
    return list(iter_xvg(path))


def _series_points(path: Path) -> list[tuple[float, float]]:
    """Return sorted ``(time, value)`` points from a two-column XVG."""
    points = [
        (float(row[0]), float(row[1]))
        for row in iter_xvg(path)
        if len(row) >= 2
    ]
    points.sort(key=lambda item: item[0])
    return points


def _nearest_value(points: list[tuple[float, float]], time_value: float) -> float | None:
    """Return the value at the point nearest ``time_value`` (CSV alignment).

    Energy and trajectory outputs can be sampled at different intervals:
    grompp rounds ``nstenergy`` up to a multiple of ``nstcalcenergy`` while the
    XTC interval stays at ``output_interval``.  Exact time-key matching left most
    CSV rows without RMSD/Rg; nearest time keeps every row populated.
    """
    if not points:
        return None
    index = bisect.bisect_left(points, (time_value, float("-inf")))
    best: tuple[float, float] | None = None
    for candidate_index in (index - 1, index):
        if 0 <= candidate_index < len(points):
            candidate = points[candidate_index]
            if best is None or abs(candidate[0] - time_value) < abs(best[0] - time_value):
                best = candidate
    return best[1] if best is not None else None


def xvg_legends(path: Path) -> dict[int, str]:
    legends: dict[int, str] = {}
    if not path.is_file():
        return legends
    for line in path.read_text(encoding="utf-8", errors="ignore").splitlines():
        match = re.match(r'@\s+s(\d+)\s+legend\s+"([^"]+)"', line.strip())
        if match:
            legends[int(match.group(1)) + 1] = match.group(2)
    return legends


# analysis.csv 列名是前端契约（MdResult 按表头取值）：GMX 的 legend 必须映射到
# temperature_k / potential_kj_mol / pressure_bar，否则温度曲线恒为空。
_ENERGY_COLUMN_ALIASES = {
    "temperature": "temperature_k",
    "potential": "potential_kj_mol",
    "pressure": "pressure_bar",
}


def canonical_energy_column(legend: str | None, index: int) -> str:
    text = str(legend or "").strip()
    key = text.lower()
    for alias, canonical in _ENERGY_COLUMN_ALIASES.items():
        if key == alias or key.startswith(alias + " ") or key.startswith(alias + "("):
            return canonical
    return text or f"col{index}"


def write_analysis_csv(work: Path, out_csv: Path, trajectory_name: str = "md.xtc") -> None:
    energy_xvg = work / "energy.xvg"
    run(
        [GMX, "energy", "-f", "md.edr", "-o", "energy.xvg"],
        work,
        stdin_text="Temperature\nPotential\nPressure\n\n",
    )
    legends = xvg_legends(energy_xvg)
    max_col = max(legends.keys() or [0])
    columns = ["time_ps"] + [
        canonical_energy_column(legends.get(index), index)
        for index in range(1, max_col + 1)
    ]

    rmsd_points: list[tuple[float, float]] = []
    try:
        run(
            [GMX, "rms", "-s", "md.tpr", "-f", trajectory_name, "-o", "rmsd.xvg"],
            work,
            stdin_text="Backbone\nBackbone\n",
        )
        rmsd_points = _series_points(work / "rmsd.xvg")
    except SystemExit:
        pass

    # 回转半径是逐帧量（gyrate 的 xvg 第 2 列就是 Rg，单位 nm），
    # 与 analysis.csv 的时间序列天然对齐。
    gyration_points: list[tuple[float, float]] = []
    try:
        run(
            [GMX, "gyrate", "-s", "md.tpr", "-f", trajectory_name, "-o", "gyrate.xvg"],
            work,
            stdin_text="Backbone\n",
        )
        gyration_points = _series_points(work / "gyrate.xvg")
    except SystemExit:
        pass

    with out_csv.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        writer.writerow(columns + ["rmsd_nm", "rg_nm"])
        for row in iter_xvg(energy_xvg):
            time_ps = float(row[0])
            rmsd_value = _nearest_value(rmsd_points, time_ps)
            gyration_value = _nearest_value(gyration_points, time_ps)
            writer.writerow(
                [f"{value:.4f}" if isinstance(value, float) else value for value in row]
                + ["" if rmsd_value is None else rmsd_value,
                   "" if gyration_value is None else gyration_value]
            )


def backbone_residues(pdb: Path) -> list[tuple[str, str, str]]:
    """按 CA 出现顺序返回 (chain, residue_seq, residue_name)。

    ``gmx rmsf -res`` 的横轴是「选中组里的第几个残基」，要和 PDB 里的残基
    顺序对齐才能给出残基名；用 CA 原子做锚点，避免把氢原子或 altloc 算进去。
    """
    residues: list[tuple[str, str, str]] = []
    if not pdb.is_file():
        return residues
    for line in pdb.read_text(encoding="utf-8", errors="ignore").splitlines():
        if not line.startswith("ATOM") or line[12:16].strip() != "CA":
            continue
        key = (line[21:22].strip() or "A", line[22:26].strip(), line[17:20].strip())
        if key not in residues:
            residues.append(key)
    return residues


def write_rmsf_csv(work: Path, out_csv: Path, topology: Path, trajectory_name: str = "md.xtc") -> bool:
    """写逐残基 RMSF 表。RMSF 是「时间平均后的每残基涨落」，

    不是逐帧量，所以它不能塞进 analysis.csv 的时间序列里——这一列过去一直
    是空的，页面上「RMSF」图恒为空白（``docs/26`` H-3）。这里单独出一张表：
    ``residue_seq, residue_name, rmsf_nm``。
    """
    try:
        run(
            [GMX, "rmsf", "-s", "md.tpr", "-f", trajectory_name, "-o", "rmsf.xvg", "-res"],
            work,
            stdin_text="Backbone\n",
        )
    except SystemExit:
        return False
    rows = parse_xvg(work / "rmsf.xvg")
    if not rows:
        return False
    residues = backbone_residues(topology)
    with out_csv.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        writer.writerow(["residue_seq", "residue_name", "rmsf_nm"])
        for index, row in enumerate(rows, start=1):
            try:
                position = int(round(float(row[0])))
            except (TypeError, ValueError):
                position = index
            if 1 <= position <= len(residues):
                chain, residue_seq, residue_name = residues[position - 1]
            else:
                chain, residue_seq, residue_name = "", str(position), ""
            del chain  # 链信息不在表里：残基序号已经能唯一定位（单链 MD）
            writer.writerow([residue_seq, residue_name, f"{row[1]:.4f}"])
    return True


def _stage_ligand_topology_into_work(work: Path, param_lig: Any) -> tuple[str | None, str, str | None]:
    """Copy delivered ligand ITP/posre files into ``work/`` so topol.top resolves them locally."""
    atomtypes_name: str | None = None
    if param_lig.atomtypes_itp is not None and Path(param_lig.atomtypes_itp).is_file():
        target = work / "ligand_atomtypes.itp"
        shutil.copyfile(param_lig.atomtypes_itp, target)
        atomtypes_name = target.name

    ligand_target = work / "ligand.itp"
    shutil.copyfile(param_lig.ligand_itp, ligand_target)

    posre_name: str | None = None
    if param_lig.posre_itp is not None and Path(param_lig.posre_itp).is_file():
        posre_target = work / "posre_ligand.itp"
        shutil.copyfile(param_lig.posre_itp, posre_target)
        posre_name = posre_target.name

    return atomtypes_name, ligand_target.name, posre_name


def _parse_ndx_groups(ndx_path: Path) -> list[str]:
    """Return all ``[ group_name ]`` headers from a GROMACS ``.ndx`` file in order."""
    groups: list[str] = []
    for raw_line in ndx_path.read_text(encoding="utf-8", errors="ignore").splitlines():
        stripped = raw_line.strip()
        if stripped.startswith("[") and stripped.endswith("]"):
            name = stripped[1:-1].strip()
            if name:
                groups.append(name)
    return groups


def _build_pbc_center_index(work: Path, ligand_resname: str) -> tuple[Path | None, str]:
    """Build ``pbc_index.ndx`` with a combined ``Protein | r <ligand_resname>`` group.

    Returns ``(ndx_path, center_group_name)`` on success, or ``(None, "Protein")``
    if ``make_ndx`` fails or the ligand residue is absent from the topology.
    """
    clean_resname = ligand_resname.strip()
    if not clean_resname:
        return None, "Protein"
    ndx_out = work / "pbc_index.ndx"
    try:
        run(
            [GMX, "make_ndx", "-f", "md.tpr", "-o", ndx_out.name],
            work,
            stdin_text=f'"Protein" | r {clean_resname}\nq\n',
        )
        if not ndx_out.is_file():
            print(
                f"[gromacs] PBC custom index not created for {clean_resname}, falling back to Protein centering",
                flush=True,
            )
            return None, "Protein"
        groups = _parse_ndx_groups(ndx_out)
        target_lower = clean_resname.lower()
        for group_name in reversed(groups):
            lower = group_name.lower()
            if (
                "protein" in lower
                and target_lower in lower
                and lower not in {"protein", target_lower}
            ):
                return ndx_out, group_name
        print(
            f"[gromacs] PBC custom index missing combined Protein+{clean_resname} group, "
            "falling back to Protein centering",
            flush=True,
        )
    except (SystemExit, Exception) as exc:  # noqa: BLE001
        print(
            f"[gromacs] PBC custom index failed for {clean_resname}, "
            f"falling back to Protein centering: {exc}",
            flush=True,
        )
    return None, "Protein"


def center_pbc_trajectory(
    work: Path,
    *,
    ligand_resname: str | None = None,
) -> tuple[Path, Path]:
    """Run standard 3-step PBC unwrapping and centering: ``whole -> nojump -> center``.

    Step 1 (``-pbc whole``) repairs molecules broken across periodic boundaries.
    Step 2 (``-pbc nojump``) removes frame-to-frame periodic jumps so multimers and
    bound ligands remain continuously associated.
    Step 3 (``-center`` without ``-pbc mol``) centers the receptor (or combined
    receptor + ligand group for complexes) in the box without re-splitting dimers
    or bound ligands across periodic walls.

    Falls back cleanly to raw ``md.xtc`` / ``md.gro`` if any step fails.
    """
    xtc_whole = work / "md_whole.xtc"
    xtc_nojump = work / "md_nojump.xtc"
    xtc_out = work / "md_pbc.xtc"
    gro_whole = work / "md_whole.gro"
    gro_out = work / "md_pbc.gro"

    ndx_path: Path | None = None
    center_group = "Protein"
    if ligand_resname and ligand_resname.strip():
        ndx_path, center_group = _build_pbc_center_index(work, ligand_resname)

    try:
        # Step 1: make all molecules whole across periodic boundaries.
        run(
            [GMX, "trjconv", "-s", "md.tpr", "-f", "md.xtc", "-o", xtc_whole.name, "-pbc", "whole"],
            work,
            stdin_text="System\n",
        )
        # Step 2: remove periodic jumps across frames.
        run(
            [GMX, "trjconv", "-s", "md.tpr", "-f", xtc_whole.name, "-o", xtc_nojump.name, "-pbc", "nojump"],
            work,
            stdin_text="System\n",
        )
        # Step 3: center without -pbc mol so unwrapped complexes/dimers stay intact.
        xtc_center_cmd = [
            GMX, "trjconv", "-s", "md.tpr", "-f", xtc_nojump.name, "-o", xtc_out.name, "-center",
        ]
        if ndx_path is not None:
            xtc_center_cmd.extend(["-n", ndx_path.name])
        run(xtc_center_cmd, work, stdin_text=f"{center_group}\nSystem\n")

        # Produce matching md_pbc.gro via whole -> center.
        run(
            [GMX, "trjconv", "-s", "md.tpr", "-f", "md.gro", "-o", gro_whole.name, "-pbc", "whole"],
            work,
            stdin_text="System\n",
        )
        gro_center_cmd = [
            GMX, "trjconv", "-s", "md.tpr", "-f", gro_whole.name, "-o", gro_out.name, "-center",
        ]
        if ndx_path is not None:
            gro_center_cmd.extend(["-n", ndx_path.name])
        run(gro_center_cmd, work, stdin_text=f"{center_group}\nSystem\n")

        if xtc_out.is_file() and gro_out.is_file():
            return xtc_out, gro_out
    except (SystemExit, Exception) as exc:  # noqa: BLE001
        print(f"[gromacs] PBC centering skipped, using raw trajectory: {exc}", flush=True)
    finally:
        for tmp_file in (xtc_whole, xtc_nojump, gro_whole):
            try:
                tmp_file.unlink(missing_ok=True)
            except OSError:
                pass
    return work / "md.xtc", work / "md.gro"


def prepare_movie_trajectory(work: Path, source_xtc: Path) -> tuple[Path, bool]:
    """Run ``gmx trjconv -fit rot+trans`` on ``Backbone``/``System`` for smooth 3D playback.

    Returns ``(md_movie_fit.xtc, True)`` on success, or falls back to
    ``(source_xtc, False)`` without aborting the MD run.
    """
    movie_fit_xtc = work / "md_movie_fit.xtc"
    source_arg = source_xtc.name if source_xtc.parent == work else str(source_xtc)
    try:
        run(
            [
                GMX,
                "trjconv",
                "-s",
                "md.tpr",
                "-f",
                source_arg,
                "-o",
                movie_fit_xtc.name,
                "-fit",
                "rot+trans",
            ],
            work,
            stdin_text="Backbone\nSystem\n",
        )
        if movie_fit_xtc.is_file():
            return movie_fit_xtc, True
    except (SystemExit, Exception) as exc:  # noqa: BLE001
        print(
            f"[gromacs] movie rot+trans fit skipped, using {source_xtc.name}: {exc}",
            flush=True,
        )
        try:
            movie_fit_xtc.unlink(missing_ok=True)
        except OSError:
            pass
    return source_xtc, False


def run_interactions_postprocess(
    topology_pdb: Path,
    trajectory_path: Path,
    out_dir: Path,
    *,
    ligand_resname: str = "LIG",
    ligand_template_sdf: Path | None = None,
    stride: int = 1,
    water_resname: str | None = None,
    total_frames: int | None = None,
) -> dict[str, Any]:
    """Run ``interactions_analysis.analyze_trajectory`` and emit ``contacts.csv`` + ``interactions.json``.

    Degrades gracefully if post-processing fails so a completed GROMACS trajectory is preserved.
    """
    try:
        try:
            from interactions_analysis import InteractionConfig, analyze_trajectory
        except ImportError:
            sys.path.insert(0, str(Path(__file__).resolve().parent))
            from interactions_analysis import InteractionConfig, analyze_trajectory

        cfg = InteractionConfig(
            ligand_resname=ligand_resname,
            stride=max(1, int(stride)),
            water_resname=(water_resname or None),
        )
        return analyze_trajectory(
            topology_pdb,
            trajectory_path,
            output_contacts_csv=out_dir / "contacts.csv",
            output_summary_json=out_dir / "interactions.json",
            config=cfg,
            ligand_template_sdf=ligand_template_sdf,
            source_total_frames=total_frames,
        )
    except Exception as exc:  # noqa: BLE001 - never discard a finished MD trajectory
        print(f"[gromacs] interaction postprocess skipped: {exc}", flush=True)
        return {
            "mode": "skipped",
            "engine": "skipped",
            "summary": {"total_interactions": 0},
            "warnings": [f"interaction analysis failed: {exc}"],
        }


_INTEGER_RE = re.compile(r"[+-]?\d+(?:\.0+)?")


def _strict_int(value: Any, *, minimum: int, warnings: list[str], label: str, maximum: int | None = None) -> int | None:
    """Parse one movie setting without ``float()`` (which rounds ``1024.000…01``
    and raises ``OverflowError`` on ``10**400``): bool is rejected, int passes
    through, float must be finite and integral, str must match a strict integer
    pattern, then the range bounds are enforced."""
    if value is None:
        return None
    if isinstance(value, bool):
        warnings.append(f"{label} rejected non-numeric {value!r}")
        return None
    if isinstance(value, int):
        number = value
    elif isinstance(value, float):
        if not (math.isfinite(value) and value.is_integer()):
            warnings.append(f"{label} ignored non-integer {value!r}")
            return None
        number = int(value)
    elif isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        if _INTEGER_RE.fullmatch(text) is None:
            warnings.append(f"{label} ignored invalid {value!r}")
            return None
        try:
            number = int(text.split(".", 1)[0])
        except (ValueError, OverflowError):
            warnings.append(f"{label} ignored out-of-range {value!r}")
            return None
    else:
        warnings.append(f"{label} ignored invalid {value!r}")
        return None
    if number < minimum or (maximum is not None and number > maximum):
        warnings.append(f"{label} out of range: {number} (min {minimum}, max {maximum})")
        return None
    return number


def _movie_file_ready(path: Path, summary: dict[str, Any]) -> bool:
    """True only when the movie was declared written *and* the file is non-empty."""
    if summary.get("written") is not True:
        return False
    try:
        return path.is_file() and path.stat().st_size > 0
    except OSError:
        return False


def _movie_metadata_fields(summary: dict[str, Any]) -> dict[str, Any]:
    """Metadata keys the result page reads; ``movie_time_ps`` is a per-MODEL list."""
    frames = int(summary.get("movie_frames") or 0)
    try:
        times = [float(value) for value in (summary.get("frame_times_ps") or [])]
    except (TypeError, ValueError):
        times = []
    if not all(math.isfinite(value) for value in times):
        times = []
    return {
        "movie_frames": frames,
        "movie_stride": int(summary.get("movie_stride") or 1),
        "movie_desolvated": bool(summary.get("desolvated")),
        "movie_aligned": bool(summary.get("aligned")),
        "movie_time_ps": times if (summary.get("written") and frames and len(times) == frames) else [],
    }


def _empty_movie_summary(warnings: list[str]) -> dict[str, Any]:
    """Neutral movie result used whenever the optional movie cannot be produced."""
    return {
        "written": False, "movie_frames": 0, "total_source_frames": 0, "movie_stride": 1,
        "frame_indices": [], "frame_times_ps": [], "atom_count": 0, "desolvated": False,
        "aligned": False, "conect_count": 0, "size_bytes": 0,
        "warnings": warnings,
    }


def _first_existing_file(candidates: Sequence[Path]) -> Path | None:
    """First readable candidate; callers run this inside the movie guard because
    ``Path.is_file`` can raise ``PermissionError`` on an unreadable parent."""
    for candidate in candidates:
        path = Path(candidate)
        if path.is_file():
            return path
    return None


def _remove_movie_path(path: Path) -> bool:
    """Best-effort removal, including files left unreadable by an earlier attempt."""
    try:
        path.unlink(missing_ok=True)
        return True
    except OSError:
        try:
            os.chmod(path, 0o600)
            path.unlink(missing_ok=True)
            return True
        except OSError:
            return False


def _discard_movie_target(output_dir: Path, warnings: list[str]) -> None:
    """Drop a movie left by an earlier attempt before this run decides anything.

    The uploader publishes ``result.json`` last and treats every file under
    ``output_dir`` as part of the result: a stale movie is either uploaded without
    a reference or, when unreadable, blocks the whole MD result.
    """
    target = Path(output_dir) / "artifacts" / "trajectory_movie.pdb"
    if not _remove_movie_path(target):
        warnings.append(f"stale trajectory movie could not be removed: {target}")


def _publish_movie(
    output_dir: Path, staging_target: Path, movie_summary: dict[str, Any], warnings: list[str],
) -> dict[str, str] | None:
    """Move a validated movie into ``artifacts`` and return its SHA-256 reference.

    The movie is exported outside ``artifacts`` so a hashing or permission failure
    can never leave an unreadable file behind for the output uploader, which
    publishes ``result.json`` last and would otherwise fail on that file.  Any
    failure also clears the final path so a movie from an earlier attempt cannot
    survive without a matching reference.
    """
    target = Path(output_dir) / "artifacts" / "trajectory_movie.pdb"
    if not _movie_file_ready(staging_target, movie_summary):
        if not _remove_movie_path(target):
            warnings.append(f"failed trajectory movie could not be removed: {target}")
        return None
    try:
        digest = sha256_file(staging_target)
        target.parent.mkdir(parents=True, exist_ok=True)
        os.replace(staging_target, target)
    except (Exception, SystemExit) as exc:  # noqa: BLE001 - a broken/missing movie ref must not lose the MD result
        warnings.append(f"trajectory movie reference failed: {exc}")
        if not _remove_movie_path(target):
            warnings.append(f"failed trajectory movie could not be removed: {target}")
        return None
    return {"path": "artifacts/trajectory_movie.pdb", "sha256": digest}


def run_trajectory_movie_postprocess(
    topology_pdb: Path, trajectory_path: Path, out_dir: Path, *,
    ligand_resname: str = "LIG", ligand_template_sdf: Path | None = None,
    ligand_itp_candidates: Sequence[Path] = (), water_resname: str | None = None,
    run_params: dict[str, Any] | None = None,
    topology_gro_candidates: Sequence[Path] = (), superpose: bool = True,
    source_total_frames: int | None = None,
) -> dict[str, Any]:
    """Export ``trajectory_movie.pdb`` isolated from the MD run.  Every movie
    setting is parsed inside this guard (run params -> env -> default) so a bad
    value only records a warning; a finished trajectory is never discarded.
    ``source_total_frames`` lets the exporter stride very long trajectories."""
    warnings: list[str] = []
    try:
        try:
            import trajectory_movie
        except ImportError:
            sys.path.insert(0, str(Path(__file__).resolve().parent))
            import trajectory_movie
        params = run_params if isinstance(run_params, dict) else {}
        movie_target = Path(out_dir) / "trajectory_movie.pdb"
        movie_target.unlink(missing_ok=True)  # drop a stale movie inside the guard
        ligand_itp = _first_existing_file(ligand_itp_candidates)
        topology_gro = _first_existing_file(topology_gro_candidates)

        def _pick(key: str, env: str, minimum: int, maximum: int | None = None) -> int | None:
            found = _strict_int(params.get(key), minimum=minimum, maximum=maximum, warnings=warnings, label=key)
            if found is not None:
                return found
            return _strict_int(os.environ.get(env), minimum=minimum, maximum=maximum, warnings=warnings, label=env)

        max_frames = _pick("movie_max_frames", "MD_MOVIE_MAX_FRAMES",
                           trajectory_movie.MIN_MOVIE_MAX_FRAMES, trajectory_movie.MAX_MOVIE_MAX_FRAMES)
        stride = _pick("movie_stride", "MD_MOVIE_STRIDE", 1)
        max_bytes = _pick("movie_max_bytes", "MD_MOVIE_MAX_BYTES", trajectory_movie.MIN_MOVIE_MAX_BYTES)
        cfg = trajectory_movie.TrajectoryMovieConfig(
            max_frames=trajectory_movie.DEFAULT_MOVIE_MAX_FRAMES if max_frames is None else max_frames,
            stride=stride, max_bytes=trajectory_movie.DEFAULT_MOVIE_MAX_BYTES if max_bytes is None else max_bytes,
            ligand_resname=ligand_resname, water_resname=water_resname, superpose=bool(superpose),
        )
        summary = trajectory_movie.export_desolvated_pdb_movie(
            topology_pdb, trajectory_path, movie_target,
            config=cfg, ligand_template_sdf=ligand_template_sdf, ligand_itp=ligand_itp, topology_gro=topology_gro,
            source_total_frames=source_total_frames,
        )
        summary["warnings"] = [*warnings, *(summary.get("warnings") or [])]
        if summary.get("written") is True and not _movie_file_ready(movie_target, summary):
            summary["written"] = False
            summary["warnings"].append("trajectory movie file missing or empty after export")
        return summary
    except (Exception, SystemExit) as exc:  # noqa: BLE001 - never discard a finished MD trajectory
        print(f"[gromacs] trajectory movie skipped: {exc}", flush=True)
        return _empty_movie_summary([*warnings, f"trajectory movie failed: {exc}"])


def ensure_pdb_elements(
    pdb_path: Path,
    element_symbols: list[str],
    *,
    ligand_resname: str | None = None,
    ligand_elements: list[str] | None = None,
) -> bool:
    """Populate blank PDB columns 77-78 so MDAnalysis/ProLIF see atomic elements."""
    lines = pdb_path.read_text(encoding="utf-8", errors="ignore").splitlines()
    atom_indices = [
        idx for idx, line in enumerate(lines)
        if line[:6].strip() in ("ATOM", "HETATM")
    ]
    if not atom_indices or len(atom_indices) != len(element_symbols):
        return False

    lig_map: dict[int, str] = {}
    if ligand_resname and ligand_elements:
        target = ligand_resname.strip().upper()
        lig_line_indices = [
            idx for idx in atom_indices
            if lines[idx][17:20].strip().upper() == target
        ]
        if len(lig_line_indices) == len(ligand_elements):
            lig_map = dict(zip(lig_line_indices, ligand_elements))

    changed = False
    for pos, line_idx in enumerate(atom_indices):
        line = lines[line_idx]
        existing = line[76:78].strip() if len(line) >= 78 else ""
        sym = (lig_map.get(line_idx) or element_symbols[pos] or "").strip()
        if not sym or sym.upper() == "VS":
            continue
        if not existing or line_idx in lig_map:
            padded = line.ljust(76)[:76]
            formatted_sym = (sym[0].upper() + sym[1:].lower()) if len(sym) > 1 else sym.upper()
            tail = line[78:] if len(line) > 78 else ""
            lines[line_idx] = f"{padded}{formatted_sym:>2}{tail}".rstrip()
            changed = True

    if changed:
        pdb_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return True


def _ligand_elements_from_sdf(template_sdf: Path | None) -> list[str] | None:
    if template_sdf is None or not Path(template_sdf).is_file():
        return None
    try:
        from rdkit import Chem
    except ImportError:
        return None
    mol = Chem.MolFromMolFile(str(template_sdf), removeHs=False, sanitize=False)
    if mol is None:
        return None
    return [atom.GetSymbol().strip() for atom in mol.GetAtoms()]


def _find_sdf_counts_index(lines: Sequence[str]) -> int | None:
    """Locate the CTfile counts line at index 3 (4th line), with small tolerance (3..5)."""
    for index in (3, 4, 5):
        if index < len(lines) and ("V2000" in lines[index] or "V3000" in lines[index]):
            return index
    return None


def _parse_sdf_dimension(lines: Sequence[str]) -> str | None:
    """Read the CTfile 2D/3D dimension code from SDF/MOL header line 2 (index 1)."""
    if len(lines) < 2:
        return None
    header_line = lines[1]
    if len(header_line) >= 22:
        code = header_line[20:22].strip().upper()
        if code in ("2D", "3D"):
            return code
    for token in header_line.upper().split():
        if token in ("2D", "3D"):
            return token
    return None


def _parse_sdf_structure(
    path: Path,
) -> tuple[list[tuple[str, float, float, float]], list[tuple[int, int]], str | None]:
    """Read atoms, bonds, and 2D/3D header flag from the first V2000/V3000 SDF/MOL record."""
    lines = path.read_text(encoding="utf-8", errors="ignore").splitlines()
    dimension = _parse_sdf_dimension(lines)
    counts_index = _find_sdf_counts_index(lines)
    if counts_index is None:
        raise SystemExit(f"cannot find an SDF/MOL counts line in {path}")
    counts_line = lines[counts_index]
    atoms: list[tuple[str, float, float, float]] = []
    bonds: list[tuple[int, int]] = []
    if "V3000" in counts_line:
        in_atom_block = False
        in_bond_block = False
        atom_id_map: dict[int, int] = {}
        for line in lines[counts_index + 1:]:
            stripped = line.strip()
            upper = stripped.upper()
            if upper.startswith("M  V30 BEGIN ATOM"):
                in_atom_block = True
                in_bond_block = False
                continue
            if upper.startswith("M  V30 END ATOM"):
                in_atom_block = False
                continue
            if upper.startswith("M  V30 BEGIN BOND"):
                in_bond_block = True
                in_atom_block = False
                continue
            if upper.startswith("M  V30 END BOND"):
                in_bond_block = False
                break
            if upper.startswith("M  END") or stripped == "$$$$":
                break
            if not upper.startswith("M  V30"):
                continue
            tokens = stripped[6:].split()
            if in_atom_block:
                if len(tokens) < 5 or not tokens[0].isdigit():
                    continue
                atom_id = int(tokens[0])
                symbol = tokens[1].strip("[]")
                x, y, z = (float(value) for value in tokens[2:5])
                atom_id_map[atom_id] = len(atoms)
                atoms.append((symbol, x, y, z))
            elif in_bond_block:
                if len(tokens) < 4 or not tokens[2].isdigit() or not tokens[3].isdigit():
                    continue
                idx1 = atom_id_map.get(int(tokens[2]))
                idx2 = atom_id_map.get(int(tokens[3]))
                if idx1 is not None and idx2 is not None and idx1 != idx2:
                    bonds.append((idx1, idx2))
        return atoms, bonds, dimension

    try:
        atom_count = int(counts_line[0:3])
    except ValueError as exc:
        raise SystemExit(f"cannot parse the atom count in {path}: {counts_line!r}") from exc
    bond_field = counts_line[3:6].strip()
    try:
        bond_count = int(bond_field) if bond_field else 0
    except ValueError:
        bond_count = 0
    for line in lines[counts_index + 1:counts_index + 1 + atom_count]:
        try:
            x = float(line[0:10])
            y = float(line[10:20])
            z = float(line[20:30])
        except (ValueError, IndexError) as exc:
            raise SystemExit(f"cannot parse an SDF/MOL atom line in {path}: {line!r}") from exc
        tokens = line[30:].split()
        symbol = tokens[0] if tokens else ""
        atoms.append((symbol, x, y, z))
    bond_start = counts_index + 1 + atom_count
    for line in lines[bond_start:bond_start + bond_count]:
        try:
            a1 = int(line[0:3]) - 1
            a2 = int(line[3:6]) - 1
        except (ValueError, IndexError):
            continue
        if 0 <= a1 < len(atoms) and 0 <= a2 < len(atoms) and a1 != a2:
            bonds.append((a1, a2))
    return atoms, bonds, dimension


def _parse_sdf_atoms(path: Path) -> list[tuple[str, float, float, float]]:
    """Read atom coordinates from the first V2000/V3000 SDF or MOL record."""
    atoms, _, _ = _parse_sdf_structure(path)
    return atoms


def _parse_mol2_structure(
    path: Path,
) -> tuple[list[tuple[str, float, float, float]], list[tuple[int, int]], str | None]:
    atoms: list[tuple[str, float, float, float]] = []
    bonds: list[tuple[int, int]] = []
    atom_id_map: dict[int, int] = {}
    section = ""
    for line in path.read_text(encoding="utf-8", errors="ignore").splitlines():
        stripped = line.strip()
        if stripped.startswith("@<TRIPOS>"):
            section = stripped.upper()
            continue
        if not stripped:
            continue
        if section == "@<TRIPOS>ATOM":
            parts = stripped.split()
            if len(parts) < 6:
                continue
            try:
                atom_id = int(parts[0])
                x, y, z = (float(value) for value in parts[2:5])
            except ValueError:
                continue
            atom_type = parts[5].split(".")[0]
            symbol = atom_type if atom_type[:1].isalpha() else parts[1]
            atom_id_map[atom_id] = len(atoms)
            atoms.append((symbol, x, y, z))
        elif section == "@<TRIPOS>BOND":
            parts = stripped.split()
            if len(parts) < 3:
                continue
            try:
                idx1 = atom_id_map.get(int(parts[1]))
                idx2 = atom_id_map.get(int(parts[2]))
            except ValueError:
                continue
            if idx1 is not None and idx2 is not None and idx1 != idx2:
                bonds.append((idx1, idx2))
    return atoms, bonds, None


def _parse_mol2_atoms(path: Path) -> list[tuple[str, float, float, float]]:
    atoms, _, _ = _parse_mol2_structure(path)
    return atoms


def _parse_pdb_ligand_structure(
    path: Path,
) -> tuple[list[tuple[str, float, float, float]], list[tuple[int, int]], str | None]:
    atoms: list[tuple[str, float, float, float]] = []
    bonds: list[tuple[int, int]] = []
    serial_map: dict[int, int] = {}
    conect_lines: list[str] = []
    for line in path.read_text(encoding="utf-8", errors="ignore").splitlines():
        record = line[:6].strip()
        if record in ("ATOM", "HETATM"):
            try:
                x = float(line[30:38])
                y = float(line[38:46])
                z = float(line[46:54])
            except (ValueError, IndexError):
                continue
            try:
                serial = int(line[6:11])
            except ValueError:
                serial = None
            if serial is not None:
                serial_map[serial] = len(atoms)
            atoms.append((_pdb_atom_element(line), x, y, z))
        elif record == "CONECT":
            conect_lines.append(line)
    for line in conect_lines:
        fixed_fields = [line[pos:pos + 5].strip() for pos in range(6, min(len(line), 31), 5)]
        tokens = [field for field in fixed_fields if field] if any(fixed_fields) else line[6:].split()
        serials: list[int] = []
        for token in tokens:
            try:
                serials.append(int(token))
            except ValueError:
                continue
        if len(serials) < 2:
            continue
        src = serial_map.get(serials[0])
        if src is None:
            continue
        for neighbor_serial in serials[1:]:
            dst = serial_map.get(neighbor_serial)
            if dst is not None and dst != src:
                bonds.append((src, dst))
    return atoms, bonds, None


def _parse_pdb_ligand_atoms(path: Path) -> list[tuple[str, float, float, float]]:
    atoms, _, _ = _parse_pdb_ligand_structure(path)
    return atoms


def parse_ligand_structure(
    path: Path,
) -> tuple[list[tuple[str, float, float, float]], list[tuple[int, int]], str | None]:
    """Parse ligand atoms, bond graph, and optional CTfile 2D/3D dimension flag."""
    suffix = path.suffix.lower()
    if suffix in (".sdf", ".mol"):
        atoms, bonds, dimension = _parse_sdf_structure(path)
    elif suffix == ".mol2":
        atoms, bonds, dimension = _parse_mol2_structure(path)
    elif suffix == ".pdb":
        atoms, bonds, dimension = _parse_pdb_ligand_structure(path)
    else:
        raise SystemExit(f"unsupported ligand coordinate format: {suffix}")
    if not atoms:
        raise SystemExit(f"ligand file contains no atom coordinates: {path}")
    return atoms, bonds, dimension


def parse_ligand_atoms(path: Path) -> list[tuple[str, float, float, float]]:
    """Parse ligand coordinates in pure Python so the guard works without RDKit."""
    atoms, _, _ = parse_ligand_structure(path)
    return atoms


def parse_ligand_heavy_atoms(path: Path) -> list[tuple[str, float, float, float]]:
    return [atom for atom in parse_ligand_atoms(path) if not _is_hydrogen(atom[0])]


def _connected_components(node_count: int, edges: Sequence[tuple[int, int]]) -> list[list[int]]:
    adjacency: list[list[int]] = [[] for _ in range(node_count)]
    for u, v in edges:
        if 0 <= u < node_count and 0 <= v < node_count and u != v:
            adjacency[u].append(v)
            adjacency[v].append(u)
    visited = [False] * node_count
    components: list[list[int]] = []
    for start in range(node_count):
        if visited[start]:
            continue
        stack = [start]
        visited[start] = True
        component: list[int] = []
        while stack:
            node = stack.pop()
            component.append(node)
            for neighbor in adjacency[node]:
                if not visited[neighbor]:
                    visited[neighbor] = True
                    stack.append(neighbor)
        components.append(sorted(component))
    return components


def _distance_clustered_fragments(
    coordinates: Sequence[tuple[float, float, float]],
    cutoff: float = _DISTANCE_CLUSTER_BOND_CUTOFF_ANGSTROM,
) -> list[list[tuple[float, float, float]]]:
    """Fallback spatial clustering when a ligand file carries no bond records."""
    if not coordinates:
        return []
    cell = float(cutoff)
    cutoff_sq = cell * cell
    grid: dict[tuple[int, int, int], list[int]] = {}
    for index, (x, y, z) in enumerate(coordinates):
        key = (math.floor(x / cell), math.floor(y / cell), math.floor(z / cell))
        grid.setdefault(key, []).append(index)
    edges: list[tuple[int, int]] = []
    for index, (x, y, z) in enumerate(coordinates):
        base = (math.floor(x / cell), math.floor(y / cell), math.floor(z / cell))
        for ox in (-1, 0, 1):
            for oy in (-1, 0, 1):
                for oz in (-1, 0, 1):
                    for other in grid.get((base[0] + ox, base[1] + oy, base[2] + oz), ()):
                        if other <= index:
                            continue
                        ox_, oy_, oz_ = coordinates[other]
                        if (ox_ - x) ** 2 + (oy_ - y) ** 2 + (oz_ - z) ** 2 <= cutoff_sq:
                            edges.append((index, other))
    return [
        [coordinates[idx] for idx in component]
        for component in _connected_components(len(coordinates), edges)
    ]


def extract_ligand_heavy_fragments(
    path: Path,
    atoms: Sequence[tuple[str, float, float, float]],
    bonds: Sequence[tuple[int, int]],
) -> list[list[tuple[float, float, float]]]:
    """Split ligand heavy atoms into connected molecular fragments.

    Uses RDKit ``Chem.GetMolFrags`` when RDKit is importable and bond
    connectivity is present, falls back to pure-Python connected components on
    parsed bonds, and uses spatial distance clustering when bond records are
    absent.
    """
    if bonds:
        frag_index_groups: list[list[int]] | None = None
        if path.suffix.lower() in (".sdf", ".mol"):
            try:
                from rdkit import Chem

                mol = Chem.MolFromMolFile(str(path), removeHs=False, sanitize=False)
                if mol is not None and mol.GetNumAtoms() == len(atoms) and mol.GetNumBonds() > 0:
                    frag_index_groups = [list(group) for group in Chem.GetMolFrags(mol)]
            except Exception:  # noqa: BLE001 - pure-Python fallback is authoritative
                frag_index_groups = None
        if frag_index_groups is None:
            frag_index_groups = _connected_components(len(atoms), bonds)
        fragments: list[list[tuple[float, float, float]]] = []
        for group in frag_index_groups:
            heavy_coords = [
                (atoms[idx][1], atoms[idx][2], atoms[idx][3])
                for idx in group
                if not _is_hydrogen(atoms[idx][0])
            ]
            if heavy_coords:
                fragments.append(heavy_coords)
        return fragments

    heavy_coords = [(x, y, z) for sym, x, y, z in atoms if not _is_hydrogen(sym)]
    return _distance_clustered_fragments(heavy_coords)


def _pdb_heavy_atoms(path: Path) -> list[tuple[float, float, float]]:
    atoms: list[tuple[float, float, float]] = []
    for line in path.read_text(encoding="utf-8", errors="ignore").splitlines():
        if line[:6].strip() != "ATOM":
            continue
        try:
            x = float(line[30:38])
            y = float(line[38:46])
            z = float(line[46:54])
        except (ValueError, IndexError):
            continue
        if not all(math.isfinite(value) for value in (x, y, z)):
            continue
        if _is_hydrogen(_pdb_atom_element(line)):
            continue
        atoms.append((x, y, z))
    return atoms


def validate_ligand_3d(
    heavy_atoms: Sequence[tuple[str, float, float, float]],
    *,
    dimension: str | None = None,
) -> None:
    """Reject empty, degenerate, all-zero and flat 2D ligand conformers."""
    if not heavy_atoms:
        raise SystemExit(
            "ligand has no heavy-atom coordinates; supply a non-empty 3D ligand structure"
        )
    coordinates = [(x, y, z) for _, x, y, z in heavy_atoms]
    if any(not math.isfinite(value) for coordinate in coordinates for value in coordinate):
        raise SystemExit("ligand contains non-finite 3D coordinates")
    if all(abs(value) < 1e-6 for coordinate in coordinates for value in coordinate):
        raise SystemExit(
            "ligand coordinates are all zero; an actual 3D conformer is required"
        )
    xs = [coordinate[0] for coordinate in coordinates]
    ys = [coordinate[1] for coordinate in coordinates]
    zs = [coordinate[2] for coordinate in coordinates]
    x_span, y_span, z_span = max(xs) - min(xs), max(ys) - min(ys), max(zs) - min(zs)
    if len(coordinates) >= 2 and x_span < 1e-3 and y_span < 1e-3 and z_span < 1e-3:
        raise SystemExit("ligand heavy atoms are degenerate (all at the same point)")
    dim = (dimension or "").strip().upper() or None
    if dim == "2D" and z_span < 1e-3:
        raise SystemExit(
            "ligand file is marked as 2D with flat coordinates (all heavy atoms share "
            "the same z); generate a 3D conformer or dock the ligand before running complex MD"
        )
    if len(coordinates) >= 4 and z_span < 1e-3 and max(x_span, y_span) > 1.0:
        if dim == "3D":
            print(
                "[gromacs] NOTE: ligand is planar (z_span < 1e-3 Å) but explicitly declared 3D; "
                "allowing planar 3D conformer.",
                flush=True,
            )
            return
        if all(abs(z) < 1e-6 for _, _, z in coordinates):
            raise SystemExit(
                "ligand coordinates are flat/2D (all heavy atoms have z = 0); "
                "generate a 3D conformer or dock the ligand before running complex MD"
            )


def _exact_min_heavy_atom_distance(
    protein_atoms: Sequence[tuple[float, float, float]],
    ligand_atoms: Sequence[tuple[float, float, float]],
) -> float | None:
    best_squared = math.inf
    for x, y, z in ligand_atoms:
        for px, py, pz in protein_atoms:
            squared = (px - x) ** 2 + (py - y) ** 2 + (pz - z) ** 2
            if squared < best_squared:
                best_squared = squared
    return math.sqrt(best_squared) if best_squared != math.inf else None


def min_heavy_atom_distance(
    protein_atoms: Sequence[tuple[float, float, float]],
    ligand_atoms: Sequence[tuple[float, float, float]],
    cutoff: float = _MAX_LIGAND_RECEPTOR_DISTANCE_ANGSTROM,
) -> float | None:
    """Minimum heavy-atom distance, or ``None`` when nothing is within ``cutoff``.

    The grid is sized to the cutoff, so checking the 27 neighbouring cells still
    finds the true minimum whenever it is <= cutoff and avoids an O(N*M) scan
    over a large receptor.
    """
    if not protein_atoms or not ligand_atoms:
        return None
    cell = float(cutoff)
    grid: dict[tuple[int, int, int], list[tuple[float, float, float]]] = {}
    for x, y, z in protein_atoms:
        key = (math.floor(x / cell), math.floor(y / cell), math.floor(z / cell))
        grid.setdefault(key, []).append((x, y, z))
    best_squared = math.inf
    for x, y, z in ligand_atoms:
        base = (math.floor(x / cell), math.floor(y / cell), math.floor(z / cell))
        for offset_x in (-1, 0, 1):
            for offset_y in (-1, 0, 1):
                for offset_z in (-1, 0, 1):
                    for px, py, pz in grid.get(
                        (base[0] + offset_x, base[1] + offset_y, base[2] + offset_z), ()
                    ):
                        squared = (px - x) ** 2 + (py - y) ** 2 + (pz - z) ** 2
                        if squared < best_squared:
                            best_squared = squared
    return math.sqrt(best_squared) if best_squared != math.inf else None


def check_receptor_ligand_geometry(protein_pdb: Path, ligand_path: Path) -> dict[str, Any]:
    """Fail fast when a supplied ligand (or any of its fragments) cannot form a sensible complex pose."""
    protein_atoms = _pdb_heavy_atoms(protein_pdb)
    if not protein_atoms:
        raise SystemExit(f"receptor PDB has no heavy ATOM coordinates: {protein_pdb}")
    all_atoms, bonds, dimension = parse_ligand_structure(ligand_path)
    ligand_atoms = [atom for atom in all_atoms if not _is_hydrogen(atom[0])]
    validate_ligand_3d(ligand_atoms, dimension=dimension)
    fragments = extract_ligand_heavy_fragments(ligand_path, all_atoms, bonds)
    if not fragments:
        raise SystemExit(
            "ligand has no heavy-atom coordinates; supply a non-empty 3D ligand structure"
        )

    raw_distances: list[float | None] = [
        min_heavy_atom_distance(protein_atoms, frag_coords)
        for frag_coords in fragments
    ]
    fragment_distances: list[float] = []
    for frag_index, (frag_coords, frag_distance) in enumerate(
        zip(fragments, raw_distances), start=1
    ):
        if frag_distance is None or frag_distance > _MAX_LIGAND_RECEPTOR_DISTANCE_ANGSTROM:
            exact = (
                _exact_min_heavy_atom_distance(protein_atoms, frag_coords)
                if frag_distance is None
                else frag_distance
            )
            observed = (
                "no receptor heavy atom within "
                f"{_MAX_LIGAND_RECEPTOR_DISTANCE_ANGSTROM:.1f} Å"
                if exact is None
                else f"{exact:.3f} Å"
            )
            frag_label = (
                f"ligand fragment {frag_index}/{len(fragments)}"
                if len(fragments) > 1
                else "ligand"
            )
            summary_suffix = ""
            if len(fragments) > 1:
                all_exact = [
                    round(
                        d if d is not None else (_exact_min_heavy_atom_distance(protein_atoms, fc) or math.inf),
                        3,
                    )
                    for fc, d in zip(fragments, raw_distances)
                ]
                summary_suffix = f"; fragment distances: {all_exact} Å"
            raise SystemExit(
                f"{frag_label} is not positioned in the receptor binding pocket "
                f"(minimum heavy-atom distance {observed}; limit "
                f"{_MAX_LIGAND_RECEPTOR_DISTANCE_ANGSTROM:.1f} Å{summary_suffix}). "
                "The ligand may be an undocked free conformer: run molecular docking "
                "first or verify the complex coordinates."
            )
        if frag_distance < _MIN_LIGAND_RECEPTOR_DISTANCE_ANGSTROM:
            frag_label = (
                f"ligand fragment {frag_index}/{len(fragments)}"
                if len(fragments) > 1
                else "ligand"
            )
            raise SystemExit(
                f"{frag_label} and receptor heavy atoms overlap (minimum distance "
                f"{frag_distance:.3f} Å < {_MIN_LIGAND_RECEPTOR_DISTANCE_ANGSTROM:.1f} Å); "
                "check for a severe steric clash in the complex coordinates."
            )
        fragment_distances.append(round(frag_distance, 3))

    return {
        "min_distance_angstrom": min(fragment_distances),
        "fragment_min_distances_angstrom": fragment_distances,
        "ligand_heavy_atoms": len(ligand_atoms),
        "receptor_heavy_atoms": len(protein_atoms),
    }


def evaluate_input_guards(
    clean_pdb: Path,
    sanitize_summary: dict[str, Any],
    *,
    ligand_sdf: Path | None = None,
    custom_itp: Path | None = None,
    custom_prm: Path | None = None,
    custom_gro: Path | None = None,
    custom_zip: Path | None = None,
    force_field: str | None = None,
    keep_structural_ions: bool = False,
    protonate_zn_cys: bool = False,
    pre_warnings: Sequence[str] = (),
) -> dict[str, Any]:
    """Apply HETATM/ion/cofactor warnings, custom ITP ion conflict checks, and geometry pre-check."""
    dropped = list(sanitize_summary.get("dropped_hetero_ligands") or [])
    dropped_ions = list(sanitize_summary.get("dropped_ions") or [])
    dropped_cofactors = list(sanitize_summary.get("dropped_cofactors") or [])
    retained_ions = list(sanitize_summary.get("retained_ions") or [])
    custom_topology = any(
        item is not None for item in (custom_itp, custom_prm, custom_gro, custom_zip)
    )
    has_ligand = ligand_sdf is not None or custom_topology

    if retained_ions and (custom_itp is not None or custom_zip is not None):
        itp_sources = [p for p in (custom_itp, custom_zip) if p is not None]
        custom_moltypes = _extract_itp_moleculetypes(itp_sources)
        retained_names = {
            str(ion.get("resname") or "").upper()
            for ion in retained_ions
            if ion.get("resname")
        }
        conflicts = sorted(retained_names & custom_moltypes)
        if conflicts:
            conflict_list = ", ".join(conflicts)
            raise SystemExit(
                f"duplicate [ moleculetype ] conflict between retained structural ion(s) "
                f"({conflict_list}) from AMBER ions.itp and provided custom_itp/custom_zip. "
                "Disable keep_structural_ions or remove the duplicate ion moleculetype "
                "definition from custom_itp before running GROMACS."
            )

    warnings: list[str] = list(pre_warnings)
    effective_keep_structural_ions = bool(keep_structural_ions)
    if (
        force_field is not None
        and keep_structural_ions
        and not str(force_field).strip().lower().startswith("amber")
    ):
        effective_keep_structural_ions = False
        if not pre_warnings:
            _, _, ff_warnings = resolve_structural_ion_options(
                force_field,
                keep_structural_ions=keep_structural_ions,
                protonate_zn_cys=protonate_zn_cys,
            )
            warnings.extend(ff_warnings)
    if effective_keep_structural_ions and not retained_ions:
        warnings.append(
            "INFO: keep_structural_ions=true was requested, but no AMBER-retainable "
            "structural ions (CA/MG/ZN) were found in the input PDB; running without "
            "retained structural ions."
        )
    if not has_ligand:
        warnings.extend(hetero_ligand_apo_warnings(dropped))
    if not custom_topology:
        warnings.extend(structural_ion_warnings(dropped_ions))
        warnings.extend(cofactor_warnings(dropped_cofactors))
    warnings.extend(retained_ion_warnings(retained_ions, protonate_zn_cys=protonate_zn_cys))
    for warning in warnings:
        if warning.startswith("INFO:"):
            print(f"[gromacs] {warning}", flush=True)
        else:
            print(f"[gromacs] WARNING: {warning}", flush=True)

    min_distance = None
    fragment_min_distances: list[float] | None = None
    if ligand_sdf is not None and not custom_topology:
        progress(3, "validate ligand-receptor geometry")
        geometry = check_receptor_ligand_geometry(clean_pdb, ligand_sdf)
        min_distance = geometry["min_distance_angstrom"]
        fragment_min_distances = geometry["fragment_min_distances_angstrom"]
        print(
            "[gromacs] ligand-receptor minimum heavy-atom distance: "
            f"{min_distance} Å (fragments: {fragment_min_distances})",
            flush=True,
        )
    return {
        "warnings": warnings,
        "dropped_hetero_ligands": dropped,
        "dropped_ions": dropped_ions,
        "dropped_cofactors": dropped_cofactors,
        "retained_ions": retained_ions,
        "ligand_receptor_min_distance_angstrom": min_distance,
        "ligand_fragment_min_distances_angstrom": fragment_min_distances,
    }


def run_pipeline(
    protein: Path,
    work: Path,
    *,
    force_field: str,
    water_model: str,
    box_distance: float,
    nsteps: int,
    dt: float,
    temperature: float,
    device: str,
    output_interval: int = 500,
    ligand_sdf: Path | None = None,
    custom_itp: Path | None = None,
    custom_prm: Path | None = None,
    custom_gro: Path | None = None,
    custom_zip: Path | None = None,
    ligand_config: Any | None = None,
    keep_structural_ions: bool = False,
    protonate_zn_cys: bool = False,
) -> dict[str, Any]:
    has_ligand_inputs = any(item is not None for item in (ligand_sdf, custom_itp, custom_zip))
    prep_cfg: Any | None = None
    if has_ligand_inputs:
        try:
            from ligand_parameterizer import LigandPrepConfig, resolve_ligand_mode, validate_force_field_for_gaff2
        except ImportError:
            sys.path.insert(0, str(Path(__file__).resolve().parent))
            from ligand_parameterizer import LigandPrepConfig, resolve_ligand_mode, validate_force_field_for_gaff2
        prep_cfg = ligand_config if ligand_config is not None else LigandPrepConfig()
        # GAFF2 ligand parameters carry AMBER atom types and 1-4 scaling. Reject charmm36 (and
        # every other non-AMBER protein force field) before pdb2gmx writes an unusable topology.
        if resolve_ligand_mode(getattr(prep_cfg, "mode", "auto"), ligand_sdf=ligand_sdf,
                               custom_itp=custom_itp, custom_zip=custom_zip) == "gaff2_acpype":
            validate_force_field_for_gaff2(force_field)

    effective_keep_ions, effective_protonate_cys, ion_opt_warnings = resolve_structural_ion_options(
        force_field,
        keep_structural_ions=keep_structural_ions,
        protonate_zn_cys=protonate_zn_cys,
    )

    clean = work / "protein_clean.pdb"
    sanitize_summary = sanitize_pdb(protein, clean, keep_structural_ions=effective_keep_ions)
    guards = evaluate_input_guards(
        clean,
        sanitize_summary,
        ligand_sdf=ligand_sdf,
        custom_itp=custom_itp,
        custom_prm=custom_prm,
        custom_gro=custom_gro,
        custom_zip=custom_zip,
        force_field=force_field,
        keep_structural_ions=effective_keep_ions,
        protonate_zn_cys=effective_protonate_cys,
        pre_warnings=ion_opt_warnings,
    )

    converted_cym_residues: list[dict[str, str]] = []
    if effective_keep_ions and effective_protonate_cys and guards["retained_ions"]:
        converted_cym_residues = apply_zn_cys_to_cym(clean, guards["retained_ions"])
        for warning in zn_cys_to_cym_warnings(converted_cym_residues):
            guards["warnings"].append(warning)
            print(f"[gromacs] WARNING: {warning}", flush=True)

    progress(5, "pdb2gmx")
    # Keep -ignh so pdb2gmx rebuilds hydrogens cleanly (including deprotonated CYM
    # residues when protonate_zn_cys is active) without stale PDB H conflicts.
    run([GMX, "pdb2gmx", "-f", str(clean), "-o", "processed.gro", "-water", water_model,
         "-ff", force_field, "-ignh"], work)

    param_lig = None
    start_gro = "processed.gro"
    if has_ligand_inputs:
        progress(10, "parameterize ligand")
        try:
            from ligand_parameterizer import (
                merge_gro_files,
                parameterize_ligand,
                patch_topol_top,
            )
        except ImportError:
            sys.path.insert(0, str(Path(__file__).resolve().parent))
            from ligand_parameterizer import (
                merge_gro_files,
                parameterize_ligand,
                patch_topol_top,
            )

        param_lig = parameterize_ligand(
            work / "ligand_prep",
            config=prep_cfg,
            ligand_sdf=ligand_sdf,
            custom_itp=custom_itp,
            custom_prm=custom_prm,
            custom_gro=custom_gro,
            custom_zip=custom_zip,
        )
        atomtypes_name, ligand_itp_name, posre_name = _stage_ligand_topology_into_work(work, param_lig)
        merge_gro_files(work / "processed.gro", param_lig.ligand_gro, work / "complex.gro")
        patch_topol_top(
            work / "topol.top",
            ligand_itp_name=ligand_itp_name,
            moleculetype_name=param_lig.moleculetype or param_lig.ligand_resname,
            atomtypes_itp_name=atomtypes_name,
            posre_itp_name=posre_name,
            ligand_count=1,
        )
        start_gro = "complex.gro"

    progress(15, "editconf")
    run([GMX, "editconf", "-f", start_gro, "-o", "boxed.gro", "-c", "-d", str(box_distance), "-bt", "cubic"], work)
    progress(20, "solvate")
    run([GMX, "solvate", "-cp", "boxed.gro", "-cs", "spc216.gro", "-o", "solvated.gro", "-p", "topol.top"], work)

    (work / "ions.mdp").write_text(mdp_text("ions", 0, dt, temperature), encoding="utf-8")
    progress(28, "genion")
    run([GMX, "grompp", "-f", "ions.mdp", "-c", "solvated.gro", "-p", "topol.top", "-o", "ions.tpr", "-maxwarn", "2"], work)
    # Keep -pname NA -nname CL -neutral so bulk counterions balance the total net
    # charge, including retained +2 structural ions (CA/MG/ZN) and -1 CYM residues.
    run([GMX, "genion", "-s", "ions.tpr", "-o", "ionized.gro", "-p", "topol.top",
         "-pname", "NA", "-nname", "CL", "-neutral"], work, stdin_text="SOL\n")

    (work / "minim.mdp").write_text(mdp_text("minim", 0, dt, temperature), encoding="utf-8")
    progress(35, "energy-minimisation")
    run([GMX, "grompp", "-f", "minim.mdp", "-c", "ionized.gro", "-p", "topol.top", "-o", "em.tpr", "-maxwarn", "2"], work)
    run([GMX, "mdrun", "-deffnm", "em", "-ntmpi", "1", "-ntomp", str(max(1, min(8, os.cpu_count() or 1)))], work)

    (work / "nvt.mdp").write_text(mdp_text("nvt", 500, dt, temperature), encoding="utf-8")
    progress(45, "NVT equilibration")
    run([GMX, "grompp", "-f", "nvt.mdp", "-c", "em.gro", "-r", "em.gro", "-p", "topol.top", "-o", "nvt.tpr", "-maxwarn", "2"], work)
    run([GMX, "mdrun", "-deffnm", "nvt", "-ntmpi", "1", "-ntomp", str(max(1, min(8, os.cpu_count() or 1)))], work)

    (work / "npt.mdp").write_text(mdp_text("npt", 500, dt, temperature), encoding="utf-8")
    progress(55, "NPT equilibration")
    run([GMX, "grompp", "-f", "npt.mdp", "-c", "nvt.gro", "-r", "nvt.gro", "-t", "nvt.cpt", "-p", "topol.top", "-o", "npt.tpr", "-maxwarn", "2"], work)
    run([GMX, "mdrun", "-deffnm", "npt", "-ntmpi", "1", "-ntomp", str(max(1, min(8, os.cpu_count() or 1)))], work)

    (work / "md.mdp").write_text(
        mdp_text("md", nsteps, dt, temperature, output_interval), encoding="utf-8"
    )
    progress(65, f"production MD ({nsteps} steps)")
    run([GMX, "grompp", "-f", "md.mdp", "-c", "npt.gro", "-t", "npt.cpt", "-p", "topol.top", "-o", "md.tpr", "-maxwarn", "2"], work)
    actual_device = run_mdrun(work, device)

    progress(86, "convert trajectory")
    xtc_path, gro_path = center_pbc_trajectory(
        work,
        ligand_resname=param_lig.ligand_resname if param_lig is not None else None,
    )
    pbc_mode = "whole_nojump_center" if xtc_path.name == "md_pbc.xtc" else "raw"
    # GROMACS trjconv 不直接写 DCD；用 mdtraj 把 XTC 转为标准 DCD。
    # 200 ns 轨迹可达上百 GB / 二十万帧，禁止 md.load() 整文件入内存：
    # 分块 iterload 顺序写出，峰值内存只与 chunk 大小有关。
    import mdtraj as _mdtraj
    from mdtraj.formats import DCDTrajectoryFile
    from mdtraj.utils import in_units_of

    # MDTraj 1.10.3 signature: load_frame(filename, index, top=None).
    _topology = _mdtraj.load_frame(
        str(xtc_path), index=0, top=str(gro_path)
    ).topology
    check_disk_budget(
        work,
        estimate_dcd_bytes(_topology.n_atoms, nsteps // output_interval + 1),
        "trajectory conversion",
    )
    with DCDTrajectoryFile(str(work / "trajectory.dcd"), "w") as _dcd:
        for _chunk in _mdtraj.iterload(str(xtc_path), top=str(gro_path), chunk=100):
            # Trajectory coordinates are in nm, while the low-level DCD writer
            # expects angstroms.  Trajectory.save_dcd() performs this conversion
            # via in_units_of(); writing the arrays directly would shrink the
            # coordinates and box by 10x.
            _cell_lengths = _chunk.unitcell_lengths
            if _cell_lengths is not None:
                _cell_lengths = in_units_of(
                    _cell_lengths,
                    _mdtraj.Trajectory._distance_unit,
                    _dcd.distance_unit,
                )
            _dcd.write(
                xyz=in_units_of(
                    _chunk.xyz,
                    _mdtraj.Trajectory._distance_unit,
                    _dcd.distance_unit,
                ),
                cell_lengths=_cell_lengths,
                cell_angles=_chunk.unitcell_angles,
            )
    run([GMX, "trjconv", "-s", "md.tpr", "-f", gro_path.name, "-o", "topology.pdb"], work, stdin_text="0\n")
    _elements = [
        str(getattr(getattr(atom, "element", None), "symbol", "") or "")
        for atom in _topology.atoms
    ]
    ensure_pdb_elements(
        work / "topology.pdb",
        _elements,
        ligand_resname=param_lig.ligand_resname if param_lig is not None else None,
        ligand_elements=_ligand_elements_from_sdf(param_lig.template_sdf if param_lig is not None else None),
    )
    return {
        "duration_ns": nsteps * dt / 1000.0,
        "trajectory_xtc": str(xtc_path),
        "trajectory_gro": str(gro_path),
        "pbc_mode": pbc_mode,
        "device": actual_device,
        "ligand": param_lig,
        "warnings": guards["warnings"],
        "dropped_hetero_ligands": guards["dropped_hetero_ligands"],
        "dropped_ions": guards["dropped_ions"],
        "dropped_cofactors": guards["dropped_cofactors"],
        "keep_structural_ions": effective_keep_ions,
        "protonate_zn_cys": effective_protonate_cys,
        "retained_ions": guards["retained_ions"],
        "converted_cym_residues": converted_cym_residues,
        "ligand_receptor_min_distance_angstrom": guards[
            "ligand_receptor_min_distance_angstrom"
        ],
        "ligand_fragment_min_distances_angstrom": guards[
            "ligand_fragment_min_distances_angstrom"
        ],
    }


def check_trajectory_frames(nsteps: int, output_interval: int) -> None:
    """Reject output settings that would write an unbounded number of frames.

    ``nsteps`` is validated here rather than only by the JSON schema: a negative
    value is GROMACS' "run until stopped" setting, and ``-1 // interval + 1`` is
    ``0``, so it would silently slip past the frame cap.  ``output_interval`` and
    the rounded-up ``nstenergy`` must also fit GROMACS' 32-bit mdp integers,
    otherwise grompp wraps them and the frame estimate stops matching reality.
    """
    if nsteps < 0:
        raise SystemExit(f"nsteps must be >= 0, got {nsteps}")
    if not 1 <= output_interval <= INT32_MAX:
        raise SystemExit(
            f"output_interval must be within 1..{INT32_MAX}, got {output_interval}"
        )
    rounded_energy_interval = energy_interval(output_interval)
    if rounded_energy_interval > INT32_MAX:
        raise SystemExit(
            f"output_interval={output_interval} rounds nstenergy up to "
            f"{rounded_energy_interval}, beyond the GROMACS 32-bit limit {INT32_MAX}"
        )
    expected_frames = nsteps // output_interval + 1
    if expected_frames <= MAX_EXPECTED_FRAMES:
        return
    # floor(nsteps / limit) + 1 is the smallest interval that keeps
    # floor(nsteps / interval) + 1 <= limit; ceil(nsteps / (limit - 1)) can
    # overstate it (499999 steps need 2, not 3).
    minimum_interval = nsteps // MAX_EXPECTED_FRAMES + 1
    hint = (
        f"increase output_interval to at least {minimum_interval}"
        if minimum_interval <= INT32_MAX
        else f"nsteps={nsteps} is too large for any valid output_interval"
    )
    raise SystemExit(
        f"output_interval={output_interval} would write {expected_frames} trajectory "
        f"frames (limit {MAX_EXPECTED_FRAMES}); {hint}"
    )


def estimate_dcd_bytes(atom_count: int, frames: int) -> int:
    """Upper-bound the DCD size for the disk budget check."""
    if atom_count <= 0 or frames <= 0:
        return DCD_HEADER_BYTES
    return DCD_HEADER_BYTES + frames * (DCD_BYTES_PER_ATOM * atom_count + DCD_FRAME_OVERHEAD_BYTES)


def check_disk_budget(directory: Path, required_bytes: int, label: str) -> None:
    """Fail before writing a trajectory that cannot fit on the volume.

    A 200 ns complex can produce a ~100 GiB DCD; discovering that at 99% of the
    conversion fills the node disk and can evict unrelated workloads, so this
    checks the tool's own volume while the run is still cheap to fail.
    """
    try:
        free_bytes = shutil.disk_usage(directory).free
    except OSError as exc:
        print(f"[gromacs] disk budget check skipped for {label}: {exc}", flush=True)
        return
    if required_bytes <= free_bytes:
        return
    raise SystemExit(
        f"insufficient disk for {label}: need about {required_bytes} bytes, "
        f"only {free_bytes} bytes free in {directory}"
    )


def publish_file(source: Path, target: Path) -> None:
    """Move within one filesystem, otherwise copy after checking target space.

    The work directory normally sits under the output directory, so ``os.replace``
    avoids a second full copy of a long-run DCD; when they really are separate
    mounts the copy is preceded by a free-space check.
    """
    try:
        os.replace(source, target)
        return
    except OSError:
        pass
    check_disk_budget(target.parent, source.stat().st_size, f"copy of {source.name}")
    shutil.copyfile(source, target)


def _int_param(params: dict[str, Any], key: str, default: int) -> int:
    """Only a missing/empty value falls back to the default, so an explicit 0
    (``nsteps=0`` is a valid GROMACS run) is not silently replaced."""
    raw = params.get(key)
    if raw is None or raw == "":
        return default
    return int(raw)


def _bool_param(params: dict[str, Any], key: str, default: bool = False) -> bool:
    """Parse boolean run parameters safely (handling JSON bools and string flags)."""
    raw = params.get(key)
    if raw is None or raw == "":
        return default
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, (int, float)):
        return bool(raw)
    if isinstance(raw, str):
        low = raw.strip().lower()
        if low in ("true", "1", "yes", "on"):
            return True
        if low in ("false", "0", "no", "off"):
            return False
    return default


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--task-id", default="unknown")
    parser.add_argument("--input-dir", required=True)
    parser.add_argument("--output-dir", required=True)
    parser.add_argument("--params-json", required=True)
    parser.add_argument("--work-dir", default="")
    parser.add_argument("--device", default="auto")
    args = parser.parse_args()

    input_dir = Path(args.input_dir).resolve()
    output_dir = Path(args.output_dir).resolve()
    work = Path(args.work_dir or (output_dir / "work")).resolve()
    work.mkdir(parents=True, exist_ok=True)
    (output_dir / "artifacts").mkdir(parents=True, exist_ok=True)
    work = work / "md"

    params = json.loads(Path(args.params_json).read_text(encoding="utf-8"))
    slots = collect_input_slots(input_dir, params)
    run_params = params.get("params") or params.get("parameters") or {}
    force_field = str(run_params.get("force_field") or "amber99sb-ildn")
    water_model = str(run_params.get("water_model") or "tip3p")
    box_distance = float(run_params.get("box_distance") or 1.0)
    nsteps = _int_param(run_params, "nsteps", 2500)
    dt = float(run_params.get("dt") or 0.002)
    temperature = float(run_params.get("temperature") or 300.0)
    output_interval = _int_param(run_params, "output_interval", 500)
    check_trajectory_frames(nsteps, output_interval)
    # GROMACS writes frame 0 and then one frame per output_interval steps.
    expected_frames = nsteps // output_interval + 1
    effective_device = resolve_device(run_params.get("device"), args.device)

    ligand_mode = str(run_params.get("ligand_mode") or "auto")
    ligand_resname = str(run_params.get("ligand_resname") or "LIG").strip().upper() or "LIG"
    charge_method = str(run_params.get("charge_method") or "bcc").strip().lower() or "bcc"
    raw_charge = run_params.get("net_charge")
    net_charge = int(raw_charge) if raw_charge not in (None, "") else None
    analysis_stride = max(1, int(run_params.get("analysis_stride") or 1))
    water_resname = str(run_params.get("water_resname") or "").strip() or None
    keep_structural_ions = _bool_param(run_params, "keep_structural_ions", False)
    protonate_zn_cys = _bool_param(run_params, "protonate_zn_cys", False)

    protein = pick_protein(slots, input_dir)
    ligand_inputs = pick_ligand_inputs(slots, input_dir, protein)

    ligand_config = None
    if any(ligand_inputs.values()):
        try:
            from ligand_parameterizer import LigandPrepConfig
        except ImportError:
            sys.path.insert(0, str(Path(__file__).resolve().parent))
            from ligand_parameterizer import LigandPrepConfig
        ligand_config = LigandPrepConfig(
            mode=ligand_mode,
            ligand_resname=ligand_resname,
            net_charge=net_charge,
            charge_method=charge_method,
            amber_root=os.environ.get("AMBER_ROOT", "/opt/amber"),
        )

    work.mkdir(parents=True, exist_ok=True)
    progress(1, "prepare")
    info = run_pipeline(
        protein,
        work,
        force_field=force_field,
        water_model=water_model,
        box_distance=box_distance,
        nsteps=nsteps,
        dt=dt,
        temperature=temperature,
        device=effective_device,
        output_interval=output_interval,
        ligand_sdf=ligand_inputs["ligand_sdf"],
        custom_itp=ligand_inputs["custom_itp"],
        custom_prm=ligand_inputs["custom_prm"],
        custom_gro=ligand_inputs["custom_gro"],
        custom_zip=ligand_inputs["custom_zip"],
        ligand_config=ligand_config,
        keep_structural_ions=keep_structural_ions,
        protonate_zn_cys=protonate_zn_cys,
    )

    out = output_dir / "artifacts"
    shutil.copyfile(work / "topology.pdb", out / "topology.pdb")
    # Long runs produce a DCD of tens of GiB; avoid a second full copy when the
    # work and output directories share a filesystem.
    publish_file(work / "trajectory.dcd", out / "trajectory.dcd")
    xtc_path = Path(info.get("trajectory_xtc") or (work / "md.xtc"))
    traj_rel_name = xtc_path.name if xtc_path.parent == work else "md.xtc"
    write_analysis_csv(work, out / "analysis.csv", trajectory_name=traj_rel_name)
    rmsf_written = write_rmsf_csv(work, out / "rmsf.csv", work / "topology.pdb", trajectory_name=traj_rel_name)

    progress(94, "interaction analysis")
    param_lig = info.get("ligand")
    effective_resname = param_lig.ligand_resname if param_lig is not None else ligand_resname
    interaction_summary = run_interactions_postprocess(
        work / "topology.pdb",
        xtc_path,
        out,
        ligand_resname=effective_resname,
        ligand_template_sdf=param_lig.template_sdf if param_lig is not None else None,
        stride=analysis_stride,
        water_resname=water_resname,
        total_frames=expected_frames,
    )

    progress(96, "trajectory movie")
    # Reuse only the ITP this task actually produced; never a stale file left in work/.
    # File probes stay inside run_trajectory_movie_postprocess so a permission error
    # cannot abort a finished MD result before result.json is written.
    ligand_itp_candidates: list[Path] = []
    if param_lig is not None:
        ligand_itp_candidates = [work / "ligand.itp", Path(getattr(param_lig, "ligand_itp", "") or "")]
    gro_path = Path(info.get("trajectory_gro") or (work / "md.gro"))
    movie_warnings: list[str] = []
    movie_summary = _empty_movie_summary(movie_warnings)
    movie_ref: dict[str, str] | None = None
    movie_rot_trans_fit = False
    # A retry can find the previous attempt's movie under artifacts. Drop it before
    # any early exit (e.g. a failing mkdtemp) so an unreferenced or unreadable file
    # can never block the uploader from publishing this run's result.json.
    _discard_movie_target(output_dir, movie_warnings)
    # Export outside output_dir: a movie that cannot be hashed/moved must leave
    # nothing behind that the output uploader would try (and fail) to upload.
    try:
        staging_dir = Path(tempfile.mkdtemp(prefix=".trajectory-movie-", dir=str(output_dir.parent)))
    except OSError as exc:
        movie_warnings.append(f"trajectory movie failed: {exc}")
    else:
        movie_xtc_path = xtc_path
        try:
            movie_xtc_path, movie_rot_trans_fit = prepare_movie_trajectory(work, xtc_path)
            movie_summary = run_trajectory_movie_postprocess(
                work / "topology.pdb",
                movie_xtc_path,
                staging_dir,
                ligand_resname=effective_resname,
                ligand_template_sdf=param_lig.template_sdf if param_lig is not None else None,
                ligand_itp_candidates=ligand_itp_candidates,
                water_resname=water_resname,
                run_params=run_params,
                topology_gro_candidates=[gro_path],
                source_total_frames=expected_frames,
            )
            # Keep the stale-file diagnostics collected before the export: overwriting
            # them would silently drop a warning this run already decided to record.
            movie_warnings = [*movie_warnings, *(movie_summary.get("warnings") or [])]
            movie_ref = _publish_movie(
                output_dir, staging_dir / "trajectory_movie.pdb", movie_summary, movie_warnings,
            )
        finally:
            if movie_rot_trans_fit and movie_xtc_path != xtc_path:
                try:
                    movie_xtc_path.unlink(missing_ok=True)
                except OSError:
                    pass
            shutil.rmtree(staging_dir, ignore_errors=True)
    effective_movie_summary = (
        movie_summary
        if movie_ref is not None
        else {
            **movie_summary,
            "written": False,
            "movie_frames": 0,
            "movie_stride": 1,
            "desolvated": False,
            "aligned": False,
            "frame_times_ps": [],
        }
    )

    input_warnings = list(info.get("warnings") or [])
    dropped_hetero_ligands = list(info.get("dropped_hetero_ligands") or [])
    dropped_ions = list(info.get("dropped_ions") or [])
    dropped_cofactors = list(info.get("dropped_cofactors") or [])
    effective_keep_ions = bool(info.get("keep_structural_ions", keep_structural_ions))
    effective_protonate_cys = bool(info.get("protonate_zn_cys", protonate_zn_cys))
    retained_ions = list(info.get("retained_ions") or [])
    converted_cym_residues = list(info.get("converted_cym_residues") or [])
    ligand_min_distance = info.get("ligand_receptor_min_distance_angstrom")
    ligand_fragment_min_distances = info.get("ligand_fragment_min_distances_angstrom")
    pbc_mode = str(
        info.get("pbc_mode")
        or ("whole_nojump_center" if xtc_path.name == "md_pbc.xtc" else "raw")
    )
    metadata = {
        "source_task_id": args.task_id,
        "force_field": force_field,
        "duration_ns": info["duration_ns"],
        # Matches mdp_text() nstxout-compressed output frequency (frame 0 + nsteps/interval).
        "frames": expected_frames,
        "timestep_ps": dt,
        "output_interval": output_interval,
        "temperature_k": temperature,
        "engine": "GROMACS 2024.1",
        "water_model": water_model,
        "device": info.get("device") or effective_device,
        "complex_mode": bool(param_lig is not None),
        "ligand_mode": param_lig.mode if param_lig is not None else "protein_only",
        "ligand_resname": effective_resname if param_lig is not None else None,
        "interaction_mode": interaction_summary.get("mode"),
        "interaction_engine": interaction_summary.get("engine"),
        "pbc_mode": pbc_mode,
        "movie_rot_trans_fit": movie_rot_trans_fit,
        "keep_structural_ions": effective_keep_ions,
        "protonate_zn_cys": effective_protonate_cys,
        "retained_ions": retained_ions,
        "converted_cym_residues": converted_cym_residues,
        "dropped_hetero_ligands": dropped_hetero_ligands,
        "dropped_ions": dropped_ions,
        "dropped_cofactors": dropped_cofactors,
        "ligand_receptor_min_distance_angstrom": ligand_min_distance,
        "ligand_fragment_min_distances_angstrom": ligand_fragment_min_distances,
        **_movie_metadata_fields(effective_movie_summary),
        **({"movie_warnings": movie_warnings} if movie_warnings else {}),
        **({"warnings": input_warnings} if input_warnings else {}),
    }
    write_json(out / "metadata.json", metadata)
    report = {
        "source_task_id": args.task_id,
        "tool": "gromacs-md",
        "status": "succeeded",
        "force_field": force_field,
        "duration_ns": info["duration_ns"],
        "nsteps": nsteps,
        "dt_ps": dt,
        "temperature_k": temperature,
        "ligand_mode": metadata["ligand_mode"],
        "ligand_resname": metadata["ligand_resname"],
        "interaction_mode": interaction_summary.get("mode"),
        "interaction_engine": interaction_summary.get("engine"),
        "contacts_count": int((interaction_summary.get("summary") or {}).get("total_interactions") or 0),
        "movie_frames": metadata["movie_frames"],
        "pbc_mode": pbc_mode,
        "movie_rot_trans_fit": movie_rot_trans_fit,
        "keep_structural_ions": effective_keep_ions,
        "protonate_zn_cys": effective_protonate_cys,
        "retained_ions": retained_ions,
        "converted_cym_residues": converted_cym_residues,
        "dropped_hetero_ligands": dropped_hetero_ligands,
        "dropped_ions": dropped_ions,
        "dropped_cofactors": dropped_cofactors,
        "ligand_receptor_min_distance_angstrom": ligand_min_distance,
        "ligand_fragment_min_distances_angstrom": ligand_fragment_min_distances,
        **({"warnings": input_warnings} if input_warnings else {}),
    }
    write_json(out / "report.json", report)

    trajectory_files: dict[str, dict[str, str]] = {
        "topology_pdb": file_ref(output_dir, "artifacts/topology.pdb"),
        "trajectory_dcd": file_ref(output_dir, "artifacts/trajectory.dcd"),
        "analysis_csv": file_ref(output_dir, "artifacts/analysis.csv"),
        "metadata_json": file_ref(output_dir, "artifacts/metadata.json"),
        **({"rmsf_csv": file_ref(output_dir, "artifacts/rmsf.csv")} if rmsf_written else {}),
        **({"contacts_csv": file_ref(output_dir, "artifacts/contacts.csv")} if (out / "contacts.csv").is_file() else {}),
        **({"interactions_json": file_ref(output_dir, "artifacts/interactions.json")}
           if (out / "interactions.json").is_file() else {}),
        **({"trajectory_movie_pdb": movie_ref} if movie_ref is not None else {}),
    }

    result = {
        "result_version": "aidd.platform/result",
        "artifacts": {
            "trajectory": {
                "type": "md_trajectory@1",
                "files": trajectory_files,
                "metadata": {"source_task_id": args.task_id},
            },
            "report": {
                "type": "run_report@1",
                "files": {"report_json": file_ref(output_dir, "artifacts/report.json")},
                "metadata": {"source_task_id": args.task_id},
            },
        },
        "metrics": {
            "duration_ns": info["duration_ns"],
            "nsteps": nsteps,
            "temperature_k": temperature,
            "contacts_count": report["contacts_count"],
        },
    }
    write_json(output_dir / "result.json", result)
    progress(100, "done")
    sys.stdout.flush()
    sys.stderr.flush()
    os._exit(0)


if __name__ == "__main__":
    sys.exit(main())
