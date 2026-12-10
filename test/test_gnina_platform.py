"""GNINA 镜像的对接契约回归（``deploy/model-images/k8s/gnina/gnina_platform.py``）。

锁四件事：

1. 盒子只能来自「显式中心 → 模板配体 → 口袋中心」，三者都没有时必须明确失败，
   不允许回退到「全蛋白中心 / 待对接配体质心」的盲对接；
2. 四种运行模式（``dock`` / ``template_dock`` / ``minimize`` / ``score_only``）的
   GNINA 命令行参数正确，``device=cpu`` 与无 NVIDIA 设备时追加 ``--no_gpu``；
3. GNINA 输出 SDF 属性（``minimizedAffinity`` / ``CNNscore`` / ``CNNaffinity``）与
   stdout 评分表都能解析成统一字段；
4. ``example/gnina/tool-package/tool.yaml`` 是合法的 ToolPackage v2 离线模板。
"""

from __future__ import annotations

import csv
import importlib.util
import json
import math
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
GNINA_DIR = REPO_ROOT / "deploy" / "model-images" / "k8s" / "gnina"
PACKAGE_ROOT = REPO_ROOT / "example" / "gnina" / "tool-package"

_spec = importlib.util.spec_from_file_location(
    "gnina_platform_under_test", GNINA_DIR / "gnina_platform.py"
)
gnina = importlib.util.module_from_spec(_spec)
assert _spec.loader is not None
# ``@dataclass`` 需要模块已在 sys.modules 里（否则 dataclasses 解析注解时拿到 None）。
sys.modules[_spec.name] = gnina
_spec.loader.exec_module(gnina)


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


def _box(**kwargs):
    defaults = dict(
        receptor=Path("/work/receptor.pdbqt"),
        ligand=Path("/work/ligand_1.sdf"),
        output=Path("/work/poses_1.sdf"),
        mode="dock",
        box=gnina.BoxPlan(source="explicit", center=(1.0, 2.0, 3.0)),
    )
    defaults.update(kwargs)
    return gnina.build_gnina_command(**defaults)


def _flag_value(command: list[str], flag: str) -> str | None:
    if flag not in command:
        return None
    index = command.index(flag)
    return command[index + 1] if index + 1 < len(command) else None


# ---------------------------------------------------------------- 命令行组装


def test_dock_command_uses_explicit_box():
    command = _box(mode="dock")

    assert command[0] == "gnina"
    # 用 str(Path(...)) 比较：Windows 上分隔符会被规整成反斜杠。
    assert _flag_value(command, "--receptor") == str(Path("/work/receptor.pdbqt"))
    assert _flag_value(command, "--ligand") == str(Path("/work/ligand_1.sdf"))
    assert _flag_value(command, "--out") == str(Path("/work/poses_1.sdf"))
    assert _flag_value(command, "--center_x") == "1.000"
    assert _flag_value(command, "--center_y") == "2.000"
    assert _flag_value(command, "--center_z") == "3.000"
    assert _flag_value(command, "--size_x") == "22.000"
    assert _flag_value(command, "--exhaustiveness") == "8"
    assert _flag_value(command, "--num_modes") == "9"
    assert _flag_value(command, "--seed") == "42"
    assert _flag_value(command, "--cnn_scoring") == "rescore"
    # 常规对接不做局部优化，也不做原位重打分
    assert "--minimize" not in command
    assert "--score_only" not in command
    assert "--no_gpu" not in command


def test_template_dock_uses_autobox_and_minimize(tmp_path: Path):
    template = tmp_path / "template.sdf"
    template.write_text("$$$$\n", encoding="utf-8")
    box = gnina.BoxPlan(
        source="template_ligand",
        autobox_ligand=template,
        autobox_add=6.0,
    )

    command = _box(mode="template_dock", box=box, cnn_scoring="refinement")

    assert _flag_value(command, "--autobox_ligand") == str(template)
    assert _flag_value(command, "--autobox_add") == "6.000"
    assert "--center_x" not in command
    assert "--size_x" not in command
    assert "--minimize" in command
    assert "--score_only" not in command
    assert _flag_value(command, "--cnn_scoring") == "refinement"


def test_minimize_command_uses_minimize_only():
    command = _box(mode="minimize")
    assert "--minimize" in command
    assert "--score_only" not in command


def test_score_only_command_uses_score_only():
    command = _box(mode="score_only")
    assert "--score_only" in command
    assert "--minimize" not in command


def test_no_gpu_flag_and_cpu_count():
    command = _box(mode="dock", no_gpu=True, cpu_count=6)
    assert "--no_gpu" in command
    assert _flag_value(command, "--cpu") == "6"


def test_unknown_mode_and_scoring_are_rejected():
    with pytest.raises(SystemExit):
        _box(mode="blind")
    with pytest.raises(SystemExit):
        _box(cnn_scoring="magic")


def test_resolve_no_gpu_modes():
    assert gnina.resolve_no_gpu("cpu") is True
    assert gnina.resolve_no_gpu("gpu") is False
    assert gnina.resolve_no_gpu("cuda") is False
    assert gnina.resolve_no_gpu("cuda:0") is False
    assert gnina.resolve_no_gpu("auto", gpu_available=True) is False
    assert gnina.resolve_no_gpu("auto", gpu_available=False) is True
    # 空值按 auto 处理：无 GPU 时走 CPU
    assert gnina.resolve_no_gpu("", gpu_available=False) is True
    with pytest.raises(SystemExit):
        gnina.resolve_no_gpu("tpu")


# ---------------------------------------------------------------- 盒子优先级


def test_explicit_center_beats_template_and_pocket(tmp_path: Path):
    receptor = _receptor_pdb(tmp_path / "protein.pdb")
    pocket = _receptor_pdb(tmp_path / "pocket.pdb")
    template = tmp_path / "template.sdf"
    template.write_text("$$$$\n", encoding="utf-8")

    plan = gnina.resolve_box_plan(
        {"center_x": 1.5, "center_y": "2.5", "center_z": 3},
        pocket_file=pocket,
        template_ligand=template,
        receptor_pdb=receptor,
    )

    assert plan.source == "explicit"
    assert plan.center == (1.5, 2.5, 3.0)
    assert plan.autobox_ligand is None


def test_template_ligand_used_when_center_absent(tmp_path: Path):
    receptor = _receptor_pdb(tmp_path / "protein.pdb")
    pocket = _receptor_pdb(tmp_path / "pocket.pdb")
    template = tmp_path / "template.sdf"
    template.write_text("$$$$\n", encoding="utf-8")

    plan = gnina.resolve_box_plan(
        {}, pocket_file=pocket, template_ligand=template, receptor_pdb=receptor
    )

    assert plan.source == "template_ligand"
    assert plan.autobox_ligand == template
    assert plan.center is None
    assert plan.autobox_add == 4.0


def test_non_finite_center_falls_through_to_template(tmp_path: Path):
    """NaN / inf / 缺轴 / 空串都算「没提供」，不能拼出半个中心。"""
    template = tmp_path / "template.sdf"
    template.write_text("$$$$\n", encoding="utf-8")

    for params in (
        {"center_x": float("nan"), "center_y": 0.0, "center_z": 0.0},
        {"center_x": float("inf"), "center_y": 0.0, "center_z": 0.0},
        {"center_x": 1.0, "center_y": 2.0},
        {"center_x": "", "center_y": "", "center_z": ""},
    ):
        plan = gnina.resolve_box_plan(params, template_ligand=template)
        assert plan.source == "template_ligand"


def test_pocket_center_used_when_no_template(tmp_path: Path):
    pocket = _receptor_pdb(tmp_path / "pocket.pdb")

    plan = gnina.resolve_box_plan({}, pocket_file=pocket, box_size=18.0)

    assert plan.source == "pocket"
    assert plan.center is not None
    assert all(math.isfinite(value) for value in plan.center)
    assert plan.size == (18.0, 18.0, 18.0)


def test_box_without_any_source_fails_loudly():
    """没有显式中心、没有模板配体、没有口袋文件时，宁可直接失败也不盲对接。"""
    with pytest.raises(SystemExit) as excinfo:
        gnina.resolve_box_plan({})
    message = str(excinfo.value).lower()
    assert "docking box is undefined" in message
    assert "template" in message
    assert "pocket" in message


def test_box_never_falls_back_to_receptor_center(tmp_path: Path):
    """受体存在但没有盒子依据时仍然失败——受体坐标不是开盒依据。"""
    receptor = _receptor_pdb(tmp_path / "protein.pdb")
    with pytest.raises(SystemExit):
        gnina.resolve_box_plan({}, receptor_pdb=receptor)


def test_center_outside_receptor_bounds_fails(tmp_path: Path):
    receptor = _receptor_pdb(tmp_path / "protein.pdb")
    with pytest.raises(SystemExit, match="outside receptor bounds"):
        gnina.resolve_box_plan(
            {"center_x": 12.0, "center_y": 12.0, "center_z": 1000.0},
            receptor_pdb=receptor,
        )
    plan = gnina.resolve_box_plan(
        {"center_x": 12.0, "center_y": 12.0, "center_z": 12.0}, receptor_pdb=receptor
    )
    assert plan.center == (12.0, 12.0, 12.0)


def test_missing_template_file_is_reported(tmp_path: Path):
    with pytest.raises(SystemExit, match="template ligand not found"):
        gnina.resolve_box_plan({}, template_ligand=tmp_path / "nope.sdf")


# ---------------------------------------------------------------- 结果解析


def _write_scored_sdf(path: Path, props: dict[str, str]) -> Path:
    from rdkit import Chem
    from rdkit.Chem import AllChem

    mol = Chem.AddHs(Chem.MolFromSmiles("CCO"))
    assert AllChem.EmbedMolecule(mol, randomSeed=7) == 0
    mol.SetProp("_Name", "ligand_001")
    for key, value in props.items():
        mol.SetProp(key, value)
    writer = Chem.SDWriter(str(path))
    writer.write(mol)
    writer.close()
    return path


def test_parse_gnina_sdf_reads_scores(tmp_path: Path):
    pytest.importorskip("rdkit")
    path = _write_scored_sdf(
        tmp_path / "poses.sdf",
        {"minimizedAffinity": "-7.42", "CNNscore": "0.8123", "CNNaffinity": "6.913"},
    )

    records = gnina.parse_gnina_sdf(path)

    assert len(records) == 1
    record = records[0]
    assert record["minimized_affinity"] == pytest.approx(-7.42)
    assert record["cnn_score"] == pytest.approx(0.8123)
    assert record["cnn_affinity"] == pytest.approx(6.913)
    assert record["mol"].GetNumAtoms() == 9


def test_parse_gnina_sdf_accepts_snake_case_aliases(tmp_path: Path):
    pytest.importorskip("rdkit")
    path = _write_scored_sdf(
        tmp_path / "poses.sdf",
        {"minimized_affinity": "-6.5", "cnn_score": "0.5", "cnn_affinity": "5.25"},
    )

    record = gnina.parse_gnina_sdf(path)[0]

    assert record["minimized_affinity"] == pytest.approx(-6.5)
    assert record["cnn_score"] == pytest.approx(0.5)
    assert record["cnn_affinity"] == pytest.approx(5.25)


def test_parse_gnina_sdf_tolerates_missing_properties(tmp_path: Path):
    pytest.importorskip("rdkit")
    path = _write_scored_sdf(tmp_path / "poses.sdf", {})

    record = gnina.parse_gnina_sdf(path)[0]

    assert record["minimized_affinity"] is None
    assert record["cnn_score"] is None
    assert record["cnn_affinity"] is None


def test_parse_gnina_stdout_score_table():
    text = """
mode   affinity  intramol  CNNscore  CNNaffinity
1      -7.42     0.00      0.8123    6.913
2      -7.10     0.12      0.7712    6.501
"""
    rows = gnina.parse_gnina_stdout(text)

    assert len(rows) == 2
    assert rows[0]["minimized_affinity"] == pytest.approx(-7.42)
    assert rows[0]["cnn_score"] == pytest.approx(0.8123)
    assert rows[0]["cnn_affinity"] == pytest.approx(6.913)


def test_parse_gnina_stdout_key_value_lines():
    text = "minimizedAffinity: -8.10\nCNNscore = 0.9\nCNNaffinity: 7.5\n"
    rows = gnina.parse_gnina_stdout(text)

    assert len(rows) == 1
    assert rows[0]["minimized_affinity"] == pytest.approx(-8.1)
    assert rows[0]["cnn_score"] == pytest.approx(0.9)
    assert rows[0]["cnn_affinity"] == pytest.approx(7.5)


def test_parse_gnina_stdout_ignores_noise():
    assert gnina.parse_gnina_stdout("Reading receptor...\nDone.\n") == []


@pytest.mark.parametrize("mode", ["minimize", "score_only"])
def test_pose_modes_accept_missing_box(mode):
    assert gnina.resolve_box_plan({}, mode=mode) is None
    command = _box(mode=mode, box=None)
    assert f"--{mode}" in command
    assert not any(arg.startswith(("--center_", "--size_", "--autobox_")) for arg in command)
    assert gnina.resolve_box_plan(
        {"center_x": 1, "center_y": 2, "center_z": 3}, mode=mode
    ).source == "explicit"
    with pytest.raises(SystemExit, match="docking box is undefined"):
        gnina.resolve_box_plan({"center_x": 1}, mode=mode)


@pytest.mark.parametrize("mode", ["dock", "template_dock"])
def test_docking_modes_require_box(mode):
    with pytest.raises(SystemExit, match="docking box is undefined"):
        gnina.resolve_box_plan({}, mode=mode)
    with pytest.raises(SystemExit, match="docking box is undefined"):
        _box(mode=mode, box=None)


def test_parse_gnina_stdout_accepts_scientific_notation():
    expected = {
        "minimized_affinity": -1.23e-05,
        "cnn_score": 8e-2,
        "cnn_affinity": 7.5e1,
    }
    text = "Affinity: -1.23e-05 kcal/mol\nCNNscore = +.8E-1\nCNNaffinity: 7.5e+1\n"
    assert gnina.parse_gnina_stdout(text) == [pytest.approx(expected)]
    table = "1 -1.23e-05 0 +.8E-1 7.5e+1\n"
    assert gnina.parse_gnina_stdout(table) == [pytest.approx(dict(expected, mode=1))]


def test_prepare_receptor_converts_cif_before_stripping(tmp_path, monkeypatch):
    cif = tmp_path / "receptor.cif"
    cif.touch()
    calls = []

    def mock_run(command, **kwargs):
        calls.append(command[0])
        assert kwargs["timeout"] == gnina.RECEPTOR_PREP_TIMEOUT_SEC
        assert kwargs["check"] is True
        if command[0] == "obabel":
            assert command[1:4] == ["-immcif", str(cif), "-opdb"]
            _receptor_pdb(Path(command[-1]))
        else:
            assert command[0] == "mk_prepare_receptor.py"
            cleaned = Path(command[command.index("--read_pdb") + 1])
            content = cleaned.read_text(encoding="utf-8")
            assert "HOH" not in content and "LIG" not in content
            assert "MET" in content and " MSE " in content
            (tmp_path / "receptor.pdbqt").touch()

    monkeypatch.setattr(gnina.subprocess, "run", mock_run)
    receptor, removed = gnina.prepare_receptor(cif, tmp_path)
    assert receptor == tmp_path / "receptor.pdbqt"
    # Waters are removed silently. Other non-polymer heterogens are recorded.
    assert removed == ["LIG:A:301"]
    assert calls == ["obabel", "mk_prepare_receptor.py"]


@pytest.mark.parametrize("failure,match", [
    ("missing", "not installed"),
    ("invalid", "no PDB atom records"),
    ("error", "exited with 2"),
    ("timeout", "timed out"),
])
def test_prepare_receptor_rejects_failed_cif_conversion(tmp_path, monkeypatch, failure, match):
    def mock_run(command, **kwargs):
        assert command[0] == "obabel"
        if failure == "missing":
            raise FileNotFoundError
        if failure == "error":
            raise subprocess.CalledProcessError(2, command, stderr="invalid CIF")
        if failure == "timeout":
            raise subprocess.TimeoutExpired(command, kwargs["timeout"])
        Path(command[-1]).write_text("END\n", encoding="utf-8")

    monkeypatch.setattr(gnina.subprocess, "run", mock_run)
    with pytest.raises(SystemExit, match=f"cannot convert CIF receptor.*{match}"):
        gnina.prepare_receptor(tmp_path / "broken.cif", tmp_path)


def test_prepare_receptor_rejects_meeko_timeout(tmp_path, monkeypatch):
    def mock_run(command, **kwargs):
        assert command[0] == "mk_prepare_receptor.py"
        assert kwargs["timeout"] == gnina.RECEPTOR_PREP_TIMEOUT_SEC
        raise subprocess.TimeoutExpired(command, kwargs["timeout"])

    monkeypatch.setattr(gnina.subprocess, "run", mock_run)
    with pytest.raises(SystemExit, match="mk_prepare_receptor.py timed out"):
        gnina.prepare_receptor(_receptor_pdb(tmp_path / "receptor.pdb"), tmp_path)


def test_run_gnina_uses_timeout_and_logs_partial_output(tmp_path, monkeypatch):
    def mock_run(command, **kwargs):
        assert kwargs["timeout"] == 7
        raise subprocess.TimeoutExpired(command, 7, output=b"partial score", stderr=b"warning")

    monkeypatch.setenv("GNINA_CMD_TIMEOUT_SEC", "7")
    monkeypatch.setattr(gnina.subprocess, "run", mock_run)
    log = tmp_path / "gnina.log"
    with pytest.raises(RuntimeError, match="gnina timed out after 7s"):
        gnina.run_gnina(["gnina"], log)
    assert log.read_text(encoding="utf-8") == "partial score\nwarning\ngnina timed out after 7s\n"


@pytest.mark.parametrize("mode,successes", [("minimize", 0), ("minimize", 1), ("score_only", 1)])
def test_main_reports_batch_status_and_accepts_pose_input_without_box(
    tmp_path, monkeypatch, capsys, mode, successes
):
    Chem = pytest.importorskip("rdkit.Chem")
    from app.execution.standard_contracts import StandardExecutionResult

    work = tmp_path / "work"
    inputs = tmp_path / "input"
    inputs.mkdir()
    output = tmp_path / "output"
    _receptor_pdb(inputs / "protein.pdb")
    # An unrelated file must not be selected as the pose mode's pocket or template.
    (inputs / "unrelated_pocket.pdb").touch()
    params = tmp_path / "params.json"
    params.write_text(json.dumps({"params": {"mode": mode, "device": "cpu"}}), encoding="utf-8")
    monkeypatch.setattr(sys, "argv", [
        "gnina_platform.py", "--input-dir", str(inputs), "--work-dir", str(work),
        "--output-dir", str(output), "--params-json", str(params), "--device", "cuda",
    ])
    monkeypatch.setattr(gnina, "prepare_receptor", lambda *_: (work / "receptor.pdbqt", []))
    molecule = Chem.MolFromSmiles("CCO")
    ligand_count = 6 if not successes else 2
    monkeypatch.setattr(
        gnina, "load_ligands", lambda *_: [(f"ligand_{i}", molecule) for i in range(ligand_count)]
    )
    calls = []

    def mock_run(command, log):
        calls.append(command)
        if len(calls) > successes:
            raise RuntimeError("simulated GNINA failure\nerror detail")
        if mode == "minimize":
            shutil.copyfile(_flag_value(command, "--ligand"), _flag_value(command, "--out"))
        return "Affinity: -7.42\n"

    monkeypatch.setattr(gnina, "run_gnina", mock_run)
    assert gnina.main() == (0 if successes else 1)
    assert len(calls) == ligand_count
    stderr = capsys.readouterr().err
    diagnostics = [line for line in stderr.splitlines() if line.startswith("gnina batch failed")]
    assert diagnostics == ([] if successes else [
        f"gnina batch failed (0/6 docked): ligand_{i}: simulated GNINA failure error detail"
        for i in range(5)
    ])
    assert all("--no_gpu" in command for command in calls)
    assert all("--center_x" not in command and "--autobox_ligand" not in command for command in calls)
    report = json.loads((output / "artifacts" / "report.json").read_text(encoding="utf-8"))
    result = StandardExecutionResult.model_validate_json((output / "result.json").read_bytes())
    assert result.summary["status"] == report["status"] == ("succeeded" if successes else "failed")
    assert result.metrics["docked_count"] == report["docked_count"] == successes
    assert result.metrics["box_source"] is None


def test_main_keeps_distinct_poses_for_duplicate_molecule_ids(tmp_path, monkeypatch):
    Chem = pytest.importorskip("rdkit.Chem")
    inputs = tmp_path / "input"
    inputs.mkdir()
    _receptor_pdb(inputs / "protein.pdb")
    (inputs / "ligand_smiles.csv").write_text(
        "molecule_id,smiles\nduplicate,CCO\nduplicate,CC\nduplicate,CCC\n", encoding="utf-8"
    )
    output = tmp_path / "output"
    work = tmp_path / "work"
    params = tmp_path / "params.json"
    (inputs / "manifest.json").write_text(json.dumps([
        {"name": "ligand_smiles", "path": "input/ligand_smiles.csv"},
    ]), encoding="utf-8")
    params.write_text(
        json.dumps({"params": {"mode": "minimize", "device": "auto"}}), encoding="utf-8"
    )
    monkeypatch.setattr(sys, "argv", [
        "gnina_platform.py", "--input-dir", str(inputs), "--work-dir", str(work),
        "--output-dir", str(output), "--params-json", str(params), "--device", "cuda",
    ])
    monkeypatch.setattr(gnina, "prepare_receptor", lambda *_: (work / "receptor.pdbqt", []))

    def mock_run(command, log):
        assert "--no_gpu" not in command
        if log.stem == "gnina_2":
            raise RuntimeError("simulated GNINA failure")
        shutil.copyfile(_flag_value(command, "--ligand"), _flag_value(command, "--out"))
        return "Affinity: -5\n" if log.stem == "gnina_1" else "Affinity: -7\n"

    monkeypatch.setattr(gnina, "run_gnina", mock_run)
    assert gnina.main() == 0
    poses = list(Chem.SDMolSupplier(str(output / "artifacts" / "docked_poses.sdf")))
    assert [pose.GetProp("molecule_id") for pose in poses] == ["duplicate", "duplicate"]
    assert [pose.GetProp("_Name") for pose in poses] == ["duplicate#1", "duplicate#3"]
    assert [pose.GetProp("pose_id") for pose in poses] == ["duplicate#1", "duplicate#3"]
    assert [Chem.MolToSmiles(pose) for pose in poses] == ["CCO", "CCC"]
    assert [float(pose.GetProp("minimizedAffinity")) for pose in poses] == [-5.0, -7.0]
    with (output / "artifacts" / "docking_results.csv").open(newline="", encoding="utf-8") as handle:
        rows = list(csv.DictReader(handle))
    assert [(row["passes"], row["rank"], row["pose_id"]) for row in rows] == [
        ("true", "2", "duplicate#1"),
        ("false", "", ""),
        ("true", "1", "duplicate#3"),
    ]


def test_gnina_dockerfile_uses_vendored_libtorch_and_runtime_libraries():
    dockerfile = (GNINA_DIR / "Dockerfile").read_text(encoding="utf-8")
    assert "COPY vendor/libtorch.zip /tmp/libtorch.zip" in dockerfile
    assert "unzip -q /tmp/libtorch.zip -d /opt" in dockerfile
    assert "-DCMAKE_PREFIX_PATH=/opt/libtorch" in dockerfile
    assert "COPY --from=gnina-build /opt/libtorch/lib/ /opt/libtorch/lib/" in dockerfile
    assert re.search(r"\blibopenbabel7 openbabel\b", dockerfile)
    assert not re.search(r"https?://", dockerfile)


@pytest.mark.parametrize("docker_exit", [0, 42])
def test_build_script_stages_dependencies_and_cleans_up(tmp_path, docker_exit):
    bash = shutil.which("bash")
    if not bash:
        pytest.skip("Bash is unavailable")
    vendor = tmp_path / "vendor"
    vendor.mkdir()
    (vendor / "gnina-1.3.2.tar.gz").write_text("source", encoding="utf-8")
    (vendor / "libtorch.zip").write_text("libtorch", encoding="utf-8")
    completed = subprocess.run(
        [bash, "-c", r'''
            docker() {
                [[ "$#" == 4 && "$1" == build && "$2" == -t && "$3" == gnina:test ]] || return 90
                local context="$4"
                printf '%s\n' "$context" > recorded-context
                local file
                for file in Dockerfile gnina_platform.py platform_adaptor/entrypoint.sh \
                    shared/template_docking.py shared/pharmacophore.py \
                    vendor/libtorch.zip vendor/gnina-1.3.2.tar.gz; do
                    [[ -f "$context/$file" ]] || return 91
                done
                return "$EXPECTED_DOCKER_EXIT"
            }
            export -f docker
            bash "$0" -t gnina:test
            status=$?
            [[ -f recorded-context && ! -e "$(cat recorded-context)" ]] || exit 92
            exit "$status"
        ''', (GNINA_DIR / "build.sh").as_posix()],
        cwd=tmp_path,
        env=dict(os.environ, GNINA_VENDOR_DIR="vendor", EXPECTED_DOCKER_EXIT=str(docker_exit)),
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert completed.returncode == docker_exit, completed.stdout + completed.stderr


def test_core_rmsd_is_zero_for_identical_pose():
    pytest.importorskip("rdkit")
    from rdkit import Chem
    from rdkit.Chem import AllChem

    template = Chem.AddHs(Chem.MolFromSmiles("c1ccccc1"))
    assert AllChem.EmbedMolecule(template, randomSeed=11) == 0
    pose = Chem.Mol(template)

    assert gnina.core_rmsd(pose, template, "c1ccccc1") == pytest.approx(0.0, abs=1e-6)


def test_core_rmsd_detects_translated_core():
    pytest.importorskip("rdkit")
    from rdkit import Chem
    from rdkit.Chem import AllChem

    template = Chem.AddHs(Chem.MolFromSmiles("c1ccccc1"))
    assert AllChem.EmbedMolecule(template, randomSeed=11) == 0
    pose = Chem.Mol(template)
    conformer = pose.GetConformer()
    for index in range(pose.GetNumAtoms()):
        position = conformer.GetAtomPosition(index)
        conformer.SetAtomPosition(index, (position.x + 1.0, position.y, position.z))

    assert gnina.core_rmsd(pose, template, "c1ccccc1") == pytest.approx(1.0, abs=1e-3)


def test_core_rmsd_returns_none_without_core_match():
    pytest.importorskip("rdkit")
    from rdkit import Chem
    from rdkit.Chem import AllChem

    template = Chem.AddHs(Chem.MolFromSmiles("c1ccccc1"))
    assert AllChem.EmbedMolecule(template, randomSeed=11) == 0
    pose = Chem.AddHs(Chem.MolFromSmiles("CCCCCC"))
    assert AllChem.EmbedMolecule(pose, randomSeed=11) == 0

    assert gnina.core_rmsd(pose, template, "c1ccccc1") is None


def _write_named_sdf(path: Path, smiles: str, name: str) -> Path:
    from rdkit import Chem
    from rdkit.Chem import AllChem

    mol = Chem.AddHs(Chem.MolFromSmiles(smiles))
    assert AllChem.EmbedMolecule(mol, randomSeed=7) == 0
    mol.SetProp("_Name", name)
    writer = Chem.SDWriter(str(path))
    writer.write(mol)
    writer.close()
    return path


def test_ligand_selection_skips_template_input(tmp_path: Path):
    """模板配体不能被当成本次要对接的分子集合（否则等于模板自对接）。"""
    pytest.importorskip("rdkit")
    input_dir = tmp_path / "input"
    input_dir.mkdir()
    template = _write_named_sdf(tmp_path / "template.sdf", "c1ccccc1", "template")
    ligand = _write_named_sdf(tmp_path / "ligands.sdf", "CCO", "ligand_001")

    files = {"template_ligand": str(template), "ligand_sdf": str(ligand)}
    rows = gnina.load_ligands(files, input_dir, 42, "template_dock")

    assert [molecule_id for molecule_id, _ in rows] == ["ligand_001"]


def test_center_priority_is_stable_for_pocket_structure(tmp_path: Path):
    """口袋几何中心只由口袋坐标决定，与受体文件无关。"""
    pocket = _receptor_pdb(tmp_path / "pocket.pdb")
    first = gnina.structure_center(pocket)
    second = gnina.structure_center(pocket)
    assert first == second
    assert first is not None and len(first) == 3


# ---------------------------------------------------------------- ToolPackage


def _load_tool_yaml() -> dict:
    yaml = pytest.importorskip("yaml")
    return yaml.safe_load((PACKAGE_ROOT / "tool.yaml").read_text(encoding="utf-8"))


def test_template_declares_same_required_outputs_as_tool_package():
    yaml = pytest.importorskip("yaml")
    path = REPO_ROOT / "apps/api/app/tool_templates/drug_discovery/gnina-docking.yaml"
    template = yaml.safe_load(path.read_text(encoding="utf-8"))
    template_outputs = {item["name"]: item["required"] for item in template["artifacts"]["outputs"]}
    package_outputs = {item["name"]: item["required"] for item in _load_tool_yaml()["artifacts"]["outputs"]}
    assert template_outputs == package_outputs == {
        "docked_poses": True, "docking_results": True, "report": False,
    }


def test_tool_package_yaml_structure():
    manifest = _load_tool_yaml()

    assert manifest["api_version"] == "aidd.platform/tool-package"
    assert manifest["kind"] == "ToolPackage"
    assert manifest["metadata"]["slug"] == "gnina-docking"
    assert re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", manifest["metadata"]["version"])

    inputs = {item["name"]: item for item in manifest["artifacts"]["inputs"]}
    assert inputs["protein_pdb"]["type"] == "protein_structure@1"
    assert inputs["protein_pdb"]["required"] is True
    assert inputs["ligand_sdf"]["type"] == "ligand_structure@1"
    assert inputs["template_ligand"]["type"] == "ligand_structure@1"
    assert inputs["binding_pocket"]["type"] == "binding_pocket@1"

    outputs = {item["name"]: item["type"] for item in manifest["artifacts"]["outputs"]}
    assert outputs == {
        "docking_results": "molecule_table@1",
        "docked_poses": "ligand_structure@1",
        "report": "run_report@1",
    }

    properties = manifest["parameters_schema"]["properties"]
    assert properties["mode"]["enum"] == ["dock", "template_dock", "minimize", "score_only"]
    assert properties["mode"]["default"] == "dock"
    assert properties["cnn_scoring"]["enum"] == ["rescore", "refinement", "all", "none"]
    assert properties["cnn_scoring"]["default"] == "rescore"
    assert properties["device"]["enum"] == ["auto", "gpu", "cpu"]
    assert properties["box_size"]["default"] == 22.0
    assert properties["autobox_add"]["default"] == 4.0
    assert properties["exhaustiveness"]["default"] == 8
    assert properties["n_poses"]["default"] == 9
    assert properties["seed"]["default"] == 42
    assert manifest["parameters_schema"]["additionalProperties"] is False


def test_tool_package_yaml_is_offline_safe():
    """离线包模板只能出现占位地址：不能带内网真实 IP 或外部下载域名。"""
    manifest = _load_tool_yaml()
    runtime = manifest["runtime"]["artifacts"]
    assert runtime["primary"]["image"].startswith("registry.example/")
    assert re.fullmatch(r"sha256:[a-f0-9]{64}", runtime["primary"]["image_digest"])
    assert runtime["fallback"]["sha256"] == "0" * 64

    variants = manifest["variants"]
    assert {variant["name"] for variant in variants} == {"nvidia-cuda", "haiguang-dcu"}
    for variant in variants:
        assert variant["image"].startswith("registry.example/")
        assert variant["executor_types"] == ["container"]
        assert variant["entrypoint"][-1] == "/opt/aidd/platform_adaptor/entrypoint.sh"

    dcu = next(item for item in variants if item["name"] == "haiguang-dcu")
    assert dcu["validation_status"] == "adapted_pending_hardware_validation"
    assert dcu["hardware_validated"] is False

    raw = (PACKAGE_ROOT / "tool.yaml").read_text(encoding="utf-8")
    assert not re.search(r"\b10\.\d{1,3}\.\d{1,3}\.\d{1,3}\b", raw)
    assert not re.search(r"\b192\.168\.\d{1,3}\.\d{1,3}\b", raw)
    assert "http://" not in raw and "https://" not in raw


def test_tool_package_validates_against_backend_contract():
    """用后端 ToolPackage v2 校验器兜底，确保导入不被契约层拒绝。"""
    pytest.importorskip("pydantic")
    backend_root = REPO_ROOT / "apps" / "api"
    if str(backend_root) not in sys.path:
        sys.path.insert(0, str(backend_root))
    try:
        from app.tool_packages.loader import load_tool_package
        from app.tool_packages.schemas import ToolPackageManifest
        from app.tool_packages.validator import validate_tool_package
    except Exception as exc:  # noqa: BLE001 - 缺后端依赖时跳过契约校验
        pytest.skip(f"backend tool package contract unavailable: {exc}")

    manifest = load_tool_package(PACKAGE_ROOT)
    result = validate_tool_package(manifest)

    assert isinstance(manifest, ToolPackageManifest)
    assert result.is_valid is True, result.errors
    assert manifest.metadata.slug == "gnina-docking"


def test_shared_template_docking_integration_mcs_and_shape():
    """Verify gnina_platform loads shared/template_docking.py and invokes it for mcs and shape."""
    pytest.importorskip("rdkit")
    from rdkit import Chem
    from rdkit.Chem import AllChem

    shared = gnina._shared_template_module()
    assert shared is not None
    assert hasattr(shared, "generate_template_conformers")

    template = Chem.AddHs(Chem.MolFromSmiles("c1ccccc1C(=O)O"))
    assert AllChem.EmbedMolecule(template, randomSeed=42) == 0
    ligand = Chem.MolFromSmiles("c1ccccc1C(=O)NCC")

    mcs_confs, resolved_core = gnina.generate_constrained_conformers(
        template,
        ligand,
        core_smarts="",
        template_mode="mcs",
        num_confs=3,
        seed=42,
    )
    assert len(mcs_confs) == 3
    assert resolved_core is not None
    for conf in mcs_confs:
        rmsd = gnina.core_rmsd(conf, template, resolved_core)
        assert rmsd is not None and rmsd < 1.0

    shape_confs, shape_core = gnina.generate_constrained_conformers(
        template,
        ligand,
        core_smarts="",
        template_mode="shape",
        num_confs=2,
        seed=42,
    )
    assert len(shape_confs) == 2
    assert shape_core is None


def test_main_template_dock_shape_leaves_stage_core_rmsd_blank(tmp_path, monkeypatch):
    Chem = pytest.importorskip("rdkit.Chem")
    AllChem = pytest.importorskip("rdkit.Chem.AllChem")
    inputs = tmp_path / "input"
    inputs.mkdir()
    _receptor_pdb(inputs / "protein.pdb")
    tpl = Chem.AddHs(Chem.MolFromSmiles("c1ccccc1C(=O)O"))
    assert AllChem.EmbedMolecule(tpl, randomSeed=42) == 0
    gnina.write_sdf([tpl], inputs / "template.sdf")
    (inputs / "ligand_smiles.csv").write_text(
        "molecule_id,smiles\nshape_mol,c1ccccc1C(=O)NCC\n", encoding="utf-8"
    )
    (inputs / "manifest.json").write_text(json.dumps([
        {"name": "protein_pdb", "path": "input/protein.pdb"},
        {"name": "ligand_smiles", "path": "input/ligand_smiles.csv"},
        {"name": "template_ligand", "path": "input/template.sdf"},
    ]), encoding="utf-8")
    output = tmp_path / "output"
    work = tmp_path / "work"
    params = tmp_path / "params.json"
    params.write_text(
        json.dumps({"params": {"mode": "template_dock", "template_mode": "shape", "device": "cpu"}}),
        encoding="utf-8",
    )
    monkeypatch.setattr(sys, "argv", [
        "gnina_platform.py", "--input-dir", str(inputs), "--work-dir", str(work),
        "--output-dir", str(output), "--params-json", str(params),
    ])
    monkeypatch.setattr(gnina, "prepare_receptor", lambda *_: (work / "receptor.pdbqt", []))

    def mock_run(command, log):
        shutil.copyfile(_flag_value(command, "--ligand"), _flag_value(command, "--out"))
        return "Affinity: -6.5\n"

    monkeypatch.setattr(gnina, "run_gnina", mock_run)
    assert gnina.main() == 0
    with (output / "artifacts" / "docking_results.csv").open(newline="", encoding="utf-8") as handle:
        rows = list(csv.DictReader(handle))
    assert len(rows) == 1
    assert rows[0]["stage_docked"] == "true"
    assert rows[0]["stage_core_rmsd"] == ""
    assert rows[0]["passes"] == "true"


@pytest.fixture
def run_all_poses(tmp_path, monkeypatch):
    from app.execution.standard_contracts import StandardExecutionResult

    Chem = pytest.importorskip("rdkit.Chem")
    inputs = tmp_path / "input"
    inputs.mkdir()
    _receptor_pdb(inputs / "protein.pdb")
    (inputs / "manifest.json").write_text(json.dumps([
        {"name": "protein_pdb", "path": "input/protein.pdb"},
        {"name": "ligand_smiles", "path": "input/ligand_smiles.csv"},
    ]), encoding="utf-8")
    output = tmp_path / "output"
    work = tmp_path / "work"
    params = tmp_path / "params.json"
    monkeypatch.setattr(sys, "argv", [
        "gnina_platform.py", "--input-dir", str(inputs), "--work-dir", str(work),
        "--output-dir", str(output), "--params-json", str(params),
    ])
    monkeypatch.setattr(gnina, "prepare_receptor", lambda *_: (work / "receptor.pdbqt", []))

    def run(ligand_records, *, n_poses=3, affinities=(-6.2, -7.4), exit_code=0):
        (inputs / "ligand_smiles.csv").write_text(
            "molecule_id,smiles\n" + ligand_records, encoding="utf-8"
        )
        params.write_text(json.dumps({"params": {
            "mode": "minimize", "n_poses": n_poses, "output_poses": "all", "device": "cpu",
        }}), encoding="utf-8")
        requested_pose_counts = []

        def mock_run(command, log):
            requested_pose_counts.append(int(_flag_value(command, "--num_modes")))
            ligand = Chem.SDMolSupplier(_flag_value(command, "--ligand"))[0]
            candidates = []
            for affinity in affinities:
                pose = Chem.Mol(ligand)
                pose.SetProp("minimizedAffinity", str(affinity))
                candidates.append(pose)
            gnina.write_sdf(candidates, Path(_flag_value(command, "--out")))
            return ""

        monkeypatch.setattr(gnina, "run_gnina", mock_run)
        assert gnina.main() == exit_code
        assert requested_pose_counts == [max(1, n_poses)] * len(ligand_records.splitlines())
        artifacts = output / "artifacts"
        poses_path = artifacts / "docked_poses.sdf"
        poses = list(Chem.SDMolSupplier(str(poses_path))) if poses_path.stat().st_size else []
        with (artifacts / "docking_results.csv").open(newline="", encoding="utf-8") as handle:
            reader = csv.DictReader(handle)
            assert reader.fieldnames[:4] == ["molecule_id", "ligand_uid", "pose_id", "pose_index"]
            rows = list(reader)
        report = json.loads((artifacts / "report.json").read_text(encoding="utf-8"))
        result = StandardExecutionResult.model_validate_json((output / "result.json").read_bytes())
        return poses, rows, report, result.metrics

    return run


def test_main_output_poses_all_keeps_multiple_poses_per_ligand(run_all_poses):
    poses, rows, report, metrics = run_all_poses("molA,CCO\n")
    assert len(poses) == 2
    assert [p.GetProp("_Name") for p in poses] == ["molA#pose1", "molA#pose2"]
    assert [p.GetProp("pose_index") for p in poses] == ["1", "2"]
    assert [p.GetProp("molecule_id") for p in poses] == ["molA", "molA"]
    assert [p.GetProp("ligand_uid") for p in poses] == ["1", "1"]
    assert [r["ligand_uid"] for r in rows] == ["1", "1"]
    assert [(r["molecule_id"], r["pose_id"], r["pose_index"], r["rank"], r["minimized_affinity"]) for r in rows] == [
        ("molA", "molA#pose1", "1", "1", "-7.400"),
        ("molA", "molA#pose2", "2", "2", "-6.200"),
    ]
    expected = {"num_ligands": 1, "input_count": 1, "docked_count": 1, "kept_count": 1, "pose_count": 2}
    assert report["summary"] == expected
    assert {key: metrics[key] for key in expected} == expected


def test_main_output_poses_all_distinguishes_duplicate_molecule_ids(run_all_poses):
    from rdkit import Chem

    poses, rows, report, metrics = run_all_poses("dup,CCO\ndup,CC\n")
    assert [Chem.MolToSmiles(pose) for pose in poses] == ["CCO", "CCO", "CC", "CC"]
    keys = ("molecule_id", "ligand_uid", "pose_index")
    expected = [("dup", "1", "1"), ("dup", "1", "2"), ("dup", "2", "1"), ("dup", "2", "2")]
    assert [tuple(row[key] for key in keys) for row in rows] == expected
    assert [tuple(pose.GetProp(key) for key in keys) for pose in poses] == expected
    pose_ids = [row["pose_id"] for row in rows]
    assert len(set(pose_ids)) == 4
    assert [pose.GetProp("pose_id") for pose in poses] == pose_ids
    assert metrics["num_ligands"] == report["summary"]["num_ligands"] == 2
    assert metrics["pose_count"] == report["summary"]["pose_count"] == 4


@pytest.mark.parametrize("n_poses, expected_scores", [(2, [-7.4, -6.2]), (0, [-7.4])])
def test_main_output_poses_all_caps_ranked_poses(run_all_poses, n_poses, expected_scores):
    poses, rows, report, metrics = run_all_poses("molA,CCO\n", n_poses=n_poses, affinities=(-5.0, -6.2, -7.4))
    assert [float(pose.GetProp("minimizedAffinity")) for pose in poses] == expected_scores
    assert [float(row["minimized_affinity"]) for row in rows] == expected_scores
    assert all(row["num_poses"] == "3" for row in rows)
    assert metrics["pose_count"] == report["summary"]["pose_count"] == len(expected_scores)


def test_main_output_poses_all_discards_partial_pose_rows(run_all_poses, monkeypatch):
    original_ranked_records = gnina._ranked_records

    def ranked_records(*args, **kwargs):
        records = original_ranked_records(*args, **kwargs)
        records[1]["mol"] = object()  # Fail while annotating the second pose.
        return records

    monkeypatch.setattr(gnina, "_ranked_records", ranked_records)
    poses, rows, report, metrics = run_all_poses("molA,CCO\n", exit_code=1)
    assert poses == []
    assert len(rows) == 1
    assert rows[0]["ligand_uid"] == "1"
    assert rows[0]["passes"] == "false"
    assert "SetProp" in rows[0]["error"]
    expected = {"num_ligands": 1, "input_count": 1, "docked_count": 1, "kept_count": 0, "pose_count": 0}
    assert report["summary"] == expected
    assert {key: metrics[key] for key in expected} == expected
