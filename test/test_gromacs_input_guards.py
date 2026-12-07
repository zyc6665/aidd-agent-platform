"""Regression tests for GROMACS MD input guards.

Cover the two failure modes that used to surface only deep inside a run:
silently stripped co-crystallised HETATM ligands in apo mode, and ligands that
are not actually placed in the receptor pocket (undocked or clashing poses).
"""

from __future__ import annotations

import importlib.util
import json
import sys
import zipfile
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
IMAGE_DIR = REPO_ROOT / "deploy" / "model-images" / "k8s" / "gromacs"

if str(IMAGE_DIR) not in sys.path:
    sys.path.insert(0, str(IMAGE_DIR))

_spec = importlib.util.spec_from_file_location(
    "gromacs_platform_input_guards", IMAGE_DIR / "gromacs_platform.py"
)
gromacs = importlib.util.module_from_spec(_spec)
assert _spec.loader is not None
sys.modules[_spec.name] = gromacs
_spec.loader.exec_module(gromacs)


def _pdb_atom(record, serial, name, resname, chain, resseq, x, y, z, element):
    return (
        f"{record:<6}{serial:>5} {name:<4} {resname:>3} {chain:1}{resseq:>4}    "
        f"{x:>8.3f}{y:>8.3f}{z:>8.3f}{1.0:>6.2f}{20.0:>6.2f}          {element:>2}"
    )


def _write_pdb(
    path: Path,
    atoms,
    record: str = "HETATM",
    chain: str = "L",
    resseq: int = 1,
    bonds=(),
):
    lines = [
        _pdb_atom(record, index, f"{symbol}{index}", "LIG", chain, resseq, x, y, z, symbol)
        for index, (symbol, x, y, z) in enumerate(atoms, start=1)
    ]
    for a1, a2 in bonds:
        lines.append(f"CONECT{a1:>5}{a2:>5}")
    path.write_text("\n".join([*lines, "END"]) + "\n", encoding="utf-8")


def _write_sdf(
    path: Path,
    atoms,
    *,
    title: str = "ligand",
    header_line2: str = "  aidd",
    bonds=(),
):
    lines = [
        title,
        header_line2,
        "",
        f"{len(atoms):>3}{len(bonds):>3}  0  0  0  0  0  0  0  0999 V2000",
    ]
    for symbol, x, y, z in atoms:
        lines.append(
            f"{x:>10.4f}{y:>10.4f}{z:>10.4f} {symbol:<3} 0  0  0  0  0  0  0  0  0  0  0  0"
        )
    for a1, a2 in bonds:
        lines.append(f"{a1:>3}{a2:>3}  1  0  0  0  0")
    lines.extend(["M  END", "$$$$"])
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _write_mol2(path: Path, atoms, *, bonds=()):
    lines = [
        "@<TRIPOS>MOLECULE",
        "ligand",
        f"{len(atoms):>4}{len(bonds):>4}{0:>4}{0:>4}{0:>4}",
        "SMALL",
        "NO_CHARGES",
        "",
        "@<TRIPOS>ATOM",
    ]
    for index, (symbol, x, y, z) in enumerate(atoms, start=1):
        lines.append(
            f"{index:>7} {symbol}{index:<3} {x:>10.4f} {y:>10.4f} {z:>10.4f} "
            f"{symbol}.3 1 LIG 0.0000"
        )
    lines.append("@<TRIPOS>BOND")
    for bond_id, (a1, a2) in enumerate(bonds, start=1):
        lines.append(f"{bond_id:>6}{a1:>6}{a2:>6} 1")
    lines.append("@<TRIPOS>END")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


# A docked ligand whose closest heavy atom sits 2.5 A from the receptor; the
# hydrogen at the origin would be a false clash if hydrogens were not filtered.
DOCKED_POSE = [
    ("C", 2.5, 0.0, 0.0),
    ("C", 3.5, 0.0, 0.0),
    ("C", 3.0, 1.0, 0.4),
    ("O", 2.8, -0.5, -0.6),
    ("H", 0.0, 0.0, 0.0),
]
DISTANT_POSE = [
    ("C", 20.0, 20.0, 20.0),
    ("C", 21.0, 20.0, 20.0),
    ("C", 20.5, 21.0, 20.4),
    ("O", 20.4, 19.5, 20.6),
]
CLASH_POSE = [
    ("C", 0.1, 0.0, 0.0),
    ("C", 1.1, 0.0, 0.0),
    ("C", 0.6, 0.8, 0.4),
    ("O", 0.6, -0.8, 0.3),
]
FLAT_2D_POSE = [
    ("C", 2.5, 0.0, 0.0),
    ("C", 3.5, 0.0, 0.0),
    ("C", 3.0, 1.0, 0.0),
    ("O", 3.0, -1.0, 0.0),
]
ALL_ZERO_POSE = [
    ("C", 0.0, 0.0, 0.0),
    ("C", 0.0, 0.0, 0.0),
    ("C", 0.0, 0.0, 0.0),
    ("O", 0.0, 0.0, 0.0),
]


def _write_receptor(path: Path) -> None:
    lines = [
        _pdb_atom("ATOM", 1, "CA", "ALA", "A", 1, 0.0, 0.0, 0.0, "C"),
        _pdb_atom("ATOM", 2, "CA", "ALA", "A", 2, 10.0, 0.0, 0.0, "C"),
        _pdb_atom("ATOM", 3, "H", "ALA", "A", 3, 2.5, 0.0, 0.0, "H"),
        "END",
    ]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _ligand_with_hetero(path: Path) -> None:
    lines = [
        _pdb_atom("ATOM", 1, "CA", "ALA", "A", 1, 0.0, 0.0, 0.0, "C"),
        _pdb_atom("ATOM", 2, "CA", "ALA", "A", 2, 10.0, 0.0, 0.0, "C"),
        _pdb_atom("HETATM", 10, "C1", "AQ4", "A", 401, 30.0, 30.0, 30.0, "C"),
        _pdb_atom("HETATM", 11, "C2", "AQ4", "A", 401, 31.0, 30.0, 30.0, "C"),
        _pdb_atom("HETATM", 12, "C3", "AQ4", "A", 401, 30.5, 31.0, 30.4, "C"),
        _pdb_atom("HETATM", 13, "N1", "AQ4", "A", 401, 30.4, 29.5, 30.6, "N"),
        _pdb_atom("HETATM", 14, "O1", "AQ4", "A", 401, 29.5, 30.0, 30.0, "O"),
        _pdb_atom("HETATM", 15, "O2", "AQ4", "A", 401, 31.5, 30.0, 30.0, "O"),
        _pdb_atom("HETATM", 16, "H1", "AQ4", "A", 401, 32.0, 30.0, 30.0, "H"),
        _pdb_atom("HETATM", 20, "O", "HOH", "A", 501, 5.0, 5.0, 5.0, "O"),
        _pdb_atom("HETATM", 21, "NA", "NA", "A", 502, 6.0, 6.0, 6.0, "NA"),
        _pdb_atom("HETATM", 22, "CL", "CL", "A", 503, 7.0, 7.0, 7.0, "CL"),
        _pdb_atom("HETATM", 24, "S", "SO4", "A", 505, 9.0, 9.0, 9.0, "S"),
        _pdb_atom("HETATM", 25, "O", "SO4", "A", 505, 9.5, 9.0, 9.0, "O"),
        "END",
    ]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _water_ions_only(path: Path) -> None:
    lines = [
        _pdb_atom("ATOM", 1, "CA", "ALA", "A", 1, 0.0, 0.0, 0.0, "C"),
        _pdb_atom("ATOM", 2, "CA", "ALA", "A", 2, 10.0, 0.0, 0.0, "C"),
        _pdb_atom("HETATM", 20, "O", "HOH", "A", 501, 5.0, 5.0, 5.0, "O"),
        _pdb_atom("HETATM", 21, "NA", "NA", "A", 502, 6.0, 6.0, 6.0, "NA"),
        _pdb_atom("HETATM", 22, "CL", "CL", "A", 503, 7.0, 7.0, 7.0, "CL"),
        _pdb_atom("HETATM", 24, "S", "SO4", "A", 505, 9.0, 9.0, 9.0, "S"),
        _pdb_atom("HETATM", 25, "O", "SO4", "A", 505, 9.5, 9.0, 9.0, "O"),
        "END",
    ]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _receptor_with_structural_ions(path: Path) -> None:
    lines = [
        _pdb_atom("ATOM", 1, "CA", "ALA", "A", 1, 0.0, 0.0, 0.0, "C"),
        _pdb_atom("ATOM", 2, "CA", "ALA", "A", 2, 10.0, 0.0, 0.0, "C"),
        _pdb_atom("HETATM", 10, "ZN", "ZN", "A", 301, 2.0, 2.0, 2.0, "ZN"),
        _pdb_atom("HETATM", 11, "MG", "MG", "A", 302, 3.0, 3.0, 3.0, "MG"),
        _pdb_atom("HETATM", 12, "FE", "FE", "B", 401, 4.0, 4.0, 4.0, "FE"),
        _pdb_atom("HETATM", 20, "O", "HOH", "A", 501, 5.0, 5.0, 5.0, "O"),
        _pdb_atom("HETATM", 21, "NA", "NA", "A", 502, 6.0, 6.0, 6.0, "NA"),
        _pdb_atom("HETATM", 22, "CL", "CL", "A", 503, 7.0, 7.0, 7.0, "CL"),
        _pdb_atom("HETATM", 24, "S", "SO4", "A", 505, 9.0, 9.0, 9.0, "S"),
        "END",
    ]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _receptor_with_cofactors(path: Path) -> None:
    lines = [
        _pdb_atom("ATOM", 1, "CA", "ALA", "A", 1, 0.0, 0.0, 0.0, "C"),
        _pdb_atom("ATOM", 2, "CA", "ALA", "A", 2, 10.0, 0.0, 0.0, "C"),
        # HEM (7 heavy atoms)
        _pdb_atom("HETATM", 10, "FE", "HEM", "A", 401, 1.0, 1.0, 1.0, "FE"),
        _pdb_atom("HETATM", 11, "NA", "HEM", "A", 401, 2.0, 1.0, 1.0, "N"),
        _pdb_atom("HETATM", 12, "NB", "HEM", "A", 401, 1.0, 2.0, 1.0, "N"),
        _pdb_atom("HETATM", 13, "NC", "HEM", "A", 401, 0.0, 1.0, 1.0, "N"),
        _pdb_atom("HETATM", 14, "ND", "HEM", "A", 401, 1.0, 0.0, 1.0, "N"),
        _pdb_atom("HETATM", 15, "C1A", "HEM", "A", 401, 2.5, 1.5, 1.0, "C"),
        _pdb_atom("HETATM", 16, "C2A", "HEM", "A", 401, 3.0, 2.0, 1.0, "C"),
        # FAD (6 heavy atoms)
        _pdb_atom("HETATM", 20, "C1", "FAD", "A", 402, 5.0, 5.0, 5.0, "C"),
        _pdb_atom("HETATM", 21, "C2", "FAD", "A", 402, 6.0, 5.0, 5.0, "C"),
        _pdb_atom("HETATM", 22, "N1", "FAD", "A", 402, 5.5, 6.0, 5.0, "N"),
        _pdb_atom("HETATM", 23, "O1", "FAD", "A", 402, 6.5, 6.0, 5.0, "O"),
        _pdb_atom("HETATM", 24, "P1", "FAD", "A", 402, 7.0, 5.5, 5.0, "P"),
        _pdb_atom("HETATM", 25, "C3", "FAD", "A", 402, 7.5, 6.5, 5.0, "C"),
        # NAD (6 heavy atoms)
        _pdb_atom("HETATM", 30, "C1", "NAD", "B", 501, 8.0, 8.0, 8.0, "C"),
        _pdb_atom("HETATM", 31, "C2", "NAD", "B", 501, 9.0, 8.0, 8.0, "C"),
        _pdb_atom("HETATM", 32, "N1", "NAD", "B", 501, 8.5, 9.0, 8.0, "N"),
        _pdb_atom("HETATM", 33, "O1", "NAD", "B", 501, 9.5, 9.0, 8.0, "O"),
        _pdb_atom("HETATM", 34, "P1", "NAD", "B", 501, 10.0, 8.5, 8.0, "P"),
        _pdb_atom("HETATM", 35, "C3", "NAD", "B", 501, 10.5, 9.5, 8.0, "C"),
        "END",
    ]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def test_sanitize_pdb_reports_organic_hetatm_only(tmp_path: Path):
    source = tmp_path / "receptor.pdb"
    _ligand_with_hetero(source)
    clean = tmp_path / "clean.pdb"

    summary = gromacs.sanitize_pdb(source, clean)

    assert summary["dropped_hetero_ligands"] == [
        {"resname": "AQ4", "chain": "A", "resseq": "401", "heavy_atoms": 6}
    ]
    assert summary["dropped_ions"] == []
    assert summary["dropped_cofactors"] == []
    assert summary["dropped_hetatm_count"] == 12
    clean_text = clean.read_text(encoding="utf-8")
    assert "AQ4" not in clean_text
    assert "HOH" not in clean_text
    assert clean_text.startswith("ATOM")


def test_sanitize_pdb_ignores_water_ions_and_buffers(tmp_path: Path):
    source = tmp_path / "receptor.pdb"
    _water_ions_only(source)
    clean = tmp_path / "clean.pdb"

    summary = gromacs.sanitize_pdb(source, clean)

    assert summary["dropped_hetero_ligands"] == []
    assert summary["dropped_ions"] == []
    assert summary["dropped_cofactors"] == []
    assert summary["dropped_hetatm_count"] == 5


def test_apo_input_guards_record_warning_and_stdout(tmp_path: Path, capsys):
    source = tmp_path / "receptor.pdb"
    _ligand_with_hetero(source)
    clean = tmp_path / "clean.pdb"
    summary = gromacs.sanitize_pdb(source, clean)

    guards = gromacs.evaluate_input_guards(clean, summary)

    assert guards["dropped_hetero_ligands"] == [
        {"resname": "AQ4", "chain": "A", "resseq": "401", "heavy_atoms": 6}
    ]
    assert guards["ligand_receptor_min_distance_angstrom"] is None
    assert len(guards["warnings"]) == 1
    warning = guards["warnings"][0]
    assert "co-crystallized" in warning
    assert "apo" in warning
    assert "ligand_sdf" in warning
    assert "WARNING" in capsys.readouterr().out


def test_apo_input_guards_do_not_warn_for_water_and_ions_only(tmp_path: Path):
    source = tmp_path / "receptor.pdb"
    _water_ions_only(source)
    clean = tmp_path / "clean.pdb"
    summary = gromacs.sanitize_pdb(source, clean)

    guards = gromacs.evaluate_input_guards(clean, summary)

    assert guards["warnings"] == []
    assert guards["dropped_hetero_ligands"] == []


def test_complex_mode_records_ligand_distance_without_apo_warning(tmp_path: Path):
    source = tmp_path / "receptor.pdb"
    _ligand_with_hetero(source)
    clean = tmp_path / "clean.pdb"
    summary = gromacs.sanitize_pdb(source, clean)
    ligand = tmp_path / "ligand.sdf"
    _write_sdf(ligand, DOCKED_POSE)

    guards = gromacs.evaluate_input_guards(clean, summary, ligand_sdf=ligand)

    assert guards["warnings"] == []
    assert guards["dropped_hetero_ligands"] == [
        {"resname": "AQ4", "chain": "A", "resseq": "401", "heavy_atoms": 6}
    ]
    assert guards["ligand_receptor_min_distance_angstrom"] == pytest.approx(2.5, abs=1e-3)


def test_input_guards_skip_distance_for_custom_mode0(tmp_path: Path):
    source = tmp_path / "receptor.pdb"
    _ligand_with_hetero(source)
    clean = tmp_path / "clean.pdb"
    summary = gromacs.sanitize_pdb(source, clean)
    ligand = tmp_path / "ligand.sdf"
    _write_sdf(ligand, DISTANT_POSE)

    guards = gromacs.evaluate_input_guards(
        clean,
        summary,
        ligand_sdf=ligand,
        custom_itp=tmp_path / "ligand.itp",
    )

    assert guards["warnings"] == []
    assert guards["ligand_receptor_min_distance_angstrom"] is None


@pytest.mark.parametrize(
    "suffix,writer",
    [(".sdf", _write_sdf), (".mol", _write_sdf), (".pdb", _write_pdb), (".mol2", _write_mol2)],
)
def test_geometry_accepts_docked_pose(tmp_path: Path, suffix: str, writer):
    receptor = tmp_path / "protein_clean.pdb"
    _write_receptor(receptor)
    ligand = tmp_path / f"ligand{suffix}"
    writer(ligand, DOCKED_POSE)

    geometry = gromacs.check_receptor_ligand_geometry(receptor, ligand)

    assert geometry["min_distance_angstrom"] == pytest.approx(2.5, abs=1e-3)
    assert geometry["ligand_heavy_atoms"] == 4
    assert geometry["receptor_heavy_atoms"] == 2


@pytest.mark.parametrize(
    "suffix,writer",
    [(".sdf", _write_sdf), (".pdb", _write_pdb)],
)
@pytest.mark.parametrize(
    "atoms,message",
    [
        (DISTANT_POSE, "binding pocket"),
        (CLASH_POSE, "overlap"),
        (FLAT_2D_POSE, "flat/2D"),
        (ALL_ZERO_POSE, "all zero"),
    ],
)
def test_geometry_rejects_invalid_poses(tmp_path: Path, suffix, writer, atoms, message):
    receptor = tmp_path / "protein_clean.pdb"
    _write_receptor(receptor)
    ligand = tmp_path / f"ligand{suffix}"
    writer(ligand, atoms)

    with pytest.raises(SystemExit, match=message):
        gromacs.check_receptor_ligand_geometry(receptor, ligand)


def test_validate_ligand_3d_rejects_empty_and_flat_coordinates():
    with pytest.raises(SystemExit, match="no heavy-atom"):
        gromacs.validate_ligand_3d([])
    with pytest.raises(SystemExit, match="flat/2D"):
        gromacs.validate_ligand_3d([("C", x, y, 0.0) for x, y in ((0, 0), (3, 0), (0, 3), (3, 3))])


def test_min_heavy_atom_distance_returns_none_beyond_cutoff():
    protein = [(0.0, 0.0, 0.0)]
    assert gromacs.min_heavy_atom_distance(protein, [(20.0, 20.0, 20.0)]) is None


def test_main_records_input_guard_fields_in_metadata_and_report(tmp_path: Path, monkeypatch):
    input_dir = tmp_path / "input"
    input_dir.mkdir()
    (input_dir / "protein.pdb").write_text(
        "\n".join([
            _pdb_atom("ATOM", 1, "CA", "ALA", "A", 1, 0.0, 0.0, 0.0, "C"),
            "END",
        ]) + "\n",
        encoding="utf-8",
    )
    output_dir = tmp_path / "out"
    output_dir.mkdir()
    params_path = tmp_path / "params.json"
    params_path.write_text(json.dumps({
        "input_files": {"protein_pdb": "protein.pdb"},
        "params": {"nsteps": 2500, "dt": 0.002, "temperature": 300.0},
    }), encoding="utf-8")
    dropped = [{"resname": "AQ4", "chain": "A", "resseq": "401", "heavy_atoms": 6}]
    dropped_ions = [{"resname": "ZN", "chain": "A", "resseq": "301", "count": 1}]
    dropped_cofactors = [{"resname": "HEM", "chain": "A", "resseq": "402", "heavy_atoms": 7}]
    warning = "The receptor PDB contained co-crystallized ligand(s); use ligand_sdf for complex MD."

    def fake_run_pipeline(protein, work, **kwargs):
        work.mkdir(parents=True, exist_ok=True)
        (work / "topology.pdb").write_text("ATOM      1  CA  ALA A   1       0.000   0.000   0.000\n", encoding="utf-8")
        (work / "trajectory.dcd").write_bytes(b"dcd")
        xtc = work / "md.xtc"
        xtc.write_bytes(b"xtc")
        gro = work / "md.gro"
        gro.write_text("gro\n", encoding="utf-8")
        return {
            "duration_ns": 5.0,
            "trajectory_xtc": str(xtc),
            "trajectory_gro": str(gro),
            "ligand": None,
            "warnings": [warning],
            "dropped_hetero_ligands": dropped,
            "dropped_ions": dropped_ions,
            "dropped_cofactors": dropped_cofactors,
            "ligand_receptor_min_distance_angstrom": 2.5,
            "ligand_fragment_min_distances_angstrom": [2.5, 3.1],
        }

    monkeypatch.setattr(gromacs, "run_pipeline", fake_run_pipeline)
    monkeypatch.setattr(gromacs, "write_analysis_csv", lambda work, target, **kw: Path(target).write_text("time\n"))
    monkeypatch.setattr(gromacs, "write_rmsf_csv", lambda *args, **kwargs: False)
    monkeypatch.setattr(
        gromacs, "run_interactions_postprocess",
        lambda *args, **kwargs: {"mode": "skipped", "engine": "skipped", "summary": {}},
    )
    monkeypatch.setattr(
        gromacs, "run_trajectory_movie_postprocess",
        lambda *args, **kwargs: gromacs._empty_movie_summary([]),
    )
    monkeypatch.setattr(sys, "argv", [
        "gromacs_platform.py", "--task-id", "t1",
        "--input-dir", str(input_dir), "--output-dir", str(output_dir),
        "--params-json", str(params_path), "--work-dir", str(tmp_path / "work"),
    ])

    class _ExitCalled(Exception):
        pass

    monkeypatch.setattr(gromacs.os, "_exit", lambda code: (_ for _ in ()).throw(_ExitCalled(code)))
    with pytest.raises(_ExitCalled):
        gromacs.main()

    metadata = json.loads((output_dir / "artifacts" / "metadata.json").read_text(encoding="utf-8"))
    report = json.loads((output_dir / "artifacts" / "report.json").read_text(encoding="utf-8"))
    for payload in (metadata, report):
        assert payload["dropped_hetero_ligands"] == dropped
        assert payload["dropped_ions"] == dropped_ions
        assert payload["dropped_cofactors"] == dropped_cofactors
        assert payload["ligand_receptor_min_distance_angstrom"] == 2.5
        assert payload["ligand_fragment_min_distances_angstrom"] == [2.5, 3.1]
        assert payload["warnings"] == [warning]


def test_structural_metal_ions_recorded_and_warned(tmp_path: Path, capsys):
    source = tmp_path / "receptor.pdb"
    _receptor_with_structural_ions(source)
    clean = tmp_path / "clean.pdb"

    summary = gromacs.sanitize_pdb(source, clean)

    assert summary["dropped_hetero_ligands"] == []
    assert summary["dropped_cofactors"] == []
    assert summary["dropped_ions"] == [
        {"resname": "ZN", "chain": "A", "resseq": "301", "count": 1},
        {"resname": "MG", "chain": "A", "resseq": "302", "count": 1},
        {"resname": "FE", "chain": "B", "resseq": "401", "count": 1},
    ]

    guards = gromacs.evaluate_input_guards(clean, summary)

    assert guards["dropped_ions"] == summary["dropped_ions"]
    assert len(guards["warnings"]) == 1
    warning = guards["warnings"][0]
    assert "3 structural metal ion(s)" in warning
    assert "ZN" in warning and "MG" in warning and "FE" in warning
    assert "custom_itp" in warning
    assert "holo" in warning
    assert "WARNING" in capsys.readouterr().out


def test_cofactors_recorded_separately_and_never_suggest_ligand_sdf(tmp_path: Path, capsys):
    source = tmp_path / "receptor.pdb"
    _receptor_with_cofactors(source)
    clean = tmp_path / "clean.pdb"

    summary = gromacs.sanitize_pdb(source, clean)

    assert summary["dropped_hetero_ligands"] == []
    assert summary["dropped_ions"] == []
    assert summary["dropped_cofactors"] == [
        {"resname": "HEM", "chain": "A", "resseq": "401", "heavy_atoms": 7},
        {"resname": "FAD", "chain": "A", "resseq": "402", "heavy_atoms": 6},
        {"resname": "NAD", "chain": "B", "resseq": "501", "heavy_atoms": 6},
    ]

    guards = gromacs.evaluate_input_guards(clean, summary)

    assert guards["dropped_cofactors"] == summary["dropped_cofactors"]
    assert len(guards["warnings"]) == 1
    warning = guards["warnings"][0]
    assert "cofactor" in warning.lower()
    assert "HEM" in warning and "FAD" in warning and "NAD" in warning
    assert "custom_itp" in warning
    assert "holo" in warning
    assert "ligand_sdf" not in warning
    assert "WARNING" in capsys.readouterr().out


def test_cofactor_resnames_matches_vina_platform():
    vina_path = REPO_ROOT / "deploy" / "model-images" / "k8s" / "vina" / "vina_platform.py"
    spec = importlib.util.spec_from_file_location("vina_platform_cofactors", vina_path)
    assert spec is not None and spec.loader is not None
    vina = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(vina)
    assert gromacs.COFACTOR_RESNAMES == vina.COFACTOR_RESNAMES


def test_planar_aromatic_3d_sdf_passes_while_2d_and_all_zero_fail(tmp_path: Path):
    receptor = tmp_path / "protein_clean.pdb"
    _write_receptor(receptor)
    # Planar benzene ring in the z=0 plane, docked 2.5 A from receptor CA at (0,0,0)
    benzene = [
        ("C", 2.5, 0.0, 0.0),
        ("C", 3.2, 1.212, 0.0),
        ("C", 4.6, 1.212, 0.0),
        ("C", 5.3, 0.0, 0.0),
        ("C", 4.6, -1.212, 0.0),
        ("C", 3.2, -1.212, 0.0),
    ]
    benzene_bonds = [(1, 2), (2, 3), (3, 4), (4, 5), (5, 6), (6, 1)]

    sdf_3d = tmp_path / "benzene_3d.sdf"
    _write_sdf(
        sdf_3d,
        benzene,
        header_line2="     RDKit          3D",
        bonds=benzene_bonds,
    )
    geometry = gromacs.check_receptor_ligand_geometry(receptor, sdf_3d)
    assert geometry["min_distance_angstrom"] == pytest.approx(2.5, abs=1e-3)
    assert geometry["fragment_min_distances_angstrom"] == [pytest.approx(2.5, abs=1e-3)]

    sdf_2d = tmp_path / "benzene_2d.sdf"
    _write_sdf(
        sdf_2d,
        benzene,
        header_line2="     RDKit          2D",
        bonds=benzene_bonds,
    )
    with pytest.raises(SystemExit, match="2D"):
        gromacs.check_receptor_ligand_geometry(receptor, sdf_2d)

    sdf_zero_3d = tmp_path / "zero_3d.sdf"
    _write_sdf(
        sdf_zero_3d,
        ALL_ZERO_POSE,
        header_line2="     RDKit          3D",
    )
    with pytest.raises(SystemExit, match="all zero"):
        gromacs.check_receptor_ligand_geometry(receptor, sdf_zero_3d)

    # Planar aromatic shifted to non-zero z in PDB (no 2D/3D header) also passes
    pdb_planar_nonzero_z = tmp_path / "benzene_nonzero_z.pdb"
    _write_pdb(
        pdb_planar_nonzero_z,
        [(sym, x, y, 2.0) for sym, x, y, _ in benzene],
        bonds=benzene_bonds,
    )
    geom_pdb = gromacs.check_receptor_ligand_geometry(receptor, pdb_planar_nonzero_z)
    assert geom_pdb["min_distance_angstrom"] == pytest.approx(3.202, abs=1e-2)


@pytest.mark.parametrize(
    "suffix,writer",
    [(".sdf", _write_sdf), (".mol2", _write_mol2), (".pdb", _write_pdb)],
)
def test_multi_fragment_ligand_rejects_distant_second_fragment(tmp_path: Path, suffix: str, writer):
    receptor = tmp_path / "protein_clean.pdb"
    _write_receptor(receptor)
    # Fragment 1: 4 atoms docked at 2.5 A from receptor CA(0,0,0)
    # Fragment 2: 4 atoms 20 A away from receptor
    frag1 = [
        ("C", 2.5, 0.0, 0.0),
        ("C", 3.5, 0.0, 0.0),
        ("C", 3.0, 1.0, 0.4),
        ("O", 2.8, -0.5, -0.6),
    ]
    frag2 = [
        ("C", 30.0, 0.0, 0.0),
        ("C", 31.0, 0.0, 0.0),
        ("C", 30.5, 1.0, 0.4),
        ("O", 30.4, -0.5, -0.6),
    ]
    bonds = [(1, 2), (2, 3), (1, 4), (5, 6), (6, 7), (5, 8)]
    ligand = tmp_path / f"multi{suffix}"
    writer(ligand, frag1 + frag2, bonds=bonds)

    with pytest.raises(SystemExit, match=r"fragment 2/2.*binding pocket.*fragment distances"):
        gromacs.check_receptor_ligand_geometry(receptor, ligand)


def test_multi_fragment_ligand_distance_clustering_without_bonds(tmp_path: Path):
    receptor = tmp_path / "protein_clean.pdb"
    _write_receptor(receptor)
    frag1 = [
        ("C", 2.5, 0.0, 0.0),
        ("C", 3.5, 0.0, 0.0),
        ("C", 3.0, 1.0, 0.4),
    ]
    frag2 = [
        ("C", 30.0, 0.0, 0.0),
        ("C", 31.0, 0.0, 0.0),
    ]
    ligand = tmp_path / "multi_nobonds.sdf"
    _write_sdf(ligand, frag1 + frag2, header_line2="     RDKit          3D", bonds=())

    with pytest.raises(SystemExit, match=r"fragment 2/2.*binding pocket"):
        gromacs.check_receptor_ligand_geometry(receptor, ligand)


def test_multi_fragment_docked_ligand_reports_per_fragment_distances(tmp_path: Path):
    receptor = tmp_path / "protein_clean.pdb"
    _write_receptor(receptor)
    # Fragment 1 near CA(0,0,0) at 2.5 A; Fragment 2 near CA(10,0,0) at 3.0 A
    frag1 = [
        ("C", 2.5, 0.0, 0.0),
        ("C", 3.5, 0.0, 0.0),
        ("C", 3.0, 1.0, 0.4),
    ]
    frag2 = [
        ("C", 13.0, 0.0, 0.0),
        ("C", 14.0, 0.0, 0.0),
        ("O", 13.5, 1.0, 0.5),
    ]
    bonds = [(1, 2), (2, 3), (4, 5), (5, 6)]
    ligand = tmp_path / "two_docked.sdf"
    _write_sdf(ligand, frag1 + frag2, header_line2="     RDKit          3D", bonds=bonds)

    geometry = gromacs.check_receptor_ligand_geometry(receptor, ligand)
    assert geometry["min_distance_angstrom"] == pytest.approx(2.5, abs=1e-3)
    assert geometry["fragment_min_distances_angstrom"] == [
        pytest.approx(2.5, abs=1e-3),
        pytest.approx(3.0, abs=1e-3),
    ]


@pytest.mark.parametrize("custom_kwarg", ["custom_gro", "custom_prm"])
def test_custom_gro_and_custom_prm_count_as_has_ligand(tmp_path: Path, custom_kwarg: str):
    source = tmp_path / "receptor.pdb"
    _ligand_with_hetero(source)
    clean = tmp_path / "clean.pdb"
    summary = gromacs.sanitize_pdb(source, clean)

    guards = gromacs.evaluate_input_guards(
        clean,
        summary,
        **{custom_kwarg: tmp_path / f"ligand.{custom_kwarg.split('_')[1]}"},
    )

    assert guards["warnings"] == []
    assert guards["ligand_receptor_min_distance_angstrom"] is None
    assert guards["ligand_fragment_min_distances_angstrom"] is None


def test_sdf_title_containing_v2000_does_not_break_counts_line_parsing(tmp_path: Path):
    receptor = tmp_path / "protein_clean.pdb"
    _write_receptor(receptor)
    ligand = tmp_path / "v2000_title.sdf"
    _write_sdf(
        ligand,
        DOCKED_POSE,
        title="compound_V2000_V3000_test",
        header_line2="     RDKit          3D",
    )

    geometry = gromacs.check_receptor_ligand_geometry(receptor, ligand)
    assert geometry["min_distance_angstrom"] == pytest.approx(2.5, abs=1e-3)
    assert geometry["ligand_heavy_atoms"] == 4


# ---------------------------------------------------------------------------
# Issue #362: Optional retention of AMBER-native structural ions (CA/MG/ZN)
# ---------------------------------------------------------------------------


def _pdb_atom_full(
    record: str,
    serial: int,
    name: str,
    resname: str,
    chain: str,
    resseq: int,
    x: float,
    y: float,
    z: float,
    element: str,
    *,
    altloc: str = " ",
    occ: float = 1.0,
    bfac: float = 20.0,
) -> str:
    line = (
        f"{record:<6}{serial:>5} {name:<4}{altloc:1}{resname:>3} {chain:1}{resseq:>4}    "
        f"{x:>8.3f}{y:>8.3f}{z:>8.3f}{occ:>6.2f}{bfac:>6.2f}          {element:>2}  "
    )
    return line[:80].ljust(80)


def test_sanitize_pdb_default_keep_structural_ions_false_is_backward_compatible(tmp_path: Path):
    source = tmp_path / "receptor.pdb"
    _receptor_with_structural_ions(source)
    clean_default = tmp_path / "clean_default.pdb"
    clean_false = tmp_path / "clean_false.pdb"

    summary_default = gromacs.sanitize_pdb(source, clean_default)
    summary_false = gromacs.sanitize_pdb(source, clean_false, keep_structural_ions=False)

    assert summary_default == summary_false
    assert summary_default["retained_ions"] == []
    assert [i["resname"] for i in summary_default["dropped_ions"]] == ["ZN", "MG", "FE"]
    assert clean_default.read_text(encoding="utf-8") == clean_false.read_text(encoding="utf-8")
    assert "HETATM" not in clean_default.read_text(encoding="utf-8")


def test_sanitize_pdb_keep_structural_ions_amber_80col_and_strict_filtering(tmp_path: Path):
    source = tmp_path / "receptor.pdb"
    lines = [
        _pdb_atom_full("ATOM", 1, "CA", "ALA", "A", 1, 0.0, 0.0, 0.0, "C"),
        _pdb_atom_full("ATOM", 2, "CA", "ALA", "A", 2, 10.0, 0.0, 0.0, "C"),
        # Retainable AMBER divalent ions (including CA2/MG2/ZN2 variants and altLoc A/B)
        _pdb_atom_full("HETATM", 10, "ZN", "ZN", "A", 301, 2.0, 2.0, 2.0, "ZN", altloc="A", occ=0.8, bfac=15.5),
        _pdb_atom_full("HETATM", 11, "ZN", "ZN", "A", 301, 2.1, 2.1, 2.1, "ZN", altloc="B", occ=0.2, bfac=18.0),
        _pdb_atom_full("HETATM", 12, "MG", "MG2", "A", 302, 5.0, 5.0, 5.0, "MG", occ=1.0, bfac=12.0),
        _pdb_atom_full("HETATM", 13, "CA", "CA2", "B", 303, 8.0, 8.0, 8.0, "CA", occ=1.0, bfac=10.0),
        # Non-AMBER transition metals & cofactors: MUST still be dropped + warned
        _pdb_atom_full("HETATM", 14, "FE", "FE", "B", 401, 12.0, 12.0, 12.0, "FE"),
        _pdb_atom_full("HETATM", 15, "MN", "MN", "B", 402, 13.0, 13.0, 13.0, "MN"),
        _pdb_atom_full("HETATM", 16, "CU", "CU", "B", 403, 14.0, 14.0, 14.0, "CU"),
        _pdb_atom_full("HETATM", 17, "FE", "HEM", "A", 410, 15.0, 15.0, 15.0, "FE"),
        # Salt/solvent/buffer ions: MUST never be retained
        _pdb_atom_full("HETATM", 20, "NA", "NA", "A", 501, 20.0, 20.0, 20.0, "NA"),
        _pdb_atom_full("HETATM", 21, "CL", "CL", "A", 502, 21.0, 21.0, 21.0, "CL"),
        _pdb_atom_full("HETATM", 22, "K", "K", "A", 503, 22.0, 22.0, 22.0, "K"),
        _pdb_atom_full("HETATM", 23, "O", "HOH", "A", 504, 23.0, 23.0, 23.0, "O"),
        _pdb_atom_full("HETATM", 24, "S", "SO4", "A", 505, 24.0, 24.0, 24.0, "S"),
        "END",
    ]
    source.write_text("\n".join(lines) + "\n", encoding="utf-8")
    clean = tmp_path / "clean.pdb"

    summary = gromacs.sanitize_pdb(source, clean, keep_structural_ions=True)

    # Retained ions: exactly ZN, MG, CA (altLoc B skipped; MG2/CA2 normalized)
    retained = summary["retained_ions"]
    assert [ion["resname"] for ion in retained] == ["ZN", "MG", "CA"]
    assert [ion["atom_name"] for ion in retained] == ["ZN", "MG", "CA"]
    assert [ion["chain"] for ion in retained] == ["I", "I", "I"]
    assert [ion["resseq"] for ion in retained] == ["1", "2", "3"]
    assert [ion["element"] for ion in retained] == ["Zn", "Mg", "Ca"]
    assert [(ion["orig_chain"], ion["orig_resseq"]) for ion in retained] == [
        ("A", "301"),
        ("A", "302"),
        ("B", "303"),
    ]

    # Non-AMBER metals and cofactors are still reported as dropped
    assert {ion["resname"] for ion in summary["dropped_ions"]} == {"FE", "MN", "CU"}
    assert [c["resname"] for c in summary["dropped_cofactors"]] == ["HEM"]

    # Inspect strict 80-column HETATM and TER framing in clean.pdb
    out_lines = clean.read_text(encoding="utf-8").splitlines()
    assert out_lines[-1] == "END"
    # Protein ends with TER before retained ions
    assert out_lines[0].startswith("ATOM")
    assert out_lines[1].startswith("ATOM")
    assert out_lines[2].startswith("TER") and len(out_lines[2]) == 80

    hetatm_indices = [i for i, ln in enumerate(out_lines) if ln.startswith("HETATM")]
    assert len(hetatm_indices) == 3
    for idx, expected_ion, expected_resseq in zip(hetatm_indices, ("ZN", "MG", "CA"), (1, 2, 3)):
        ln = out_lines[idx]
        assert len(ln) == 80
        assert ln[0:6] == "HETATM"
        assert ln[12:16] == f" {expected_ion:<2s} "
        assert ln[12:16].strip() == expected_ion
        assert ln[16] == " "  # altLoc cleared
        assert ln[17:20] == f"{expected_ion:<3s}"
        assert ln[17:20].strip() == expected_ion
        assert ln[21] == "I"
        assert int(ln[22:26]) == expected_resseq
        assert ln[76:78] == f"{expected_ion:>2s}"
        # Every retained ion is immediately framed by an 80-column TER line
        ter_line = out_lines[idx + 1]
        assert ter_line.startswith("TER") and len(ter_line) == 80

    # Salt/solvent and non-AMBER ions never appear in clean.pdb
    clean_text = clean.read_text(encoding="utf-8")
    for forbidden in ("NA", "CL", "HOH", "SO4", "FE", "MN", "CU", "HEM"):
        assert f" {forbidden}" not in clean_text

    # Guards still emit warnings for dropped FE/MN/CU and HEM
    guards = gromacs.evaluate_input_guards(clean, summary, force_field="amber99sb-ildn", keep_structural_ions=True)
    assert any("FE" in w and "MN" in w and "CU" in w for w in guards["warnings"])
    assert any("HEM" in w for w in guards["warnings"])


def test_format_pdb_ion_hetatm_line_strict_column_alignment():
    ca_line = gromacs._format_pdb_ion_hetatm_line(101, "CA", "I", 1, 1.234, 5.678, -9.012)
    assert len(ca_line) == 80
    assert ca_line[17:20] == "CA "
    assert ca_line[17:20].strip() == "CA"
    assert ca_line[12:16] == " CA "
    assert ca_line[12:16].strip() == "CA"
    assert ca_line[76:78] == "CA"

    for ion in ("MG", "ZN"):
        line = gromacs._format_pdb_ion_hetatm_line(102, ion, "I", 2, 0.0, 0.0, 0.0)
        assert len(line) == 80
        assert line[17:20] == f"{ion} "
        assert line[17:20].strip() == ion
        assert line[12:16] == f" {ion} "
        assert line[12:16].strip() == ion
        assert line[76:78] == ion


def test_keep_structural_ions_true_emits_info_notice_when_no_retainable_ions_found(
    tmp_path: Path, capsys
):
    source = tmp_path / "ion_free_receptor.pdb"
    _water_ions_only(source)
    clean = tmp_path / "clean.pdb"

    summary = gromacs.sanitize_pdb(source, clean, keep_structural_ions=True)
    assert summary["retained_ions"] == []

    guards = gromacs.evaluate_input_guards(
        clean,
        summary,
        force_field="amber99sb-ildn",
        keep_structural_ions=True,
    )
    assert len(guards["warnings"]) == 1
    notice = guards["warnings"][0]
    assert notice.startswith("INFO:")
    assert "keep_structural_ions=true" in notice
    assert "CA/MG/ZN" in notice
    stdout = capsys.readouterr().out
    assert "[gromacs] INFO:" in stdout
    assert "CA/MG/ZN" in stdout

    # Non-AMBER force field should emit only the AMBER-only warning, not the no-ions info notice
    non_amber_guards = gromacs.evaluate_input_guards(
        clean,
        summary,
        force_field="oplsaa",
        keep_structural_ions=True,
    )
    assert len(non_amber_guards["warnings"]) == 1
    assert "only supported for AMBER" in non_amber_guards["warnings"][0]
    assert not any("no AMBER-retainable" in w for w in non_amber_guards["warnings"])


def test_sanitize_pdb_picks_next_unused_chain_when_chain_I_is_occupied(tmp_path: Path):
    source = tmp_path / "receptor_chain_i.pdb"
    lines = [
        _pdb_atom_full("ATOM", 1, "CA", "ALA", "I", 1, 0.0, 0.0, 0.0, "C"),
        _pdb_atom_full("HETATM", 10, "ZN", "ZN", "I", 301, 2.0, 2.0, 2.0, "ZN"),
        "END",
    ]
    source.write_text("\n".join(lines) + "\n", encoding="utf-8")
    clean = tmp_path / "clean.pdb"

    summary = gromacs.sanitize_pdb(source, clean, keep_structural_ions=True)
    assert summary["retained_ions"][0]["chain"] == "J"


def test_non_amber_force_field_ignores_keep_structural_ions_and_warns(tmp_path: Path, monkeypatch):
    eff_keep, eff_prot, warnings = gromacs.resolve_structural_ion_options(
        "charmm36-jul2022", keep_structural_ions=True, protonate_zn_cys=True
    )
    assert eff_keep is False
    assert eff_prot is False
    assert len(warnings) == 1
    assert "AMBER" in warnings[0]
    assert "charmm36-jul2022" in warnings[0]

    # Verify end-to-end inside run_pipeline before pdb2gmx is invoked
    source = tmp_path / "receptor.pdb"
    _receptor_with_structural_ions(source)
    work = tmp_path / "work"
    work.mkdir()

    class _StopBeforePdb2gmx(Exception):
        pass

    def fake_run(cmd, cwd, stdin_text=None):
        if "pdb2gmx" in cmd:
            raise _StopBeforePdb2gmx("stopped at pdb2gmx")
        return ""

    monkeypatch.setattr(gromacs, "run", fake_run)
    with pytest.raises(_StopBeforePdb2gmx):
        gromacs.run_pipeline(
            source,
            work,
            force_field="oplsaa",
            water_model="tip3p",
            box_distance=1.0,
            nsteps=100,
            dt=0.002,
            temperature=300.0,
            device="cpu",
            keep_structural_ions=True,
            protonate_zn_cys=True,
        )

    clean_text = (work / "protein_clean.pdb").read_text(encoding="utf-8")
    assert "HETATM" not in clean_text


def test_coordination_detection_element_cutoffs_and_pocket_threshold(tmp_path: Path):
    source = tmp_path / "zn_cutoffs.pdb"
    # ZN at origin (0, 0, 0):
    # - CYS 10 SG at 2.80 A -> S cutoff 2.9 A => COUNTED
    # - ASP 11 OD1 at 2.80 A -> N/O cutoff 2.6 A => NOT counted
    # - HIS 12 NE2 at 2.10 A -> N/O cutoff 2.6 A => COUNTED
    # - Total = 2 coordinating atoms (< 3) -> NOT a coordination pocket, no zinc-finger warning!
    lines = [
        _pdb_atom_full("ATOM", 1, "SG", "CYS", "A", 10, 2.80, 0.0, 0.0, "S"),
        _pdb_atom_full("ATOM", 2, "OD1", "ASP", "A", 11, 0.0, 2.80, 0.0, "O"),
        _pdb_atom_full("ATOM", 3, "NE2", "HIS", "A", 12, 0.0, 0.0, 2.10, "N"),
        _pdb_atom_full("HETATM", 10, "ZN", "ZN", "A", 301, 0.0, 0.0, 0.0, "ZN"),
        "END",
    ]
    source.write_text("\n".join(lines) + "\n", encoding="utf-8")
    clean = tmp_path / "clean.pdb"

    summary = gromacs.sanitize_pdb(source, clean, keep_structural_ions=True)
    assert len(summary["retained_ions"]) == 1
    zn = summary["retained_ions"][0]
    assert zn["coordination_count"] == 2
    assert zn["is_coordination_pocket"] is False
    # Sorted by distance: HIS:NE2 (2.1 A) then CYS:SG (2.8 A); ASP:OD1 at 2.8 A excluded
    assert [(c["resname"], c["atom"], c["element"], c["distance_angstrom"]) for c in zn["coordinating_residues"]] == [
        ("HIS", "NE2", "N", 2.1),
        ("CYS", "SG", "S", 2.8),
    ]

    guards = gromacs.evaluate_input_guards(clean, summary, force_field="amber99sb-ildn", keep_structural_ions=True)
    assert guards["warnings"] == []


def test_cys_zn_high_risk_warning_vs_his_zn_moderate_warning(tmp_path: Path):
    # Case 1: Cys-ZN zinc-finger pocket (2 CYS:SG + 1 HIS:NE2)
    cys_pdb = tmp_path / "cys_zn.pdb"
    cys_pdb.write_text(
        "\n".join([
            _pdb_atom_full("ATOM", 1, "SG", "CYS", "A", 10, 2.30, 0.0, 0.0, "S"),
            _pdb_atom_full("ATOM", 2, "SG", "CYS", "A", 13, -2.35, 0.0, 0.0, "S"),
            _pdb_atom_full("ATOM", 3, "NE2", "HIS", "A", 25, 0.0, 2.05, 0.0, "N"),
            _pdb_atom_full("HETATM", 10, "ZN", "ZN", "A", 301, 0.0, 0.0, 0.0, "ZN"),
            "END",
        ]) + "\n",
        encoding="utf-8",
    )
    cys_clean = tmp_path / "cys_clean.pdb"
    cys_summary = gromacs.sanitize_pdb(cys_pdb, cys_clean, keep_structural_ions=True)
    assert cys_summary["retained_ions"][0]["is_coordination_pocket"] is True

    cys_guards = gromacs.evaluate_input_guards(
        cys_clean, cys_summary, force_field="amber99sb-ildn", keep_structural_ions=True, protonate_zn_cys=False
    )
    assert len(cys_guards["warnings"]) == 1
    w_cys = cys_guards["warnings"][0]
    assert "HIGH RISK" in w_cys
    assert "-SH" in w_cys
    assert "protonate_zn_cys=true" in w_cys
    assert "CYM" in w_cys
    assert "HID/HIE/HIP" in w_cys
    assert "MCPB.py" in w_cys

    # Case 2: His/Asp/Glu-ZN catalytic pocket (no CYS)
    his_pdb = tmp_path / "his_zn.pdb"
    his_pdb.write_text(
        "\n".join([
            _pdb_atom_full("ATOM", 1, "NE2", "HIS", "A", 94, 2.05, 0.0, 0.0, "N"),
            _pdb_atom_full("ATOM", 2, "NE2", "HIS", "A", 96, -2.05, 0.0, 0.0, "N"),
            _pdb_atom_full("ATOM", 3, "OD1", "ASP", "A", 119, 0.0, 2.10, 0.0, "O"),
            _pdb_atom_full("HETATM", 10, "ZN", "ZN", "A", 301, 0.0, 0.0, 0.0, "ZN"),
            "END",
        ]) + "\n",
        encoding="utf-8",
    )
    his_clean = tmp_path / "his_clean.pdb"
    his_summary = gromacs.sanitize_pdb(his_pdb, his_clean, keep_structural_ions=True)
    assert his_summary["retained_ions"][0]["is_coordination_pocket"] is True

    his_guards = gromacs.evaluate_input_guards(
        his_clean, his_summary, force_field="amber99sb-ildn", keep_structural_ions=True, protonate_zn_cys=False
    )
    assert len(his_guards["warnings"]) == 1
    w_his = his_guards["warnings"][0]
    assert "HIGH RISK" not in w_his
    assert "-SH" not in w_his
    assert "HID/HIE/HIP" in w_his
    assert "custom_itp" in w_his


def test_apply_zn_cys_to_cym_converts_only_pocket_coordinating_cys(tmp_path: Path):
    source = tmp_path / "zinc_finger.pdb"
    lines = [
        # Pocket-coordinating CYS 10 and CYS 13 (both have CA and SG)
        _pdb_atom_full("ATOM", 1, "CA", "CYS", "A", 10, 3.5, 0.0, 0.0, "C"),
        _pdb_atom_full("ATOM", 2, "SG", "CYS", "A", 10, 2.3, 0.0, 0.0, "S"),
        _pdb_atom_full("ATOM", 3, "CA", "CYS", "A", 13, -3.5, 0.0, 0.0, "C"),
        _pdb_atom_full("ATOM", 4, "SG", "CYS", "A", 13, -2.3, 0.0, 0.0, "S"),
        _pdb_atom_full("ATOM", 5, "NE2", "HIS", "A", 25, 0.0, 2.1, 0.0, "N"),
        # Distant non-coordinating CYS 80 (must remain CYS)
        _pdb_atom_full("ATOM", 6, "CA", "CYS", "A", 80, 20.0, 20.0, 20.0, "C"),
        _pdb_atom_full("ATOM", 7, "SG", "CYS", "A", 80, 21.5, 20.0, 20.0, "S"),
        # Pocket ZN at origin
        _pdb_atom_full("HETATM", 10, "ZN", "ZN", "A", 301, 0.0, 0.0, 0.0, "ZN"),
        "END",
    ]
    source.write_text("\n".join(lines) + "\n", encoding="utf-8")
    clean = tmp_path / "clean.pdb"

    summary = gromacs.sanitize_pdb(source, clean, keep_structural_ions=True)
    # sanitize_pdb itself must stay pure and NOT convert CYS to CYM
    assert "CYM" not in clean.read_text(encoding="utf-8")

    converted = gromacs.apply_zn_cys_to_cym(clean, summary["retained_ions"])
    assert converted == [
        {"chain": "A", "resseq": "10", "orig_resname": "CYS", "new_resname": "CYM"},
        {"chain": "A", "resseq": "13", "orig_resname": "CYS", "new_resname": "CYM"},
    ]

    out_lines = clean.read_text(encoding="utf-8").splitlines()
    atom_lines = [ln for ln in out_lines if ln.startswith("ATOM")]
    for ln in atom_lines:
        assert len(ln) == 80
        resseq = ln[22:26].strip()
        resname = ln[17:20].strip()
        if resseq in ("10", "13"):
            assert resname == "CYM"
        elif resseq == "80":
            assert resname == "CYS"

    cym_warnings = gromacs.zn_cys_to_cym_warnings(converted)
    assert len(cym_warnings) == 1
    assert "CYM" in cym_warnings[0]
    assert "genion -neutral" in cym_warnings[0]
    assert "HID/HIE/HIP" in cym_warnings[0]


def test_custom_itp_and_zip_duplicate_ion_moleculetype_conflict_fails_fast(tmp_path: Path):
    source = tmp_path / "receptor_zn.pdb"
    source.write_text(
        "\n".join([
            _pdb_atom_full("ATOM", 1, "CA", "ALA", "A", 1, 0.0, 0.0, 0.0, "C"),
            _pdb_atom_full("HETATM", 10, "ZN", "ZN", "A", 301, 2.0, 2.0, 2.0, "ZN"),
            "END",
        ]) + "\n",
        encoding="utf-8",
    )
    clean = tmp_path / "clean.pdb"
    summary = gromacs.sanitize_pdb(source, clean, keep_structural_ions=True)

    # Direct custom_itp defining ZN moleculetype -> SystemExit
    conflict_itp = tmp_path / "metal.itp"
    conflict_itp.write_text(
        "; custom zinc topology\n[ moleculetype ]\n; Name nrexcl\nZN 1\n",
        encoding="utf-8",
    )
    with pytest.raises(SystemExit, match=r"duplicate \[ moleculetype \] conflict.*ZN"):
        gromacs.evaluate_input_guards(
            clean,
            summary,
            custom_itp=conflict_itp,
            force_field="amber99sb-ildn",
            keep_structural_ions=True,
        )

    # custom_zip containing an .itp defining ZN -> SystemExit
    conflict_zip = tmp_path / "bundle.zip"
    with zipfile.ZipFile(conflict_zip, "w") as zf:
        zf.writestr("nested/zn.itp", "[ moleculetype ]\nzn 1\n")
    with pytest.raises(SystemExit, match=r"duplicate \[ moleculetype \] conflict.*ZN"):
        gromacs.evaluate_input_guards(
            clean,
            summary,
            custom_zip=conflict_zip,
            force_field="amber99sb-ildn",
            keep_structural_ions=True,
        )

    # Non-conflicting custom_itp (LIG only) passes cleanly
    ok_itp = tmp_path / "lig.itp"
    ok_itp.write_text("[ moleculetype ]\nLIG 3\n", encoding="utf-8")
    guards = gromacs.evaluate_input_guards(
        clean,
        summary,
        custom_itp=ok_itp,
        force_field="amber99sb-ildn",
        keep_structural_ions=True,
    )
    assert [i["resname"] for i in guards["retained_ions"]] == ["ZN"]


def test_main_emits_retained_ions_and_converted_cym_in_metadata_and_report(tmp_path: Path, monkeypatch):
    input_dir = tmp_path / "input"
    input_dir.mkdir()
    (input_dir / "protein.pdb").write_text(
        _pdb_atom_full("ATOM", 1, "CA", "ALA", "A", 1, 0.0, 0.0, 0.0, "C") + "\nEND\n",
        encoding="utf-8",
    )
    output_dir = tmp_path / "out"
    output_dir.mkdir()
    params_path = tmp_path / "params.json"
    params_path.write_text(json.dumps({
        "input_files": {"protein_pdb": "protein.pdb"},
        "params": {
            "nsteps": 2500,
            "dt": 0.002,
            "temperature": 300.0,
            "keep_structural_ions": True,
            "protonate_zn_cys": True,
        },
    }), encoding="utf-8")

    retained_ions = [
        {
            "resname": "ZN",
            "atom_name": "ZN",
            "chain": "I",
            "resseq": "1",
            "element": "Zn",
            "orig_chain": "A",
            "orig_resseq": "301",
            "coordinating_residues": [
                {"resname": "CYS", "chain": "A", "resseq": "10", "atom": "SG", "element": "S", "distance_angstrom": 2.3},
                {"resname": "CYS", "chain": "A", "resseq": "13", "atom": "SG", "element": "S", "distance_angstrom": 2.35},
                {"resname": "HIS", "chain": "A", "resseq": "25", "atom": "NE2", "element": "N", "distance_angstrom": 2.1},
            ],
            "coordination_count": 3,
            "is_coordination_pocket": True,
        }
    ]
    converted_cym = [
        {"chain": "A", "resseq": "10", "orig_resname": "CYS", "new_resname": "CYM"},
        {"chain": "A", "resseq": "13", "orig_resname": "CYS", "new_resname": "CYM"},
    ]
    captured_kwargs = {}

    def fake_run_pipeline(protein, work, **kwargs):
        captured_kwargs.update(kwargs)
        work.mkdir(parents=True, exist_ok=True)
        (work / "topology.pdb").write_text("ATOM      1  CA  ALA A   1       0.000   0.000   0.000\n", encoding="utf-8")
        (work / "trajectory.dcd").write_bytes(b"dcd")
        xtc = work / "md.xtc"
        xtc.write_bytes(b"xtc")
        gro = work / "md.gro"
        gro.write_text("gro\n", encoding="utf-8")
        return {
            "duration_ns": 5.0,
            "trajectory_xtc": str(xtc),
            "trajectory_gro": str(gro),
            "ligand": None,
            "warnings": [],
            "dropped_hetero_ligands": [],
            "dropped_ions": [],
            "dropped_cofactors": [],
            "keep_structural_ions": True,
            "protonate_zn_cys": True,
            "retained_ions": retained_ions,
            "converted_cym_residues": converted_cym,
            "ligand_receptor_min_distance_angstrom": None,
            "ligand_fragment_min_distances_angstrom": None,
        }

    monkeypatch.setattr(gromacs, "run_pipeline", fake_run_pipeline)
    monkeypatch.setattr(gromacs, "write_analysis_csv", lambda work, target, **kw: Path(target).write_text("time\n"))
    monkeypatch.setattr(gromacs, "write_rmsf_csv", lambda *args, **kwargs: False)
    monkeypatch.setattr(
        gromacs, "run_interactions_postprocess",
        lambda *args, **kwargs: {"mode": "skipped", "engine": "skipped", "summary": {}},
    )
    monkeypatch.setattr(
        gromacs, "run_trajectory_movie_postprocess",
        lambda *args, **kwargs: gromacs._empty_movie_summary([]),
    )
    monkeypatch.setattr(sys, "argv", [
        "gromacs_platform.py", "--task-id", "t362",
        "--input-dir", str(input_dir), "--output-dir", str(output_dir),
        "--params-json", str(params_path), "--work-dir", str(tmp_path / "work"),
    ])

    class _ExitCalled(Exception):
        pass

    monkeypatch.setattr(gromacs.os, "_exit", lambda code: (_ for _ in ()).throw(_ExitCalled(code)))
    with pytest.raises(_ExitCalled):
        gromacs.main()

    assert captured_kwargs["keep_structural_ions"] is True
    assert captured_kwargs["protonate_zn_cys"] is True

    metadata = json.loads((output_dir / "artifacts" / "metadata.json").read_text(encoding="utf-8"))
    report = json.loads((output_dir / "artifacts" / "report.json").read_text(encoding="utf-8"))
    for payload in (metadata, report):
        assert payload["keep_structural_ions"] is True
        assert payload["protonate_zn_cys"] is True
        assert payload["retained_ions"] == retained_ions
        assert payload["converted_cym_residues"] == converted_cym
