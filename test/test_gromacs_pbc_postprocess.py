"""Unit tests for GROMACS 3-step PBC post-processing and movie rot+trans fitting."""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
IMAGE_DIR = REPO_ROOT / "deploy" / "model-images" / "k8s" / "gromacs"

if str(IMAGE_DIR) not in sys.path:
    sys.path.insert(0, str(IMAGE_DIR))

_spec = importlib.util.spec_from_file_location(
    "gromacs_platform_pbc_postprocess", IMAGE_DIR / "gromacs_platform.py"
)
gromacs = importlib.util.module_from_spec(_spec)
assert _spec.loader is not None
sys.modules[_spec.name] = gromacs
_spec.loader.exec_module(gromacs)


PDB_MINIMAL = (
    "ATOM      1  N   ALA A   1       0.000   0.000   0.000  1.00  0.00           N\n"
    "ATOM      2  CA  ALA A   1       1.458   0.000   0.000  1.00  0.00           C\n"
    "ATOM      3  C   ALA A   1       2.009   1.420   0.000  1.00  0.00           C\n"
    "ATOM      4  O   ALA A   1       1.251   2.390   0.000  1.00  0.00           O\n"
    "END\n"
)


def _seed_md_outputs(work: Path) -> None:
    work.mkdir(parents=True, exist_ok=True)
    (work / "md.tpr").write_bytes(b"tpr")
    (work / "md.xtc").write_bytes(b"raw-xtc")
    (work / "md.gro").write_text("raw-gro\n", encoding="utf-8")


def test_center_pbc_trajectory_apo_three_step_sequence_and_cleanup(tmp_path: Path, monkeypatch):
    work = tmp_path / "work"
    _seed_md_outputs(work)
    calls: list[tuple[list[str], str | None]] = []

    def fake_run(cmd: list[str], cwd: Path, stdin_text: str | None = None) -> str:
        calls.append((list(cmd), stdin_text))
        if "-o" in cmd:
            out_name = cmd[cmd.index("-o") + 1]
            (cwd / out_name).write_bytes(b"out")
        return ""

    monkeypatch.setattr(gromacs, "run", fake_run)

    xtc, gro = gromacs.center_pbc_trajectory(work)

    assert xtc == work / "md_pbc.xtc"
    assert gro == work / "md_pbc.gro"
    assert len(calls) == 5

    # Step 1: -pbc whole on md.xtc
    cmd1, stdin1 = calls[0]
    assert cmd1[1] == "trjconv"
    assert "-f" in cmd1 and cmd1[cmd1.index("-f") + 1] == "md.xtc"
    assert cmd1[cmd1.index("-o") + 1] == "md_whole.xtc"
    assert cmd1[cmd1.index("-pbc") + 1] == "whole"
    assert stdin1 == "System\n"

    # Step 2: -pbc nojump on md_whole.xtc
    cmd2, stdin2 = calls[1]
    assert cmd2[1] == "trjconv"
    assert cmd2[cmd2.index("-f") + 1] == "md_whole.xtc"
    assert cmd2[cmd2.index("-o") + 1] == "md_nojump.xtc"
    assert cmd2[cmd2.index("-pbc") + 1] == "nojump"
    assert stdin2 == "System\n"

    # Step 3: -center on md_nojump.xtc WITHOUT -pbc mol
    cmd3, stdin3 = calls[2]
    assert cmd3[1] == "trjconv"
    assert cmd3[cmd3.index("-f") + 1] == "md_nojump.xtc"
    assert cmd3[cmd3.index("-o") + 1] == "md_pbc.xtc"
    assert "-center" in cmd3
    assert "-pbc" not in cmd3
    assert "mol" not in cmd3
    assert "-n" not in cmd3
    assert stdin3 == "Protein\nSystem\n"

    # Gro step 1 & 2: whole -> center without -pbc mol
    cmd4, stdin4 = calls[3]
    assert cmd4[cmd4.index("-f") + 1] == "md.gro"
    assert cmd4[cmd4.index("-o") + 1] == "md_whole.gro"
    assert cmd4[cmd4.index("-pbc") + 1] == "whole"
    assert stdin4 == "System\n"

    cmd5, stdin5 = calls[4]
    assert cmd5[cmd5.index("-f") + 1] == "md_whole.gro"
    assert cmd5[cmd5.index("-o") + 1] == "md_pbc.gro"
    assert "-center" in cmd5
    assert "-pbc" not in cmd5
    assert "mol" not in cmd5
    assert stdin5 == "Protein\nSystem\n"

    # Intermediates cleaned up, final outputs preserved
    assert not (work / "md_whole.xtc").exists()
    assert not (work / "md_nojump.xtc").exists()
    assert not (work / "md_whole.gro").exists()
    assert (work / "md_pbc.xtc").is_file()
    assert (work / "md_pbc.gro").is_file()


def test_center_pbc_trajectory_complex_builds_ndx_and_centers_combined_group(tmp_path: Path, monkeypatch):
    work = tmp_path / "work"
    _seed_md_outputs(work)
    calls: list[tuple[list[str], str | None]] = []

    def fake_run(cmd: list[str], cwd: Path, stdin_text: str | None = None) -> str:
        calls.append((list(cmd), stdin_text))
        if cmd[1] == "make_ndx":
            out_name = cmd[cmd.index("-o") + 1]
            (cwd / out_name).write_text(
                "[ System ]\n1 2 3\n[ Protein ]\n1 2\n[ LIG ]\n3\n[ Protein_LIG ]\n1 2 3\n",
                encoding="utf-8",
            )
            return ""
        if "-o" in cmd:
            out_name = cmd[cmd.index("-o") + 1]
            (cwd / out_name).write_bytes(b"out")
        return ""

    monkeypatch.setattr(gromacs, "run", fake_run)

    xtc, gro = gromacs.center_pbc_trajectory(work, ligand_resname="LIG")

    assert xtc == work / "md_pbc.xtc"
    assert gro == work / "md_pbc.gro"
    assert len(calls) == 6

    # make_ndx call
    ndx_cmd, ndx_stdin = calls[0]
    assert ndx_cmd[1] == "make_ndx"
    assert ndx_cmd[ndx_cmd.index("-f") + 1] == "md.tpr"
    assert ndx_cmd[ndx_cmd.index("-o") + 1] == "pbc_index.ndx"
    assert ndx_stdin == '"Protein" | r LIG\nq\n'

    # Step 3 (xtc center) uses -n pbc_index.ndx and parsed Protein_LIG group
    step3_cmd, step3_stdin = calls[3]
    assert "-center" in step3_cmd
    assert "-pbc" not in step3_cmd
    assert step3_cmd[step3_cmd.index("-n") + 1] == "pbc_index.ndx"
    assert step3_stdin == "Protein_LIG\nSystem\n"

    # Gro center uses -n pbc_index.ndx and parsed Protein_LIG group
    gro_center_cmd, gro_center_stdin = calls[5]
    assert "-center" in gro_center_cmd
    assert "-pbc" not in gro_center_cmd
    assert gro_center_cmd[gro_center_cmd.index("-n") + 1] == "pbc_index.ndx"
    assert gro_center_stdin == "Protein_LIG\nSystem\n"

    assert not (work / "md_whole.xtc").exists()
    assert not (work / "md_nojump.xtc").exists()
    assert not (work / "md_whole.gro").exists()


def test_center_pbc_trajectory_falls_back_to_protein_when_make_ndx_fails(tmp_path: Path, monkeypatch, capsys):
    work = tmp_path / "work"
    _seed_md_outputs(work)
    calls: list[tuple[list[str], str | None]] = []

    def fake_run(cmd: list[str], cwd: Path, stdin_text: str | None = None) -> str:
        calls.append((list(cmd), stdin_text))
        if cmd[1] == "make_ndx":
            raise SystemExit("make_ndx failed: empty group")
        if "-o" in cmd:
            out_name = cmd[cmd.index("-o") + 1]
            (cwd / out_name).write_bytes(b"out")
        return ""

    monkeypatch.setattr(gromacs, "run", fake_run)

    xtc, gro = gromacs.center_pbc_trajectory(work, ligand_resname="LIG")

    assert xtc == work / "md_pbc.xtc"
    assert gro == work / "md_pbc.gro"
    # Step 3 fell back to Protein without -n
    step3_cmd, step3_stdin = calls[3]
    assert "-n" not in step3_cmd
    assert step3_stdin == "Protein\nSystem\n"
    assert "falling back to Protein centering" in capsys.readouterr().out


def test_center_pbc_trajectory_falls_back_to_protein_when_ndx_lacks_combined_group(tmp_path: Path, monkeypatch):
    work = tmp_path / "work"
    _seed_md_outputs(work)
    calls: list[tuple[list[str], str | None]] = []

    def fake_run(cmd: list[str], cwd: Path, stdin_text: str | None = None) -> str:
        calls.append((list(cmd), stdin_text))
        if cmd[1] == "make_ndx":
            out_name = cmd[cmd.index("-o") + 1]
            # Ligand residue missing from tpr -> no combined group created
            (cwd / out_name).write_text("[ System ]\n1 2\n[ Protein ]\n1 2\n", encoding="utf-8")
            return ""
        if "-o" in cmd:
            out_name = cmd[cmd.index("-o") + 1]
            (cwd / out_name).write_bytes(b"out")
        return ""

    monkeypatch.setattr(gromacs, "run", fake_run)

    xtc, gro = gromacs.center_pbc_trajectory(work, ligand_resname="UNL")

    assert xtc == work / "md_pbc.xtc"
    assert gro == work / "md_pbc.gro"
    step3_cmd, step3_stdin = calls[3]
    assert "-n" not in step3_cmd
    assert step3_stdin == "Protein\nSystem\n"


def test_center_pbc_trajectory_falls_back_to_raw_and_cleans_up_on_trjconv_failure(tmp_path: Path, monkeypatch, capsys):
    work = tmp_path / "work"
    _seed_md_outputs(work)

    def fake_run(cmd: list[str], cwd: Path, stdin_text: str | None = None) -> str:
        if "-pbc" in cmd and cmd[cmd.index("-pbc") + 1] == "whole":
            out_name = cmd[cmd.index("-o") + 1]
            (cwd / out_name).write_bytes(b"partial-whole")
            return ""
        raise SystemExit("trjconv nojump failed")

    monkeypatch.setattr(gromacs, "run", fake_run)

    xtc, gro = gromacs.center_pbc_trajectory(work)

    assert xtc == work / "md.xtc"
    assert gro == work / "md.gro"
    assert not (work / "md_whole.xtc").exists()
    assert not (work / "md_nojump.xtc").exists()
    assert not (work / "md_whole.gro").exists()
    assert "PBC centering skipped" in capsys.readouterr().out


def test_prepare_movie_trajectory_success_and_fallback(tmp_path: Path, monkeypatch, capsys):
    work = tmp_path / "work"
    _seed_md_outputs(work)
    source_xtc = work / "md_pbc.xtc"
    source_xtc.write_bytes(b"pbc-xtc")
    calls: list[tuple[list[str], str | None]] = []

    def fake_run_ok(cmd: list[str], cwd: Path, stdin_text: str | None = None) -> str:
        calls.append((list(cmd), stdin_text))
        out_name = cmd[cmd.index("-o") + 1]
        (cwd / out_name).write_bytes(b"fit-xtc")
        return ""

    monkeypatch.setattr(gromacs, "run", fake_run_ok)
    movie_xtc, fitted = gromacs.prepare_movie_trajectory(work, source_xtc)

    assert fitted is True
    assert movie_xtc == work / "md_movie_fit.xtc"
    assert movie_xtc.is_file()
    assert len(calls) == 1
    cmd, stdin = calls[0]
    assert cmd[1] == "trjconv"
    assert cmd[cmd.index("-s") + 1] == "md.tpr"
    assert cmd[cmd.index("-f") + 1] == "md_pbc.xtc"
    assert cmd[cmd.index("-o") + 1] == "md_movie_fit.xtc"
    assert cmd[cmd.index("-fit") + 1] == "rot+trans"
    assert stdin == "Backbone\nSystem\n"

    # Failure path falls back cleanly and removes partial output
    def fake_run_fail(cmd: list[str], cwd: Path, stdin_text: str | None = None) -> str:
        out_name = cmd[cmd.index("-o") + 1]
        (cwd / out_name).write_bytes(b"corrupt")
        raise SystemExit("no Backbone group")

    monkeypatch.setattr(gromacs, "run", fake_run_fail)
    fallback_xtc, fitted_fail = gromacs.prepare_movie_trajectory(work, source_xtc)

    assert fitted_fail is False
    assert fallback_xtc == source_xtc
    assert not (work / "md_movie_fit.xtc").exists()
    assert "movie rot+trans fit skipped" in capsys.readouterr().out


@pytest.mark.parametrize("fit_succeeds", [True, False])
def test_main_uses_movie_fit_and_records_pbc_and_fit_fields(tmp_path: Path, monkeypatch, fit_succeeds: bool):
    input_dir = tmp_path / "input"
    input_dir.mkdir()
    (input_dir / "protein.pdb").write_text(PDB_MINIMAL, encoding="utf-8")
    output_dir = tmp_path / "out"
    output_dir.mkdir()
    params_path = tmp_path / "params.json"
    params_path.write_text(
        json.dumps({
            "input_files": {"protein_pdb": "protein.pdb"},
            "params": {"nsteps": 1000, "dt": 0.002, "temperature": 300.0},
        }),
        encoding="utf-8",
    )

    seen_interaction_xtc: list[Path] = []
    seen_movie_xtc: list[Path] = []
    fit_file_holder: list[Path] = []

    def fake_run_pipeline(protein, work, **kwargs):
        work.mkdir(parents=True, exist_ok=True)
        (work / "topology.pdb").write_text(PDB_MINIMAL, encoding="utf-8")
        (work / "trajectory.dcd").write_bytes(b"dcd")
        xtc = work / ("md_pbc.xtc" if fit_succeeds else "md.xtc")
        xtc.write_bytes(b"xtc")
        gro = work / ("md_pbc.gro" if fit_succeeds else "md.gro")
        gro.write_text("gro\n", encoding="utf-8")
        return {
            "duration_ns": 2.0,
            "trajectory_xtc": str(xtc),
            "trajectory_gro": str(gro),
            "pbc_mode": "whole_nojump_center" if fit_succeeds else "raw",
            "ligand": None,
        }

    def fake_prepare_movie(work: Path, source_xtc: Path):
        if fit_succeeds:
            fitted_path = work / "md_movie_fit.xtc"
            fitted_path.write_bytes(b"fit-xtc")
            fit_file_holder.append(fitted_path)
            return fitted_path, True
        return source_xtc, False

    def fake_interactions(topology_pdb, trajectory_path, out_dir, **kwargs):
        seen_interaction_xtc.append(Path(trajectory_path))
        return {"mode": "skipped", "engine": "skipped", "summary": {}}

    def fake_movie(topology_pdb, trajectory_path, out_dir, **kwargs):
        seen_movie_xtc.append(Path(trajectory_path))
        target = Path(out_dir) / "trajectory_movie.pdb"
        target.write_text("MODEL     1\nENDMDL\nEND\n", encoding="utf-8")
        return {
            "written": True,
            "movie_frames": 1,
            "total_source_frames": 1,
            "movie_stride": 1,
            "frame_indices": [0],
            "frame_times_ps": [0.0],
            "atom_count": 4,
            "desolvated": False,
            "aligned": True,
            "conect_count": 0,
            "size_bytes": target.stat().st_size,
            "warnings": [],
        }

    monkeypatch.setattr(gromacs, "run_pipeline", fake_run_pipeline)
    monkeypatch.setattr(gromacs, "write_analysis_csv", lambda work, target, **kw: Path(target).write_text("time\n"))
    monkeypatch.setattr(gromacs, "write_rmsf_csv", lambda *args, **kwargs: False)
    monkeypatch.setattr(gromacs, "run_interactions_postprocess", fake_interactions)
    monkeypatch.setattr(gromacs, "prepare_movie_trajectory", fake_prepare_movie)
    monkeypatch.setattr(gromacs, "run_trajectory_movie_postprocess", fake_movie)
    monkeypatch.setattr(sys, "argv", [
        "gromacs_platform.py",
        "--task-id", "t369",
        "--input-dir", str(input_dir),
        "--output-dir", str(output_dir),
        "--params-json", str(params_path),
        "--work-dir", str(tmp_path / "work"),
    ])

    class _ExitCalled(Exception):
        pass

    monkeypatch.setattr(gromacs.os, "_exit", lambda code: (_ for _ in ()).throw(_ExitCalled(code)))
    with pytest.raises(_ExitCalled):
        gromacs.main()

    metadata = json.loads((output_dir / "artifacts" / "metadata.json").read_text(encoding="utf-8"))
    report = json.loads((output_dir / "artifacts" / "report.json").read_text(encoding="utf-8"))

    if fit_succeeds:
        assert seen_interaction_xtc[0].name == "md_pbc.xtc"
        assert seen_movie_xtc[0].name == "md_movie_fit.xtc"
        assert not fit_file_holder[0].exists()  # cleaned up after movie postprocess
        for payload in (metadata, report):
            assert payload["pbc_mode"] == "whole_nojump_center"
            assert payload["movie_rot_trans_fit"] is True
    else:
        assert seen_interaction_xtc[0].name == "md.xtc"
        assert seen_movie_xtc[0].name == "md.xtc"
        for payload in (metadata, report):
            assert payload["pbc_mode"] == "raw"
            assert payload["movie_rot_trans_fit"] is False
